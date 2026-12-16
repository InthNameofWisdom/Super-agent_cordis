"""cordis 通道的错误映射：插件 payload 的 `ok:false` 必须变成 MCP 的 `isError:true`。

为什么要有这个文件：prompt 里写了"ok=false 表示没检索成功"，但 prompt 不是门禁 —— 只要结果是
普通成功文本，模型就能把一次失败当成成功继续编。同一条规则 search_server.py 已经执行了
（`tool_result(text, payload.get("ok") is not True)`），这里把 cordis 通道补齐。

全部在进程内打桩 post_call，不联网、不起进程。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

BACKEND = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("cordis_mcp_server", BACKEND / "mcp" / "cordis_server.py")
assert _SPEC and _SPEC.loader
cordis_server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cordis_server)


def reply(monkeypatch: pytest.MonkeyPatch, status: int, body: Any) -> dict[str, Any]:
    """把 HTTP 层换成一个固定答复，然后走真实的 call_cordis。"""
    monkeypatch.setattr(cordis_server, "post_call", lambda payload, timeout=None: (status, body))
    return cordis_server.call_cordis({"name": "search", "arguments": {"query": "cordis"}})


# 真实形状：search 插件检索失败时的 payload（ok=false + error.code/message + attempts）。
SEARCH_FAILURE = {
    "ok": False,
    "error": {
        "code": "search_not_configured",
        "message": "没有可用的检索 provider（缺 key）。",
    },
    "attempts": [{"provider": "bing_html", "ok": False, "detail": "timeout"}, {"provider": "ddg", "ok": False}],
    "results": [],
}


def split_label(text: str) -> tuple[str, Any]:
    """正文 = 一行说明 + 空行 + 原始 payload JSON；第二段必须还能解析回原 payload。"""
    head, _, payload_text = text.partition("\n\n")
    return head, json.loads(payload_text)


def test_plugin_ok_false_becomes_is_error_and_keeps_the_payload(monkeypatch):
    result = reply(monkeypatch, 200, {"ok": True, "result": SEARCH_FAILURE})

    assert result["isError"] is True, "插件说 ok=false，MCP 层不许当成成功"
    text = result["content"][0]["text"]
    assert "search_not_configured" in text
    head, payload = split_label(text)
    assert head.startswith("cordis 调用失败：")
    assert "search_not_configured" in head
    assert payload == SEARCH_FAILURE, "原始 payload 必须一字不丢（含 error/attempts）"


def test_plugin_ok_false_at_top_level_is_error_too(monkeypatch):
    """桥自己报的失败（后端把异常压成 {"ok": false, "error": "<字符串>"}）。"""
    result = reply(monkeypatch, 200, {"ok": False, "error": "plugin 未注册：rm_rf"})

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "rm_rf" in text
    assert "cordis 调用失败：" in text


def test_ok_true_path_is_byte_identical(monkeypatch):
    """成功路径一个字节都没动：仍然只是 payload 的 JSON，没有前缀、没有换行。"""
    payload = {"ok": True, "result": {"hostname": "nahida-desktop", "cpu_count": 16}}

    result = reply(monkeypatch, 200, payload)

    assert result["isError"] is False
    assert result["content"] == [{"type": "text", "text": json.dumps(payload["result"], ensure_ascii=False)}]
    assert set(result) == {"content", "isError"}, "schema 不许扩字段"


def test_ok_true_string_result_is_byte_identical(monkeypatch):
    """插件返回纯文本时不做任何加工（和改动前逐字节一致）。"""
    text = '{"platform": "win32", "cpu_count": 16, "node": "v24.16.0"}'

    result = reply(monkeypatch, 200, {"ok": True, "result": text})

    assert result == {"content": [{"type": "text", "text": text}], "isError": False}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ("纯文本结果", "纯文本结果"),  # 字符串原样回填（既有逻辑，不是 json.dumps）
        ([1, 2, 3], "[1, 2, 3]"),
        (None, "null"),
        (42, "42"),
    ],
)
def test_non_dict_plugin_payload_keeps_the_old_behaviour(monkeypatch, payload, expected):
    """非 dict 的插件 payload 没有 ok 字段可判：原样返回，不抛异常。"""
    result = reply(monkeypatch, 200, {"ok": True, "result": payload})

    assert result["isError"] is False
    assert result["content"][0]["text"] == expected


@pytest.mark.parametrize("body", ["boom", ["a", "b"], 503])
def test_non_dict_body_is_still_a_tool_error(monkeypatch, body):
    """HTTP 层回来的东西不是 dict（纯文本/列表）时走原来的错误分支，不许炸。"""
    result = reply(monkeypatch, 502, body)

    assert result["isError"] is True
    assert "插件调用失败" in result["content"][0]["text"]


def test_transport_exception_is_still_an_error(monkeypatch):
    """回归：插件/传输抛异常仍然是 isError:true（这条路径本来就有，别被改动带坏）。"""

    def explode(payload: Any, timeout: float | None = None) -> Any:
        raise ConnectionRefusedError("后端没起")

    monkeypatch.setattr(cordis_server, "post_call", explode)
    result = cordis_server.call_cordis({"name": "system_info"})

    assert result["isError"] is True
    assert "无法连接 cordis 后端" in result["content"][0]["text"]
