#!/usr/bin/env python3
"""Minimal stdio MCP server exposing one tool: `ask_user`.

The agent's turn parks inside a `tools/call` here: this process POSTs the question to
the backend and long-polls `/internal/questions` until a human answers (contract §3.3),
so the answer returns as a plain tool result inside the *same* turn.

Standard library only; one JSON-RPC message per line on stdin/stdout. Nothing may ever
crash the stdio loop, because a dead MCP session kills the agent's tool surface.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "ask-user", "version": "1.0.0"}
DEFAULT_BACKEND = "http://127.0.0.1:8000"
# Timeout ladder (each layer strictly longer than the one it wraps, so the *backend* always
# decides first and this wait never becomes the silent owner of a stuck turn):
#   backend question TTL <= 900s  <  this wait (930s)  <  .mcp.json requestTimeoutMs (960s)
# A refused/unreachable backend raises immediately, so a broken MCP setup fails fast;
# this bound only covers a server that accepts and then never answers.
HTTP_TIMEOUT = float(os.getenv("ASK_HTTP_TIMEOUT_SECONDS") or 930.0)

TOOL_NAME = "ask_user"
TOOL_DESCRIPTION = (
    "向用户提一个问题并阻塞等待回答。需要用户做选择、确认或补充信息时使用。"
    "返回用户真实的选择/补充（或“用户未回答”的说明），拿到后按这个答案继续同一回合，"
    "不要自己编造用户的回答。"
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "description": "要问用户的问题（必填）"},
        "header": {"type": "string", "description": "提问卡片的短标题，例如“重启方式”"},
        "options": {
            "type": "array",
            "description": "可选项；留空表示只能自由输入",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "选项文本（必填）"},
                    "description": {"type": "string", "description": "选项的补充说明"},
                },
                "required": ["label"],
            },
        },
        "multi_select": {"type": "boolean", "description": "是否允许多选，默认 false"},
        "allow_custom": {"type": "boolean", "description": "是否允许自由输入，默认 true"},
    },
    "required": ["question"],
}

TOOLS = [{"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "inputSchema": TOOL_SCHEMA}]


def trace(event: str, **fields: Any) -> None:
    """Opt-in JSONL trace (ASK_DEBUG_LOG=<path>) proving how far one ask got.

    Off by default and never raises: tracing must not be able to break the MCP session.
    """
    path = os.getenv("ASK_DEBUG_LOG")
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def backend_base() -> str:
    return (os.getenv("ASK_BACKEND_URL") or DEFAULT_BACKEND).rstrip("/")


def _json_or_text(body: bytes) -> Any:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"detail": text[:400]}


def post_question(payload: dict[str, Any], timeout: float = HTTP_TIMEOUT) -> tuple[int, Any]:
    """POST /internal/questions and block for the answer. Never raises for an HTTP status."""
    url = backend_base() + "/internal/questions"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    trace(
        "ask_request",
        url=url,
        question=str(payload.get("question", ""))[:120],
        options=len(payload.get("options") or []),
        timeout=timeout,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            trace(
                "ask_response",
                status=int(response.status),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return int(response.status), _json_or_text(body)
    except urllib.error.HTTPError as exc:  # 403/409/422 still carry a JSON body
        try:
            body = exc.read()
        except Exception:
            body = b""
        trace("ask_response", status=int(exc.code), elapsed_ms=int((time.monotonic() - started) * 1000))
        return int(exc.code), _json_or_text(body)


def format_answer(answer: Any) -> str:
    """Turn the contract answer object into one readable sentence for the model."""
    if not isinstance(answer, dict):
        return "用户没有给出具体内容"
    labels: list[str] = []
    raw_labels = answer.get("labels")
    if isinstance(raw_labels, (list, tuple)):
        for item in raw_labels:
            text = item.strip() if isinstance(item, str) else ""
            if text:
                labels.append(text)
    custom = answer.get("custom")
    custom = custom.strip() if isinstance(custom, str) else ""
    if labels:
        return "用户选择：" + "、".join(labels) + "；自定义补充：" + (custom or "无")
    if custom:
        return "用户自定义回答：" + custom
    return "用户没有给出具体内容"


def tool_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def normalize_options(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return items
    for entry in raw:
        label: Any = ""
        hint: Any = None
        if isinstance(entry, str):
            label = entry
        elif isinstance(entry, dict):
            label = entry.get("label")
            hint = entry.get("description")
        text = label.strip() if isinstance(label, str) else ""
        if not text:
            continue
        detail = hint.strip() if isinstance(hint, str) else ""
        items.append({"label": text, "description": detail or None})
    return items


def call_ask_user(arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    question = args.get("question")
    question = question.strip() if isinstance(question, str) else ""
    if not question:
        return tool_result("ask_user 缺少必填参数 question，提问未发出。", True)

    payload: dict[str, Any] = {"question": question}
    header = args.get("header")
    if isinstance(header, str) and header.strip():
        payload["header"] = header.strip()
    options = normalize_options(args.get("options"))
    if options:
        payload["options"] = options
    if isinstance(args.get("multi_select"), bool):
        payload["multi_select"] = args["multi_select"]
    if isinstance(args.get("allow_custom"), bool):
        payload["allow_custom"] = args["allow_custom"]

    try:
        status, body = post_question(payload)
    except Exception as exc:  # noqa: BLE001 - connection refused, timeout, bad URL...
        trace("ask_failed", error=str(exc), backend=backend_base())
        return tool_result(
            f"无法连接提问后端（{backend_base()}）：{exc}。"
            "这次提问没有送达用户，请把你的问题直接写进回答里。",
            True,
        )

    if status == 409:
        return tool_result("当前没有进行中的回合，无法提问。", True)
    if status == 403:
        return tool_result("提问接口只接受本机回环地址的请求，本次来源被拒绝。", True)
    if status != 200 or not isinstance(body, dict):
        detail = body.get("detail") if isinstance(body, dict) else body
        return tool_result(f"提问失败：HTTP {status} {detail}", True)

    state = body.get("status")
    if state == "answered":
        return tool_result(format_answer(body.get("answer")))
    if state == "timeout":
        return tool_result("用户未在超时时间内回答。")
    if state == "rejected":
        return tool_result("用户拒绝回答这次提问。")
    return tool_result(f"提问返回未知状态：{state}", True)


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """One request -> one response envelope (None for notifications, which get no reply)."""
    method = message.get("method")
    message_id = message.get("id")
    trace("recv", method=method, id=message_id)
    if method is None:
        return None
    if message_id is None:  # notifications/initialized and friends
        return None
    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        name = params.get("name")
        trace("tools/call", name=name, arguments=json.dumps(params.get("arguments"), ensure_ascii=False)[:400])
        if name != TOOL_NAME:
            result = tool_result(f"未知工具：{name}（本服务器只提供 {TOOL_NAME}）", True)
        else:
            result = call_ask_user(params.get("arguments"))
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _reconfigure_streams() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def serve(stdin: Any = None, stdout: Any = None) -> int:
    source = stdin if stdin is not None else sys.stdin
    sink = stdout if stdout is not None else sys.stdout
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        try:
            reply = handle(message)
        except Exception as exc:  # noqa: BLE001 - never let one call kill the session
            message_id = message.get("id")
            reply = (
                None
                if message_id is None
                else {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "error": {"code": -32603, "message": f"internal error: {exc}"},
                }
            )
        if reply is None:
            continue
        try:
            sink.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sink.flush()
        except Exception:
            return 1
    return 0


def main() -> int:
    _reconfigure_streams()
    trace(
        "start",
        cwd=os.getcwd(),
        argv=sys.argv,
        backend=backend_base(),
        python=sys.executable,
        http_timeout=HTTP_TIMEOUT,
        debug_log=os.getenv("ASK_DEBUG_LOG"),
    )
    try:
        code = serve()
    except KeyboardInterrupt:
        code = 0
    finally:
        trace("exit", code=code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
