from __future__ import annotations

import json

from app import sdk_bridge

from .helpers import FakeEvent


def test_text_delta_maps_to_delta():
    event = FakeEvent("message_update", assistantMessageEvent={"type": "text_delta", "delta": "你好"})
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["delta"]
    assert mapped[0].data == {"text": "你好"}
    payload = mapped[0].payload()
    assert payload["data"] == json.dumps({"text": "你好"}, ensure_ascii=False, separators=(",", ":"))
    assert "\n" not in payload["data"]


def test_thinking_delta_maps_to_reasoning():
    event = FakeEvent("message_update", assistantMessageEvent={"type": "thinking_delta", "delta": "想想"})
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["reasoning"]
    assert mapped[0].data == {"text": "想想"}


def test_tool_execution_start_maps_to_tool_start():
    event = FakeEvent(
        "tool_execution_start",
        toolCallId="call_1",
        toolName="read",
        args={"path": "a.txt"},
    )
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["tool_start"]
    assert mapped[0].data == {"id": "call_1", "name": "read", "args": {"path": "a.txt"}}


def test_tool_execution_end_maps_to_tool_end_with_truncated_preview():
    long_text = "x" * 900
    event = FakeEvent(
        "tool_execution_end",
        toolCallId="call_1",
        toolName="read",
        result={"content": [{"type": "text", "text": long_text}]},
        isError=False,
    )
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["tool_end"]
    data = mapped[0].data
    assert data["id"] == "call_1"
    assert data["name"] == "read"
    assert data["is_error"] is False
    assert len(data["preview"]) == sdk_bridge.PREVIEW_LIMIT


def test_tool_execution_end_error_flag_and_missing_result():
    event = FakeEvent("tool_execution_end", toolCallId="call_2", toolName="bash", isError=True)
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert mapped[0].data == {"id": "call_2", "name": "bash", "is_error": True, "preview": ""}


def test_unknown_events_are_ignored():
    for kind in ("agent_start", "agent_end", "turn_start", "turn_end", "message_start", "event_lag"):
        assert sdk_bridge.map_event(FakeEvent(kind), session_id="s-1") == []


def test_unknown_message_update_subtypes_are_ignored():
    for subtype in ("text_start", "text_end", "toolcall_start", "toolcall_delta", "toolcall_end"):
        event = FakeEvent("message_update", assistantMessageEvent={"type": subtype})
        assert sdk_bridge.map_event(event, session_id="s-1") == []


def test_malformed_event_does_not_raise():
    assert sdk_bridge.map_event({"type": "message_update"}, session_id="s-1") == []
    assert sdk_bridge.map_event({"type": "tool_execution_start"}, session_id="s-1")[0].data["id"] == ""
    assert sdk_bridge.map_event(object(), session_id="s-1") == []


def test_agent_settled_maps_to_done():
    mapped = sdk_bridge.map_event(FakeEvent("agent_settled"), session_id="s-9")
    assert mapped[0].event == "done"
    assert mapped[0].data == {"session_id": "s-9", "stop_reason": "settled"}


def test_terminal_helpers():
    assert sdk_bridge.session_event("s-1", True).data == {"session_id": "s-1", "created": True}
    assert sdk_bridge.done_event("s-1", "aborted").data == {"session_id": "s-1", "stop_reason": "aborted"}
    assert sdk_bridge.done_event("s-1", "nonsense").data["stop_reason"] == "settled"
    assert sdk_bridge.error_event("sdk_error", "boom").data == {"code": "sdk_error", "message": "boom"}
    assert sdk_bridge.error_event("weird", "boom").data["code"] == "internal"
    assert isinstance(sdk_bridge.heartbeat_event().data["ts"], int)

def test_queue_update_maps_to_queue():
    event = FakeEvent("queue_update", steering=["改个要求"], followUp=["再补一句"])
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["queue"]
    assert mapped[0].data == {"steering": ["改个要求"], "follow_up": ["再补一句"]}


NULL_FRAME_FIELDS = {"error": None, "tokens_before": None, "summary_chars": None}


def test_compaction_start_maps_auto_only():
    mapped = sdk_bridge.map_event(FakeEvent("compaction_start", auto=True), session_id="s-1")
    assert [item.event for item in mapped] == ["compaction"]
    assert mapped[0].data == {"phase": "start", "auto": True, **NULL_FRAME_FIELDS}
    assert "\n" not in mapped[0].payload()["data"]


def test_compaction_start_without_auto_keeps_the_frame_and_nulls_it():
    mapped = sdk_bridge.map_event(FakeEvent("compaction_start"), session_id="s-1")
    assert mapped[0].data == {"phase": "start", "auto": None, **NULL_FRAME_FIELDS}
    bogus = sdk_bridge.map_event(FakeEvent("compaction_start", auto="yes"), session_id="s-1")
    assert bogus[0].data["auto"] is None


def test_compaction_end_maps_tokens_before_error_and_summary_chars():
    event = FakeEvent("compaction_end", summary="摘要四字", tokensBefore=8351, error="Nothing to compact")
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert [item.event for item in mapped] == ["compaction"]
    assert mapped[0].data == {
        "phase": "end",
        "auto": None,
        "error": "Nothing to compact",
        "tokens_before": 8351,
        "summary_chars": 4,
    }


def test_compaction_end_missing_fields_do_not_drop_the_frame():
    assert sdk_bridge.map_event(FakeEvent("compaction_end"), session_id="s-1")[0].data == {
        "phase": "end",
        "auto": None,
        **NULL_FRAME_FIELDS,
    }
    bogus = FakeEvent("compaction_end", summary=None, tokensBefore="many", error="")
    assert sdk_bridge.map_event(bogus, session_id="s-1")[0].data == {
        "phase": "end",
        "auto": None,
        **NULL_FRAME_FIELDS,
    }


def test_compaction_frame_without_usable_phase_is_dropped():
    for event in ({"type": "compaction"}, {"phase": "middle"}, {"phase": None}, object()):
        assert sdk_bridge.map_event(event, session_id="s-1") == []


def test_queue_update_drops_non_string_entries():
    event = FakeEvent("queue_update", steering=["ok", 3], followUp=None)
    mapped = sdk_bridge.map_event(event, session_id="s-1")
    assert mapped[0].data == {"steering": ["ok"], "follow_up": []}


def test_ask_unavailable_error_code_survives_the_bridge():
    # A failed MCP ask must keep its own code instead of degrading to "internal".
    payload = sdk_bridge.error_event("ask_unavailable", "ask_user 未送达后端").payload()
    assert payload["event"] == "error"
    assert json.loads(payload["data"])["code"] == "ask_unavailable"


def test_question_event_shape_and_option_normalisation():
    event = sdk_bridge.question_event(
        "q-1a2b3c",
        question="需要重启应用，您希望怎么重启？",
        header=" 重启方式 ",
        options=[{"label": " 我从 IDE 重启 ", "description": " 推荐 "}, "你来停旧进程", {"label": "  "}],
        multi_select=False,
        allow_custom=True,
    )
    assert event.event == "question"
    assert event.data == {
        "question_id": "q-1a2b3c",
        "header": "重启方式",
        "question": "需要重启应用，您希望怎么重启？",
        "options": [
            {"label": "我从 IDE 重启", "description": "推荐"},
            {"label": "你来停旧进程", "description": None},
        ],
        "multi_select": False,
        "allow_custom": True,
    }

# -- transcript normalisation: toolResult carries its own tool meta (contract 3.7) -----------
def test_tool_result_message_maps_tool_name_and_error_flag():
    """The measured jsonl shape: role=toolResult with content blocks, toolName and isError."""
    raw = [
        {
            "role": "toolResult",
            "toolCallId": "chatcmpl-tool-a53a",
            "toolName": "find",
            "content": [{"type": "text", "text": "docs/a.md\ndocs/b.md"}],
            "details": {"resultLimitReached": None},
            "isError": False,
        }
    ]
    assert sdk_bridge.normalize_messages(raw) == [
        {
            "role": "toolResult",
            "text": "docs/a.md\ndocs/b.md",
            "tool": {"name": "find", "is_error": False},
        }
    ]


def test_tool_result_without_tool_name_reports_null_tool():
    raw = [{"role": "toolResult", "content": [{"type": "text", "text": "裸输出"}]}]
    assert sdk_bridge.normalize_messages(raw) == [
        {"role": "toolResult", "text": "裸输出", "tool": None}
    ]


def test_tool_result_error_flag_survives_normalisation():
    raw = [
        {
            "role": "toolResult",
            "toolName": "bash",
            "content": [{"type": "text", "text": "命令失败"}],
            "isError": True,
        },
        {"role": "user", "content": "普通消息不长出 tool 字段"},
    ]
    messages = sdk_bridge.normalize_messages(raw)
    assert messages[0]["tool"] == {"name": "bash", "is_error": True}
    assert messages[0]["text"] == "命令失败"
    assert "tool" not in messages[1]
