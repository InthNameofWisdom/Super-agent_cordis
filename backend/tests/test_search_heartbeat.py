"""搜索心跳：MCP 子进程的检索结果 → 后端 /health 的 search.last_ok_at（契约 v1.3 §0.10）。

这个文件**不联网**：governance 是纯内存态，/internal/search-events 走 ASGI 而不出网。

四条主线，每条都问"错了会怎样"：

1. **record_event 是唯一写入点**：成功/失败序列之后，last_ok_at / last_error / calls_ok /
   calls_failed 必须如实反映发生过的每一次 —— 心跳是为了让 last_ok_at 有真值，不是为了把
   "没测过"打扮成"测过了"。
2. **成功后保留 last_error**：/health 要能回答"最近失败过吗"。一次成功把上一分钟的
   search_auth_failed 抹掉，等于告诉人"一直很健康"。
3. **端点只认本机**：非 loopback → 403，和 /internal/agents / /internal/cordis 同一条规矩。
4. **心跳通道不是数据泄漏后门**：body 里出现 query / results / api_key 一律 422（不是静默忽略
   —— 静默忽略会让"发了个 query 出去"这件事永远没人发现）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.tools.search import governance, providers


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_governance_state():
    """每个用例都从"进程刚起来"的内存态开始：计数和最近结果都不能串场。"""
    governance.reset_state()
    yield
    governance.reset_state()


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.01,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
    )
    base.update(overrides)
    return Settings(**base)


async def open_app(settings: Settings, client_addr: tuple[str, int] = ("127.0.0.1", 43210)):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client_addr), base_url="http://test"
    )
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


def post_event(body: dict[str, Any], client_addr: tuple[str, int] = ("127.0.0.1", 43210)):
    """打一次心跳，返回 response（data 已在 with 里读完，出了场景也能断）。"""
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings, client_addr=client_addr)
        try:
            return await client.post("/internal/search-events", json=body)
        finally:
            await shutdown(app, client)

    return run(scenario())


# -- 1. 进程内存态：record_event -> stats()/health_state() -------------------


def test_a_success_puts_a_real_last_ok_at_into_health():
    state = governance.record_event(True, "tavily", latency_ms=123)

    assert state["calls_ok"] == 1 and state["calls_failed"] == 0
    assert state["last_error"] is None
    assert isinstance(state["last_ok_at"], str) and state["last_ok_at"].endswith("+00:00")

    # /health 读的是 providers.health_state()：心跳必须真的把 last_ok_at 填进去，
    # 否则"MCP 子进程报上来了"只是自说自话。
    health = providers.health_state({})
    assert health["last_ok_at"] == state["last_ok_at"]
    assert health["last_error"] is None


def test_a_failure_records_the_code_and_keeps_the_previous_success():
    ok_state = governance.record_event(True, "tavily")
    failed_state = governance.record_event(False, "tavily", code="search_auth_failed", latency_ms=42)

    assert failed_state["calls_ok"] == 1 and failed_state["calls_failed"] == 1
    assert failed_state["last_error"]["code"] == "search_auth_failed"
    assert failed_state["last_error"]["provider"] == "tavily"
    assert failed_state["last_error"]["latency_ms"] == 42
    assert isinstance(failed_state["last_error"]["at"], str)
    assert failed_state["last_ok_at"] == ok_state["last_ok_at"], "上一次成功的时间不该被失败抹掉"

    health = providers.health_state({})
    assert health["last_error"]["code"] == "search_auth_failed"
    assert health["last_ok_at"] == ok_state["last_ok_at"]


def test_a_later_success_keeps_the_old_error_so_health_can_admit_it():
    governance.record_event(False, "tavily", code="search_rate_limited")
    state = governance.record_event(True, "tavily")

    assert state["calls_ok"] == 1 and state["calls_failed"] == 1
    assert state["last_error"] is not None, "成功后把失败抹掉 = 谎报一直健康"
    assert state["last_error"]["code"] == "search_rate_limited"
    assert providers.health_state({})["last_error"]["code"] == "search_rate_limited"


def test_counters_are_monotonic_and_survive_interleaved_events():
    for index in range(3):
        governance.record_event(index % 2 == 0, "bing_html", code=None if index % 2 == 0 else "search_timeout")
    state = governance.stats()

    assert state["calls_ok"] == 2 and state["calls_failed"] == 1
    assert set(state) == {"calls_ok", "calls_failed", "last_ok_at", "last_error"}


def test_stats_returns_a_copy_not_the_live_state():
    governance.record_event(False, "tavily", code="search_auth_failed")
    snapshot = governance.stats()
    snapshot["last_error"]["code"] = "tampered"
    assert governance.stats()["last_error"]["code"] == "search_auth_failed"


def test_health_state_shape_is_unchanged_and_never_carries_a_key():
    governance.record_event(True, "tavily", latency_ms=7)
    health = providers.health_state({"SEARCH_TAVILY_API_KEY": "sk-live-aaaaaaaaaaaaaaaaaaaa"})

    assert set(health) == {
        "provider",
        "configured",
        "fallbacks",
        "last_ok_at",
        "last_error",
        "key_source",
    }
    assert "sk-live" not in json.dumps(health, ensure_ascii=False)
    assert "sk-live" not in json.dumps(governance.stats(), ensure_ascii=False)


# -- 2. POST /internal/search-events ----------------------------------------


def test_a_legal_success_heartbeat_is_recorded_and_echoed_back():
    response = post_event({"ok": True, "provider": "tavily", "latency_ms": 88})

    assert response.status_code == 200
    body = response.json()
    assert body["recorded"] is True
    assert isinstance(body["last_ok_at"], str) and body["last_ok_at"].endswith("+00:00")
    assert body["last_error"] is None
    assert providers.health_state({})["last_ok_at"] == body["last_ok_at"]


def test_a_legal_failure_heartbeat_records_the_code():
    response = post_event({"ok": False, "provider": "tavily", "code": "search_rate_limited"})

    assert response.status_code == 200
    body = response.json()
    assert body["last_error"]["code"] == "search_rate_limited"
    assert body["last_ok_at"] is None, "没成功过就是 null，不许补一个"


def test_a_failure_without_a_code_is_422():
    response = post_event({"ok": False, "provider": "tavily"})
    assert response.status_code == 422


def test_a_blank_code_is_422_too():
    response = post_event({"ok": False, "provider": "tavily", "code": "   "})
    assert response.status_code == 422


def test_a_provider_is_required():
    assert post_event({"ok": True}).status_code == 422
    assert post_event({"ok": True, "provider": ""}).status_code == 422


def test_a_non_loopback_client_is_403_and_records_nothing():
    response = post_event(
        {"ok": True, "provider": "tavily"}, client_addr=("10.1.2.3", 50000)
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "loopback only"}
    assert governance.stats()["calls_ok"] == 0, "被拒的心跳不许留下任何痕迹"


# -- 3. 载荷白名单：心跳通道不是数据泄漏后门 --------------------------------


@pytest.mark.parametrize(
    "leak",
    [
        {"query": "我的身份证号是多少"},
        {"results": [{"title": "hit", "url": "https://example.com"}]},
        {"api_key": "sk-live-aaaaaaaaaaaaaaaaaaaa"},
        {"messages": ["..."], "raw": "整段上游响应"},
    ],
)
def test_unknown_fields_are_refused_so_the_channel_can_never_carry_payload(leak):
    response = post_event({"ok": True, "provider": "tavily", **leak})

    assert response.status_code == 422, "多一个字段必须是 422，不能静默丢掉"
    errors = response.json()["detail"]
    assert any(str(item.get("type", "")).startswith("extra_forbidden") for item in errors)
    assert governance.stats()["calls_ok"] == 0


def test_the_refusal_itself_does_not_echo_the_leaked_value():
    secret = "sk-live-should-never-be-echoed"
    response = post_event({"ok": True, "provider": "tavily", "api_key": secret})

    assert response.status_code == 422
    assert secret not in response.text, "422 的 detail 只报字段名，不搬字段值"


def test_loopback_is_checked_before_the_body_is_parsed():
    """非本机连"body 合不合法"都不该知道：403 永远先于 422。"""
    response = post_event({"ok": False, "provider": "tavily"}, client_addr=("10.1.2.3", 50000))
    assert response.status_code == 403, "缺 code 的 body 从外网打来，答的必须还是 loopback only"


def test_only_the_four_whitelisted_fields_exist_on_the_model():
    from app.main import SearchEventRequest

    assert set(SearchEventRequest.model_fields) == {"ok", "provider", "code", "latency_ms"}
    assert SearchEventRequest.model_config.get("extra") == "forbid"
