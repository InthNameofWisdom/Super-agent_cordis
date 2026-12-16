"""密钥治理与降级（契约 v1.3 P1 硬化）：错误码归一、降级链、NEXT key 轮换、脱敏、/health 快照。

这个文件**不联网**：所有上游都是 httpx.MockTransport，一个字节都不出网。

四条主线，每条都问"错了会怎样"：

1. 四类上游故障必须映射成稳定错误码且 **fail closed**（ok=false + results=[]）——
   返回空列表冒充成功，会让模型拿记忆顶上并声称已检索。
2. 降级必须**如实标注** degraded_from / degraded_reason；全失败要能看出每一跳死在哪个码上
   （attempts）。静默降级 = 拿 bing 的质量给 tavily 背书。
3. 轮换只允许"先放 NEXT、吊销旧 key 也不断流"：401 -> NEXT 重试 -> 成功后内存内切过去，
   后续调用不再去撞那把已吊销的 key；NEXT 也失败则不许假装成功。
4. 任何错误 message 与日志里都不许出现密钥片段（本文件用"任何 8 字符窗口"做断言）。
"""

from __future__ import annotations

import json
import logging
from typing import Callable, Iterable

import httpx
import pytest

from app.tools.search import governance, providers

# 两份假 key 都不含 "tavily"/"SEARCH" 这类会出现在提示文案里的词，
# 这样"8 字符窗口"断言不会因为变量名本身而误报。
KEY = "sk-live-7Q9xT2mK4pR8vL3nB6cD1fG5"
NEXT = "sk-next-3H8jW5yN0qS7tE2uA9rK4mX6"

BING_MARKUP = """
<ol id="b_results">
  <li class="b_algo"><h2><a href="https://example.com/fallback">Fallback hit</a></h2>
    <p>Snippet from the fallback provider.</p></li>
</ol>
"""

DDG_MARKUP = """
<div class="result">
  <a class="result__a" href="https://example.org/second">Second result</a>
  <a class="result__snippet" href="#">Second snippet.</a>
</div>
"""

TAVILY_OK = {
    "results": [{"title": "Tavily hit", "url": "https://example.com/t", "content": "snippet"}]
}

TAVILY_HOST = "api.tavily.com"
BING_HOST = "cn.bing.com"
DDG_HOST = "duckduckgo.com"

Route = httpx.Response | BaseException | Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def clean_governance_state():
    """每个用例都从"进程刚起来"的内存态开始（last_ok_at/last_error/轮换都不能串场）。"""
    governance.reset_state()
    yield
    governance.reset_state()


def client_with(routes: dict[str, Route], seen: list[httpx.Request] | None = None) -> httpx.Client:
    """按 host 分派的 mock 上游：value 是 Response / 异常 / 处理函数三者之一。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        host = request.url.host or ""
        for fragment, route in routes.items():
            if fragment not in host:
                continue
            if isinstance(route, BaseException):
                raise route
            if callable(route):
                return route(request)
            return route
        raise httpx.ConnectError(f"no route for {host}", request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def env_for(
    *,
    key: str | None = None,
    next_key: str | None = None,
    fallbacks: str | None = "",
    provider: str = "tavily",
) -> dict[str, str]:
    """fallbacks=None 表示"不设这个变量"（走默认链），"" 表示显式关闭降级。"""
    env: dict[str, str] = {"SEARCH_PROVIDER": provider}
    if key is not None:
        env[providers.TAVILY_KEY_ENV] = key
    if next_key is not None:
        env[governance.NEXT_KEY_ENV] = next_key
    if fallbacks is not None:
        env[governance.FALLBACK_ENV] = fallbacks
    return env


def key_fragments(text: object, secret: str = KEY, size: int = 8) -> list[str]:
    """返回 text 里出现的所有 size 长度密钥窗口（空列表 = 没有任何可识别的密钥片段）。"""
    body = str(text)
    return [secret[i : i + size] for i in range(len(secret) - size + 1) if secret[i : i + size] in body]


def assert_no_key_material(text: object, *secrets: str) -> None:
    for secret in secrets or (KEY, NEXT):
        leaked = key_fragments(text, secret)
        assert leaked == [], f"输出里出现了密钥片段 {leaked}: {text}"


# -- 1. 四类上游故障 -> 稳定错误码（全部 fail closed）-------------------------

@pytest.mark.parametrize("status", [401, 403])
def test_auth_rejection_maps_to_search_auth_failed(status: int):
    # 上游 body 里故意回显 key：provider 绝不允许把响应体抄进 message。
    leaking = httpx.Response(status, text=f'"Invalid API key: {KEY}"')
    client = client_with({TAVILY_HOST: leaking})
    payload = providers.search("q", 3, provider="tavily", env=env_for(key=KEY), client=client)

    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_auth_failed"
    message = payload["error"]["message"]
    assert "检索密钥无效或已过期" in message, "message 必须说清楚是密钥问题"
    assert providers.TAVILY_KEY_ENV in message, "要指名轮换哪个变量"
    assert "NEXT" in message or governance.NEXT_KEY_ENV in message, "要给出零重启的轮换路径"
    assert payload["results"] == [], "绝不返回空列表冒充成功"
    assert_no_key_material(json.dumps(payload, ensure_ascii=False))


def test_rate_limit_maps_to_search_rate_limited_with_retry_advice():
    client = client_with({TAVILY_HOST: httpx.Response(429, text="slow down")})
    payload = providers.search("q", 3, provider="tavily", env=env_for(key=KEY), client=client)

    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_rate_limited"
    message = payload["error"]["message"]
    assert "429" in message and ("重试" in message or "30" in message), "限流要给 retry 建议"
    assert payload["results"] == []


def test_timeout_maps_to_search_timeout():
    client = client_with({TAVILY_HOST: httpx.ReadTimeout("timed out")})
    payload = providers.search("q", 3, provider="tavily", env=env_for(key=KEY), client=client)

    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_timeout"
    assert payload["results"] == []


def test_dns_or_connection_failure_maps_to_search_unreachable():
    client = client_with({TAVILY_HOST: httpx.ConnectError("getaddrinfo failed")})
    payload = providers.search("q", 3, provider="tavily", env=env_for(key=KEY), client=client)

    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_unreachable"
    assert payload["results"] == []


def test_connect_timeout_counts_as_timeout_not_unreachable():
    """ConnectTimeout 同时是 TimeoutException 和 ConnectError 的子类：先判超时（更快定位）。"""
    client = client_with({TAVILY_HOST: httpx.ConnectTimeout("blocked")})
    payload = providers.search("q", 3, provider="tavily", env=env_for(key=KEY), client=client)
    assert payload["error"]["code"] == "search_timeout"


def test_other_http_statuses_stay_generic_and_do_not_degrade():
    seen: list[httpx.Request] = []
    client = client_with({TAVILY_HOST: httpx.Response(500, text="boom")}, seen)
    payload = providers.search(
        "q", 3, provider="tavily", env=env_for(key=KEY, fallbacks=None), client=client
    )

    assert payload["ok"] is False and payload["error"]["code"] == "search_http_error"
    assert len(seen) == 1, "不可降级的失败不该去打扰降级链"
    assert payload["attempts"] == [{"provider": "tavily", "code": "search_http_error"}]


# -- 2. 降级链 -----------------------------------------------------------------

def test_fallback_chain_succeeds_and_labels_the_degradation():
    seen: list[httpx.Request] = []
    client = client_with(
        {TAVILY_HOST: httpx.Response(401, text="bad key"), BING_HOST: httpx.Response(200, text=BING_MARKUP)},
        seen,
    )
    payload = providers.search(
        "q", 3, provider="tavily", env=env_for(key=KEY, fallbacks=None), client=client
    )

    assert payload["ok"] is True
    assert payload["provider"] == "bing_html", "结果是谁给的就必须说谁"
    assert payload["degraded_from"] == "tavily"
    assert payload["degraded_reason"] == "search_auth_failed"
    assert payload["attempts"] == [{"provider": "tavily", "code": "search_auth_failed"}]
    assert payload["count"] == 1 and payload["results"][0]["provider"] == "bing_html"
    assert [request.url.host for request in seen] == [TAVILY_HOST, BING_HOST], "按链的顺序走"
    assert "results" in payload and payload["ok"] is True


def test_all_fallbacks_failing_returns_the_primary_error_plus_attempts():
    client = client_with(
        {
            TAVILY_HOST: httpx.Response(401, text="bad key"),
            BING_HOST: httpx.Response(429, text="slow down"),
            DDG_HOST: httpx.ConnectError("blocked"),
        }
    )
    payload = providers.search(
        "q", 3, provider="tavily", env=env_for(key=KEY, fallbacks=None), client=client
    )

    assert payload["ok"] is False
    assert payload["provider"] == "tavily", "全失败时报主 provider"
    assert payload["error"]["code"] == "search_auth_failed", "错误是主 provider 的（最根本的那条）"
    assert payload["attempts"] == [
        {"provider": "tavily", "code": "search_auth_failed"},
        {"provider": "bing_html", "code": "search_rate_limited"},
        {"provider": "ddg_html", "code": "search_unreachable"},
    ]
    assert payload["results"] == []
    assert_no_key_material(json.dumps(payload, ensure_ascii=False))


def test_empty_fallback_config_disables_the_chain():
    seen: list[httpx.Request] = []
    client = client_with(
        {TAVILY_HOST: httpx.Response(401, text="bad key"), BING_HOST: httpx.Response(200, text=BING_MARKUP)},
        seen,
    )
    payload = providers.search(
        "q", 3, provider="tavily", env=env_for(key=KEY, fallbacks=""), client=client
    )
    assert payload["ok"] is False and payload["error"]["code"] == "search_auth_failed"
    assert len(seen) == 1, "显式关闭降级时只许打一次"


def test_fallback_list_filters_unknown_none_and_duplicate_entries():
    env = env_for(key=KEY, fallbacks="none, tavily, BING_HTML, no_such_provider, bing_html")
    assert governance.resolve_fallbacks("tavily", allowed=providers.PROVIDERS, source=env) == ["bing_html"]
    assert governance.resolve_fallbacks("tavily", allowed=providers.PROVIDERS, source={}) == [
        "bing_html",
        "ddg_html",
    ]


def test_a_keyed_fallback_without_a_key_is_skipped_but_reported():
    def ddg_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=DDG_MARKUP)

    client = client_with({BING_HOST: httpx.Response(429, text="slow"), DDG_HOST: ddg_ok})
    payload = providers.search(
        "q",
        3,
        provider="bing_html",
        env=env_for(fallbacks="tavily,ddg_html", provider="bing_html"),
        client=client,
    )
    assert payload["ok"] is True and payload["provider"] == "ddg_html"
    assert payload["degraded_from"] == "bing_html"
    assert payload["degraded_reason"] == "search_rate_limited"
    assert payload["attempts"] == [
        {"provider": "bing_html", "code": "search_rate_limited"},
        {"provider": "tavily", "code": "search_not_configured"},
    ], "没有 key 的 tavily 不该被真的调用，但要出现在 attempts 里"


# -- 3. NEXT key 轮换 ----------------------------------------------------------

def test_next_key_takes_over_after_auth_failure_and_is_reused():
    sent: list[str] = []

    def tavily(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body["api_key"])
        if body["api_key"] == KEY:
            return httpx.Response(401, text="expired")
        return httpx.Response(200, json=TAVILY_OK)

    env = env_for(key=KEY, next_key=NEXT, fallbacks="")
    client = client_with({TAVILY_HOST: tavily})

    first = providers.search("q", 3, provider="tavily", env=env, client=client)
    assert first["ok"] is True and first["provider"] == "tavily"
    assert sent == [KEY, NEXT], "主 key 被拒后立刻用 NEXT 重试一次"
    assert governance.key_source(env) == "next", "成功后内存内切到 NEXT"

    second = providers.search("q", 3, provider="tavily", env=env, client=client)
    assert second["ok"] is True
    assert sent == [KEY, NEXT, NEXT], "切过去之后不再撞那把已被吊销的 key"


def test_next_key_that_also_fails_does_not_fake_success_or_flip_the_slot():
    sent: list[str] = []

    def tavily(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["api_key"])
        return httpx.Response(401, text="expired")

    env = env_for(key=KEY, next_key=NEXT, fallbacks="")
    payload = providers.search("q", 3, provider="tavily", env=env, client=client_with({TAVILY_HOST: tavily}))

    assert payload["ok"] is False and payload["error"]["code"] == "search_auth_failed"
    assert sent == [KEY, NEXT], "只重试一次，不无限重试"
    assert governance.key_source(env) == "primary", "NEXT 也失败就没得切"
    assert_no_key_material(json.dumps(payload, ensure_ascii=False))


def test_rotation_does_not_happen_for_non_auth_failures():
    sent: list[str] = []

    def tavily(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["api_key"])
        return httpx.Response(429, text="slow")

    env = env_for(key=KEY, next_key=NEXT, fallbacks="")
    providers.search("q", 3, provider="tavily", env=env, client=client_with({TAVILY_HOST: tavily}))
    assert sent == [KEY], "限流跟 key 没关系，不该消耗 NEXT"
    assert governance.key_source(env) == "primary"


# -- 4. /health 快照（零密钥材料）---------------------------------------------

def test_health_state_shape_and_defaults():
    state = providers.health_state({})
    assert set(state) == {
        "provider",
        "configured",
        "fallbacks",
        "last_ok_at",
        "last_error",
        "key_source",
    }
    assert state["provider"] == "none"
    assert state["configured"] is False, "默认 none = 没配好（fail closed）"
    assert state["fallbacks"] == ["bing_html", "ddg_html"], "报的是配置里的那条链（与主 provider 无关）"
    assert state["last_ok_at"] is None and state["last_error"] is None


def test_health_state_reports_configuration_without_any_secret_material():
    env = env_for(key=KEY, next_key=NEXT, fallbacks=None)
    state = providers.health_state(env)
    assert state["provider"] == "tavily" and state["configured"] is True
    assert state["fallbacks"] == ["bing_html", "ddg_html"]
    assert state["key_source"] == "primary"
    dumped = json.dumps(state, ensure_ascii=False)
    assert_no_key_material(dumped)
    assert "sk-" not in dumped, "快照里连前缀都不许出现"


def test_health_state_records_the_last_outcome_in_memory():
    client = client_with({TAVILY_HOST: httpx.Response(200, json=TAVILY_OK)})
    env = env_for(key=KEY, fallbacks="")
    providers.search("q", 3, provider="tavily", env=env, client=client)

    state = providers.health_state(env)
    assert isinstance(state["last_ok_at"], str) and state["last_ok_at"].endswith("+00:00")
    assert state["last_error"] is None

    failing = client_with({TAVILY_HOST: httpx.Response(401, text="expired")})
    providers.search("q", 3, provider="tavily", env=env, client=failing)
    state = providers.health_state(env)
    assert state["last_error"]["code"] == "search_auth_failed"
    assert isinstance(state["last_error"]["at"], str)
    assert state["last_ok_at"] is not None, "上一条成功时间不该被失败抹掉"
    assert_no_key_material(json.dumps(state, ensure_ascii=False))


def test_health_state_flips_key_source_after_rotation():
    def tavily(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["api_key"] == KEY:
            return httpx.Response(401, text="expired")
        return httpx.Response(200, json=TAVILY_OK)

    env = env_for(key=KEY, next_key=NEXT, fallbacks="")
    providers.search("q", 3, provider="tavily", env=env, client=client_with({TAVILY_HOST: tavily}))
    assert providers.health_state(env)["key_source"] == "next"


def test_unconfigured_keyed_provider_fails_closed_without_degrading():
    seen: list[httpx.Request] = []
    client = client_with({BING_HOST: httpx.Response(200, text=BING_MARKUP)}, seen)
    payload = providers.search("q", 3, provider="tavily", env=env_for(fallbacks=None), client=client)

    assert payload["ok"] is False and payload["error"]["code"] == "search_not_configured"
    assert providers.TAVILY_KEY_ENV in payload["error"]["message"]
    assert seen == [], "配置错误不是上游失败：不许偷偷降级掩盖它"


# -- 5. 脱敏：错误 message 与日志都不许出现密钥片段 ---------------------------

def test_error_messages_never_leak_key_fragments_for_every_failure_kind():
    routes: Iterable[tuple[str, Route]] = [
        ("auth", httpx.Response(401, text=KEY)),
        ("rate", httpx.Response(429, text=KEY)),
        ("timeout", httpx.ReadTimeout("timed out")),
        ("unreachable", httpx.ConnectError("no dns")),
        ("crash", RuntimeError(f"upstream echoed {KEY}")),
    ]
    for _, route in routes:
        client = client_with({TAVILY_HOST: route})
        payload = providers.search(
            "q", 3, provider="tavily", env=env_for(key=KEY, fallbacks=""), client=client
        )
        assert payload["ok"] is False
        assert_no_key_material(json.dumps(payload, ensure_ascii=False))


def test_logs_never_leak_key_fragments(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)

    def tavily(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["api_key"] == KEY:
            return httpx.Response(401, text="expired")
        return httpx.Response(429, text="slow")  # NEXT 也不行 -> 继续降级

    client = client_with(
        {TAVILY_HOST: tavily, BING_HOST: httpx.Response(200, text=BING_MARKUP)}
    )
    env = env_for(key=KEY, next_key=NEXT, fallbacks=None)
    payload = providers.search("q", 3, provider="tavily", env=env, client=client)

    assert payload["ok"] is True and payload["degraded_from"] == "tavily"
    records = [record for record in caplog.records if record.name.startswith("app.tools.search")]
    assert records, "降级/轮换必须留下可观测的日志（只是不许带 key）"
    for record in records:
        assert_no_key_material(record.getMessage())
        assert_no_key_material(str(record.args))
