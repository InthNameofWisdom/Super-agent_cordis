"""联网检索（契约 v1.3 P1）：provider 选择、fail closed、归一化、MCP 服务器、模式门控。

这个文件**不联网**：provider 全部走 httpx.MockTransport，MCP 服务器只用离线路径驱动
（SEARCH_PROVIDER=none 的结构化错误、缺参、未知工具、ping）——真实子进程 + 真 stdio，
但一个字节都不出网。

为什么 fail closed 值得单独立一组用例：一个"看起来查过了"的空列表比一个明确错误危险得多，
模型会拿记忆顶上并声称已检索（实测失败模式见 docs/plan-subagents.md §0.6.5）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import modes
from app.tools.search import normalize, providers

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT = BACKEND_DIR.parent
SERVER = BACKEND_DIR / "mcp" / "search_server.py"


# -- 1. provider 选择矩阵 -----------------------------------------------------

def test_provider_selection_matrix():
    cases = [
        ({}, "none", "什么都没配 = fail closed 的 none（这是默认值，不是 ddg）"),
        ({"SEARCH_PROVIDER": ""}, "none", "空串回落默认值"),
        ({"SEARCH_PROVIDER": "   "}, "none", "纯空白回落默认值"),
        ({"SEARCH_PROVIDER": "DDG_HTML"}, "ddg_html", "大小写不敏感"),
        ({"SEARCH_PROVIDER": "auto"}, "ddg_html", "auto 且没 key -> 免 key 的 ddg"),
        ({"SEARCH_PROVIDER": "auto", "SEARCH_TAVILY_API_KEY": "k"}, "tavily", "auto 且有 key -> tavily"),
        ({"SEARCH_PROVIDER": "tavily", "SEARCH_TAVILY_API_KEY": "k"}, "tavily", "显式 tavily"),
        ({"SEARCH_PROVIDER": "bing"}, "bing", "未知值原样返回（由 search() 拒绝，不静默降级）"),
    ]
    for env, expected, why in cases:
        assert providers.resolve_provider(None, env) == expected, why
    assert providers.resolve_provider("tavily", {}) == "tavily", "显式参数优先于环境变量"


# -- 2. fail closed -----------------------------------------------------------

@pytest.mark.parametrize("env", [{}, {"SEARCH_PROVIDER": "none"}, {"SEARCH_PROVIDER": ""}])
def test_no_provider_is_a_structured_error_not_an_empty_success(env: dict[str, str]):
    payload = providers.search("北京今天天气", env=env)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_not_configured"
    assert payload["error"]["message"].strip()
    assert payload["results"] == [], "绝不返回空列表冒充成功"
    assert payload["provider"] == "none"
    assert isinstance(payload["latency_ms"], int)


def test_tavily_without_a_key_fails_closed():
    payload = providers.search("x", provider="tavily", env={"SEARCH_PROVIDER": "tavily"})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_not_configured"
    assert providers.TAVILY_KEY_ENV in payload["error"]["message"]


def test_unknown_provider_fails_closed():
    payload = providers.search("x", provider="bing", env={})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_provider_unknown"


def test_missing_query_is_an_error():
    for query in ("", "   ", None, 42):
        payload = providers.search(query, provider="ddg_html", env={})
        assert payload["ok"] is False
        assert payload["error"]["code"] == "search_query_required"


# -- 3. 归一化：去重 / 截断 / 上限 --------------------------------------------

def test_normalize_dedupes_by_url_and_caps_sources():
    hits = [
        normalize.Hit("标题一", "https://example.com/a"),
        normalize.Hit("标题一（重复）", "https://example.com/a/"),          # 尾斜杠 = 同一条
        normalize.Hit("标题一（锚点）", "https://EXAMPLE.com/a#frag"),      # 大小写/fragment = 同一条
        normalize.Hit("标题二", "https://example.com/b"),
        normalize.Hit("", "https://example.com/c"),                          # 没标题 = 残渣
        normalize.Hit("标题三", ""),                                          # 没链接 = 残渣
        normalize.Hit("标题四", "https://example.com/d"),
        normalize.Hit("标题五", "https://example.com/e"),
    ]
    results = normalize.normalize_hits(hits, provider="ddg_html", max_results=3)
    assert [item["url"] for item in results] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/d",
    ]
    assert [item["rank"] for item in results] == [1, 2, 3]
    assert all(item["provider"] == "ddg_html" for item in results)


def test_normalize_truncates_title_and_snippet_to_200_chars():
    long_text = "长" * 500
    results = normalize.normalize_hits(
        [normalize.Hit(long_text, "https://example.com/x", long_text)],
        provider="tavily",
        max_results=None,
    )
    assert len(results[0]["title"]) == normalize.MAX_TITLE_CHARS
    assert len(results[0]["snippet"]) == normalize.MAX_SNIPPET_CHARS
    assert results[0]["title"].endswith("…"), "截断要留可见的省略号"


def test_max_results_defaults_and_clamps():
    assert normalize.clamp_max_results(None) == 5
    assert normalize.clamp_max_results("bad") == 5
    assert normalize.clamp_max_results(0) == 1
    assert normalize.clamp_max_results(999) == normalize.MAX_RESULTS_CEILING


# -- 4. 两个 html provider 的解析（离线证据）----------------------------------

DDG_MARKUP = """
<div class="result results_links results_links_deep web-result">
  <h2><a rel="nofollow" class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2fdocs.python.org%2F3.14%2Fwhatsnew.html&amp;rut=abc">What's New In Python 3.14</a></h2>
  <a class="result__snippet" href="#">This article explains the new features in Python 3.14.</a>
</div>
<div class="result">
  <a class="result__a" href="https://example.org/second">Second result</a>
  <a class="result__snippet" href="#">Second snippet.</a>
</div>
"""

BING_MARKUP = """
<ol id="b_results">
  <li class="b_algo"><h2><a href="https://www.python.org/downloads/">Download Python</a></h2>
    <div class="b_caption"><p>Download the latest version for Windows.</p></div></li>
  <li class="b_algo"><h2><a href="https://docs.python.org/3/whatsnew/3.14.html">What's New In Python 3.14</a></h2>
    <p>Release highlights and notes.</p></li>
</ol>
"""


def test_ddg_html_parser_unwraps_redirect_and_keeps_snippets():
    hits = providers.parse_ddg_html(DDG_MARKUP)
    assert [hit.url for hit in hits] == [
        "https://docs.python.org/3.14/whatsnew.html",
        "https://example.org/second",
    ]
    assert hits[0].title == "What's New In Python 3.14"
    assert hits[0].snippet.startswith("This article explains")
    assert hits[1].snippet == "Second snippet."


def test_bing_html_parser_takes_h2_anchor_and_following_paragraph():
    hits = providers.parse_bing_html(BING_MARKUP)
    assert [hit.url for hit in hits] == [
        "https://www.python.org/downloads/",
        "https://docs.python.org/3/whatsnew/3.14.html",
    ]
    assert hits[0].title == "Download Python"
    assert hits[0].snippet == "Download the latest version for Windows."


def test_ddg_provider_end_to_end_over_a_mock_transport():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=DDG_MARKUP)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    payload = providers.search(
        "python 3.14", 2, provider="ddg_html", env={}, client=client, timeout=5.0
    )
    assert payload["ok"] is True
    assert payload["provider"] == "ddg_html"
    assert payload["count"] == 2
    assert isinstance(payload["latency_ms"], int)
    assert str(seen[0].url).startswith(providers.DDG_HTML_URL)
    assert seen[0].url.params["q"] == "python 3.14"


def test_tavily_provider_end_to_end_over_a_mock_transport():
    body = {
        "results": [
            {"title": "Tavily hit", "url": "https://example.com/t", "content": "snippet from tavily"},
            {"title": "Duplicate", "url": "https://example.com/t/", "content": "dup"},
        ]
    }
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    payload = providers.search(
        "q",
        5,
        provider="tavily",
        env={providers.TAVILY_KEY_ENV: "secret"},
        client=client,
        timeout=5.0,
    )
    assert payload["ok"] is True and payload["provider"] == "tavily"
    assert payload["count"] == 1, "同一 url 的重复结果被去掉"
    sent = json.loads(seen[0].content.decode("utf-8"))
    assert sent["api_key"] == "secret" and sent["query"] == "q" and sent["max_results"] == 5
    assert "secret" not in json.dumps(payload), "鉴权材料绝不能回给模型"


def test_http_error_and_empty_result_both_fail_closed():
    # 用 503：429/401/403/超时/不可达在 governance 里各有稳定码（见 test_search_governance.py），
    # 这条只验"其余状态码仍然是 fail closed 的通用错误"。
    def http_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="upstream unavailable")

    client = httpx.Client(transport=httpx.MockTransport(http_503))
    payload = providers.search("q", 3, provider="ddg_html", env={}, client=client)
    assert payload["ok"] is False and payload["error"]["code"] == "search_http_error"

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>no results</body></html>")

    client = httpx.Client(transport=httpx.MockTransport(empty))
    payload = providers.search("q", 3, provider="ddg_html", env={}, client=client)
    assert payload["ok"] is False and payload["error"]["code"] == "search_no_results"
    assert payload["results"] == []


def test_transport_error_fails_closed():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("blocked", request=request)

    client = httpx.Client(transport=httpx.MockTransport(boom))
    payload = providers.search("q", 3, provider="ddg_html", env={}, client=client)
    # ConnectTimeout 属于超时族（governance 先判超时，再判不可达），所以码是 search_timeout。
    assert payload["ok"] is False and payload["error"]["code"] == "search_timeout"


# -- 5. MCP 服务器（真子进程，离线断言）--------------------------------------

class McpClient:
    def __init__(self, **extra_env: str) -> None:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        env["SEARCH_PROVIDER"] = "none"  # 默认离线：绝不因为测试而真的出网
        env.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def recv(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        assert line.strip(), "search MCP server produced no reply"
        return json.loads(line)

    def request(self, message_id: Any, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        return self.recv()

    def initialize(self) -> dict[str, Any]:
        reply = self.request(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def call(self, arguments: dict[str, Any], message_id: Any = 2) -> dict[str, Any]:
        return self.request(
            message_id, "tools/call", {"name": "web_search_fast", "arguments": arguments}
        )["result"]

    def close(self) -> None:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@pytest.fixture()
def client_factory():
    created: list[McpClient] = []

    def make(**extra_env: str) -> McpClient:
        client = McpClient(**extra_env)
        created.append(client)
        return client

    yield make
    for client in created:
        client.close()


def test_mcp_server_exposes_exactly_one_contract_tool(client_factory):
    client = client_factory()
    assert client.initialize()["result"]["serverInfo"]["name"] == "search"
    tools = client.request(2, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["web_search_fast"]
    assert tools[0]["description"] == "快速通用网页搜索，适合日常信息检索", "描述是契约原文"
    schema = tools[0]["inputSchema"]
    assert schema["required"] == ["query"]
    assert set(schema["properties"]) == {"query", "max_results"}


def test_mcp_server_rejects_a_missing_query(client_factory):
    client = client_factory()
    client.initialize()
    result = client.call({})
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload["error"]["code"] == "search_query_required"


def test_mcp_server_fails_closed_without_a_provider(client_factory):
    client = client_factory(SEARCH_PROVIDER="none")
    client.initialize()
    result = client.call({"query": "北京今天天气"})
    assert result["isError"] is True, "没有 provider 就不是成功"
    payload = json.loads(result["content"][0]["text"])
    assert payload["ok"] is False
    assert payload["error"]["code"] == "search_not_configured"
    assert payload["results"] == []
    assert isinstance(payload["latency_ms"], int), "错误也要带耗时，便于定位"


def test_mcp_server_survives_an_error_and_an_unknown_tool(client_factory):
    client = client_factory()
    client.initialize()
    client.call({"query": "x"}, message_id=2)
    unknown = client.request(3, "tools/call", {"name": "web_search_slow", "arguments": {}})["result"]
    assert unknown["isError"] is True and "web_search_fast" in unknown["content"][0]["text"]
    assert client.request(4, "ping")["result"] == {}, "stdio 循环没死"


# -- 6. 模式门控 + 系统提示里的渠道清单（决策 A）------------------------------

def test_work_and_outbound_mount_search_but_chat_keeps_only_ask():
    assert "search" in modes.spec_for("work").mcp_servers
    assert "search" in modes.spec_for("outbound").mcp_servers
    assert modes.spec_for("chat").mcp_servers == ("ask",), "chat keeps ask and nothing else"


@pytest.mark.parametrize("name", ["work", "outbound"])
def test_prompt_names_both_channels_the_call_shape_and_forbids_faking(name: str):
    prompt = modes.spec_for(name).prompt_suffix
    assert '"search"' in prompt and "web_search_fast" in prompt, "直连渠道的 key/name"
    assert '"cordis"' in prompt and "execute_cordis_tool" in prompt, "插件桥渠道的 key/name"
    assert '"action":"call"' in prompt, "调用形状必须写清楚（SDK 只给一个 mcp 网关工具）"
    assert "不得声称" in prompt, "禁止编造检索"
    assert "真实调用" in prompt


def test_chat_prompt_does_not_advertise_search():
    prompt = modes.spec_for("chat").prompt_suffix
    assert "web_search_fast" not in prompt and "execute_cordis_tool" not in prompt
