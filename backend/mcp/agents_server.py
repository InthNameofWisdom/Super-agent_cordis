#!/usr/bin/env python3
"""Minimal stdio MCP server exposing the four sub-agent tools (contract 3.5).

The backend hosts the sub-agents (one independent SDK session each, see app/agents.py); this
process is only the model-facing skin: every tool call becomes one POST /internal/agents and
the JSON answer is formatted back into a tool result. The parent session is resolved by the
backend, so nothing here needs to know which session it belongs to.

Standard library only; one JSON-RPC message per line. Nothing may ever crash the stdio loop,
because a dead MCP session kills the agent's tool surface.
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
SERVER_INFO = {"name": "sub-agents", "version": "1.0.0"}
DEFAULT_BACKEND = "http://127.0.0.1:8000"
# Short calls (spawn/list/message) answer immediately; a wait adds its own timeout plus slack so
# the *backend* always decides first. .mcp.json requestTimeoutMs must stay above both.
HTTP_TIMEOUT = float(os.getenv("AGENTS_HTTP_TIMEOUT_SECONDS") or 120.0)
WAIT_DEFAULT = 60.0
WAIT_MAX = 300.0

SPAWN = "spawn_agent"
CHECK = "check_agents"
WAIT = "wait_agents"
MESSAGE = "send_message"

TOOLS: list[dict[str, Any]] = [
    {
        "name": SPAWN,
        "description": (
            "派一个具名子智能体在后台独立完成一件只读任务（独立上下文，不影响本会话）。"
            "立即返回 {id,name,state}，不等待结果；用 check_agents 或 wait_agents 取结果。"
            "并发上限 8，超限会直接报错（不排队），此时应改用 wait_agents 或减少派发数量。"
            "子智能体只有只读工具，不能写文件、也不派子智能体。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "展示名，例如 researcher-1（同名任务在跑时会被拒绝）"},
                "task": {"type": "string", "description": "要子智能体完成的任务（自包含，写清输入与期望输出）"},
            },
            "required": ["name", "task"],
        },
    },
    {
        "name": CHECK,
        "description": (
            "查看子智能体当前状态与已产出的结果（快照，不阻塞）。"
            "不传 names 则返回本会话全部子智能体。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要查看的名字或 id 列表；省略表示全部",
                }
            },
        },
    },
    {
        "name": WAIT,
        "description": (
            "等待子智能体全部进入 finished/failed（长轮询，不是 sleep 循环）。"
            "返回时结果已可用；超时也返回当前快照，status=timeout。"
            "派发后要拿结果就用它，不要反复 check 轮询。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要等待的名字或 id 列表；省略表示当前所有在跑的子智能体",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "最长等待秒数（默认 60，上限 300）",
                },
            },
        },
    },
    {
        "name": MESSAGE,
        "description": "给一个仍在运行（spawned/running）的子智能体插话补充要求（steer）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "子智能体的名字或 id"},
                "message": {"type": "string", "description": "要追加给它的要求"},
            },
            "required": ["name", "message"],
        },
    },
]


def trace(event: str, **fields: Any) -> None:
    """Opt-in JSONL trace (AGENTS_DEBUG_LOG=<path>); never raises, never breaks the session."""
    path = os.getenv("AGENTS_DEBUG_LOG")
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def backend_base() -> str:
    return (os.getenv("AGENTS_BACKEND_URL") or DEFAULT_BACKEND).rstrip("/")


def _json_or_text(body: bytes) -> Any:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"detail": text[:400]}


def post_action(payload: dict[str, Any], timeout: float) -> tuple[int, Any]:
    """POST /internal/agents. Never raises for an HTTP status; only transport errors raise."""
    url = backend_base() + "/internal/agents"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    trace("agents_request", action=payload.get("action"), timeout=timeout)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            trace(
                "agents_response",
                action=payload.get("action"),
                status=int(response.status),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return int(response.status), _json_or_text(body)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        trace("agents_response", action=payload.get("action"), status=int(exc.code))
        return int(exc.code), _json_or_text(body)


def tool_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _detail(body: Any) -> str:
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return str(body)[:400]


def _names(raw: Any) -> list[str]:
    items: list[str] = []
    if isinstance(raw, (list, tuple)):
        for entry in raw:
            text = entry.strip() if isinstance(entry, str) else ""
            if text and text not in items:
                items.append(text)
    elif isinstance(raw, str) and raw.strip():
        items.append(raw.strip())
    return items


def clamp_wait(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return WAIT_DEFAULT
    value = float(raw)
    if value <= 0:
        return WAIT_DEFAULT
    return min(value, WAIT_MAX)


def format_agents(body: Any, *, header: str | None = None) -> str:
    """One readable block: the running counter, then one line per agent (result included)."""
    data = body if isinstance(body, dict) else {}
    agents = data.get("agents")
    agents = agents if isinstance(agents, list) else []
    limit = data.get("limit")
    running = data.get("running")
    lines: list[str] = []
    if header:
        lines.append(header)
    lines.append(f"running {running}/{limit}")
    if not agents:
        lines.append("(no sub-agents)")
        return "\n".join(lines)
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        parts = [
            f"- {agent.get('id')}",
            f"name={agent.get('name')}",
            f"state={agent.get('state')}",
            f"turns={agent.get('turns')}",
            f"{int(agent.get('duration_ms') or 0) / 1000:.1f}s",
        ]
        error = agent.get("error")
        if isinstance(error, str) and error.strip():
            parts.append(f"error={error.strip()}")
        result = agent.get("result")
        if isinstance(result, str) and result.strip():
            parts.append(f"result={result.strip()}")
        task = agent.get("task")
        if isinstance(task, str) and task.strip() and not (isinstance(result, str) and result.strip()):
            parts.append(f"task={task.strip()[:80]}")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def _call(payload: dict[str, Any], timeout: float, *, header: str | None = None) -> dict[str, Any]:
    try:
        status, body = post_action(payload, timeout)
    except Exception as exc:  # noqa: BLE001 - backend down, timeout, bad URL
        trace("agents_failed", action=payload.get("action"), error=str(exc), backend=backend_base())
        return tool_result(
            f"无法连接子智能体后端（{backend_base()}）：{exc}。这次操作没有生效。",
            True,
        )
    if status == 403:
        return tool_result("子智能体接口只接受本机回环地址的请求，本次来源被拒绝。", True)
    if status == 409:
        return tool_result(_detail(body), True)
    if status == 404:
        return tool_result(_detail(body), True)
    if status in (422, 429):
        # 429 is the concurrency gate: the backend's text already names the running set.
        return tool_result(_detail(body), True)
    if status != 200 or not isinstance(body, dict):
        return tool_result(f"子智能体接口失败：HTTP {status} {_detail(body)}", True)
    return tool_result(format_agents(body, header=header))


def call_spawn(args: dict[str, Any]) -> dict[str, Any]:
    name = args.get("name")
    name = name.strip() if isinstance(name, str) else ""
    task = args.get("task")
    task = task.strip() if isinstance(task, str) else ""
    if not name:
        return tool_result("spawn_agent 缺少必填参数 name。", True)
    if not task:
        return tool_result("spawn_agent 缺少必填参数 task。", True)
    return _call({"action": "spawn", "name": name, "task": task}, HTTP_TIMEOUT)


def call_check(args: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"action": "list"}
    names = _names(args.get("names"))
    if names:
        payload["names"] = names
    return _call(payload, HTTP_TIMEOUT)


def call_wait(args: dict[str, Any]) -> dict[str, Any]:
    seconds = clamp_wait(args.get("timeout_seconds"))
    payload: dict[str, Any] = {"action": "wait", "timeout_seconds": seconds}
    names = _names(args.get("names"))
    if names:
        payload["names"] = names
    return _call(payload, seconds + 30.0)


def call_message(args: dict[str, Any]) -> dict[str, Any]:
    name = args.get("name")
    name = name.strip() if isinstance(name, str) else ""
    message = args.get("message")
    message = message.strip() if isinstance(message, str) else ""
    if not name:
        return tool_result("send_message 缺少必填参数 name。", True)
    if not message:
        return tool_result("send_message 缺少必填参数 message。", True)
    return _call({"action": "message", "name": name, "message": message}, HTTP_TIMEOUT)


HANDLERS = {SPAWN: call_spawn, CHECK: call_check, WAIT: call_wait, MESSAGE: call_message}


def call_tool(name: Any, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    handler = HANDLERS.get(name)
    if handler is None:
        return tool_result(f"未知工具：{name}（本服务器只提供 {', '.join(HANDLERS)}）", True)
    return handler(args)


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
        trace(
            "tools/call",
            name=name,
            arguments=json.dumps(params.get("arguments"), ensure_ascii=False)[:400],
        )
        result = call_tool(name, params.get("arguments"))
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
        debug_log=os.getenv("AGENTS_DEBUG_LOG"),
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
