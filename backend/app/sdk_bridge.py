"""The only place where super-agent-sdk events become SSE contract events."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("app.sdk_bridge")

PREVIEW_LIMIT = 500
TERMINAL = frozenset({"done", "error"})
STOP_REASONS = frozenset({"settled", "aborted", "timeout"})
ERROR_CODES = frozenset({"sdk_error", "busy", "internal", "ask_unavailable"})
# Contract 3.5: a sub-agent state outside this set is a bug, never something the UI must guess.
AGENT_STATES = frozenset({"spawned", "running", "finished", "failed"})


@dataclass(frozen=True, slots=True)
class SseEvent:
    event: str
    data: dict[str, Any]

    def payload(self) -> dict[str, str]:
        return {
            "event": self.event,
            "data": json.dumps(self.data, ensure_ascii=False, separators=(",", ":")),
        }


def _read(event: Any, key: str, default: Any = None) -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    getter = getattr(event, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except TypeError:
            return getter(key)
    return getattr(event, key, default)


def event_type(event: Any) -> str:
    kind = getattr(event, "type", None)
    if isinstance(kind, str):
        return kind
    value = _read(event, "type", "")
    return value if isinstance(value, str) else ""


def _preview(result: Any) -> str:
    if result is None:
        return ""
    text = ""
    content = _read(result, "content") if not isinstance(result, str) else None
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif _read(block, "type") == "text":
                piece = _read(block, "text", "")
                if isinstance(piece, str):
                    parts.append(piece)
        text = "".join(parts)
    elif isinstance(result, str):
        text = result
    if not text:
        try:
            text = json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            text = repr(result)
    return text[:PREVIEW_LIMIT]


def session_event(session_id: str, created: bool) -> SseEvent:
    return SseEvent("session", {"session_id": session_id, "created": bool(created)})


def heartbeat_event() -> SseEvent:
    return SseEvent("heartbeat", {"ts": int(time.time())})


def done_event(session_id: str, stop_reason: str) -> SseEvent:
    reason = stop_reason if stop_reason in STOP_REASONS else "settled"
    return SseEvent("done", {"session_id": session_id, "stop_reason": reason})


def error_event(code: str, message: str) -> SseEvent:
    safe_code = code if code in ERROR_CODES else "internal"
    return SseEvent("error", {"code": safe_code, "message": message or safe_code})


def normalize_options(raw: Any) -> list[dict[str, Any]]:
    """Contract §3.3 option list: [{label, description|null}]; bare strings are tolerated."""
    items: list[dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return items
    for entry in raw:
        label: Any = ""
        description: Any = None
        if isinstance(entry, str):
            label = entry
        elif isinstance(entry, dict):
            label = entry.get("label")
            description = entry.get("description")
        text = label.strip() if isinstance(label, str) else ""
        if not text:
            continue
        hint = description.strip() if isinstance(description, str) else ""
        items.append({"label": text, "description": hint or None})
    return items


def question_event(
    question_id: str,
    *,
    question: str,
    header: Any = None,
    options: Any = None,
    multi_select: bool = False,
    allow_custom: bool = True,
) -> SseEvent:
    """Contract §3.3 `question` frame: injected mid-turn, never a terminal event."""
    title = header.strip() if isinstance(header, str) else ""
    return SseEvent(
        "question",
        {
            "question_id": question_id,
            "header": title,
            "question": question,
            "options": normalize_options(options),
            "multi_select": bool(multi_select),
            "allow_custom": bool(allow_custom),
        },
    )


def text_delta(event: Any) -> str:
    """Assistant text of one streaming chunk ('' for anything else)."""
    nested = _read(event, "assistantMessageEvent") or {}
    if _read(nested, "type", "") != "text_delta":
        return ""
    delta = _read(nested, "delta", "")
    return delta if isinstance(delta, str) else ""


def agent_event(payload: dict[str, Any]) -> SseEvent:
    """Contract 3.5 agent frame: a full snapshot of one sub-agent, never an increment."""
    state = payload.get("state")
    error = payload.get("error")
    return SseEvent(
        "agent",
        {
            "id": str(payload.get("id") or ""),
            "name": str(payload.get("name") or ""),
            "state": state if state in AGENT_STATES else "failed",
            "task": str(payload.get("task") or ""),
            "result": str(payload.get("result") or ""),
            "error": error if isinstance(error, str) and error else None,
            "turns": _as_int(payload.get("turns")) or 0,
            "duration_ms": _as_int(payload.get("duration_ms")) or 0,
            "model": payload.get("model"),
            "running": _as_int(payload.get("running")) or 0,
            "limit": _as_int(payload.get("limit")) or 0,
            "started_at": _as_int(payload.get("started_at")),
        },
    )


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def compaction_detail(event: Any) -> dict[str, Any]:
    """Contract fields of one compaction frame; `{}` means the frame must be dropped."""
    kind = event_type(event)
    if kind == "compaction_start":
        phase: Any = "start"
    elif kind == "compaction_end":
        phase = "end"
    else:
        phase = _read(event, "phase")
    if phase not in ("start", "end"):
        return {}
    auto = _read(event, "auto")
    error = _read(event, "error")
    summary = _read(event, "summary")
    return {
        "phase": phase,
        "auto": auto if isinstance(auto, bool) else None,
        "error": error if isinstance(error, str) and error.strip() else None,
        "tokens_before": _as_int(_read(event, "tokensBefore")),
        "summary_chars": len(summary) if isinstance(summary, str) else None,
    }


def compaction_event(event: Any) -> SseEvent | None:
    detail = compaction_detail(event)
    return SseEvent("compaction", detail) if detail else None


def map_event(event: Any, *, session_id: str) -> list[SseEvent]:
    try:
        return _map(event, session_id)
    except Exception:
        log.debug("unmapped sdk event payload", exc_info=True)
        return []


def _map(event: Any, session_id: str) -> list[SseEvent]:
    kind = event_type(event)
    if kind == "message_update":
        nested = _read(event, "assistantMessageEvent") or {}
        nested_kind = _read(nested, "type", "")
        if nested_kind == "text_delta":
            delta = text_delta(event)
            return [SseEvent("delta", {"text": delta})] if delta else []
        if "thinking" in nested_kind or "reasoning" in nested_kind:
            delta = _read(nested, "delta", "") or _read(nested, "thinking", "")
            if isinstance(delta, str) and delta:
                return [SseEvent("reasoning", {"text": delta})]
        return []
    if kind == "tool_execution_start":
        args = _read(event, "args")
        return [
            SseEvent(
                "tool_start",
                {
                    "id": str(_read(event, "toolCallId", "")),
                    "name": str(_read(event, "toolName", "")),
                    "args": args if isinstance(args, dict) else {},
                },
            )
        ]
    if kind == "tool_execution_end":
        is_error = _read(event, "isError", False)
        return [
            SseEvent(
                "tool_end",
                {
                    "id": str(_read(event, "toolCallId", "")),
                    "name": str(_read(event, "toolName", "")),
                    "is_error": bool(is_error),
                    "preview": _preview(_read(event, "result")),
                },
            )
        ]
    if kind == "queue_update":
        steering = _read(event, "steering") or []
        follow_up = _read(event, "followUp") or []
        return [
            SseEvent(
                "queue",
                {
                    "steering": [item for item in steering if isinstance(item, str)],
                    "follow_up": [item for item in follow_up if isinstance(item, str)],
                },
            )
        ]
    if kind in ("compaction_start", "compaction_end"):
        sse = compaction_event(event)
        return [sse] if sse is not None else []
    if kind == "agent_settled":
        return [done_event(session_id, "settled")]
    log.debug("ignoring unmapped sdk event type=%s", kind)
    return []


# -- transcript normalization (contract §3.7 GET /agent/{sid}/messages) ---------

def _block_text(block: Any) -> str:
    """Text of one content block (string, {"type":"text","text":...}, ...)."""
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        text = block.get("text")
        if isinstance(text, str):
            return text
        nested = block.get("content")
        if isinstance(nested, str):
            return nested
        if isinstance(nested, list):
            return "".join(_block_text(item) for item in nested)
        return ""
    return ""


def _tool_entry(block: Any, *, is_error: bool | None = None) -> dict[str, Any]:
    args = _read(block, "input")
    if not isinstance(args, dict):
        args = _read(block, "args")
    name = _read(block, "name") or _read(block, "toolName") or ""
    error = _read(block, "isError") if is_error is None else is_error
    return {
        "name": str(name or ""),
        "args": args if isinstance(args, dict) else {},
        "is_error": bool(error),
        "preview": _preview(block)[:PREVIEW_LIMIT],
    }


# Roles whose message is a tool result rather than text the model wrote (contract 3.7).
TOOL_RESULT_ROLES = ("toolResult", "toolresult", "tool_result")


def _tool_meta(item: Any) -> dict[str, Any] | None:
    """Measured jsonl shape -> {name, is_error}; a message without toolName gets None."""
    name = _read(item, "toolName")
    if not isinstance(name, str) or not name:
        return None
    return {"name": name, "is_error": bool(_read(item, "isError"))}


def normalize_messages(raw: Any) -> list[dict[str, Any]]:
    """SDK MessageData list -> [{role, text, tools?}] (read-only, tolerant of any SDK shape)."""
    messages: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        role = _read(item, "role")
        role = role if isinstance(role, str) and role else "user"
        content = _read(item, "content")
        chunks: list[str] = []
        tools: list[dict[str, Any]] = []
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, (list, tuple)):
            for block in content:
                kind = _read(block, "type") if not isinstance(block, str) else ""
                if isinstance(kind, str) and kind in ("tool_use", "tool_call", "toolcall"):
                    tools.append(_tool_entry(block, is_error=False))
                    continue
                if isinstance(kind, str) and kind in ("tool_result", "toolresult"):
                    tools.append(_tool_entry(block))
                    continue
                if isinstance(kind, str) and ("thinking" in kind or "reasoning" in kind):
                    continue
                chunks.append(_block_text(block))
        elif content is not None:
            chunks.append(_block_text(content))
        # A bash command message carries command/output instead of content.
        if not chunks:
            output = _read(item, "output")
            if isinstance(output, str) and output:
                chunks.append(output)
        entry: dict[str, Any] = {"role": role, "text": "".join(chunks)}
        if tools:
            entry["tools"] = tools
        elif role in TOOL_RESULT_ROLES:
            # The SDK writes tool results as a top-level message (role + toolName + isError),
            # not as a content block, so the meta has to come off the message itself.
            entry["tool"] = _tool_meta(item)
        messages.append(entry)
    return messages
