"""语音外呼 MCP 插件本体：一个独立的 stdio MCP server（契约 §3.9，工具名 `voice.*`）。

标准库手写，一行一个 JSON-RPC 对象（NDJSON/stdio），结构照 `backend/mcp/ask_server.py`：
`initialize` / `tools/list` / `tools/call` 三条就够，任何异常都不许打穿 stdio 循环 ——
一个死掉的 MCP 会话等于模型整块 `mcp` 工具面消失。

六个工具（形状见 `TOOLS`）：

    initiate_call(to, brief, opening_text?, approval_token) -> {call_id}
    continue_call(call_id, text?)  -> {status, transcript_tail, awaiting}
    speak_to_user(call_id, text)   -> {ok}
    end_call(call_id, farewell?)   -> {outcome, duration_ms, transcript_path}
    call_status(call_id)           -> {state, steps_done, digits, last_event_at}
    list_scripts()                 -> 内置话术清单（id/title/steps）

`initiate_call` 的准入顺序是死的：**先**验 `approval_token`（HMAC 签名 + exp + to 一致 +
nonce 一次性 + `VOICE_APPROVAL_SECRET` 必须存在），**任何一项不过直接返回结构化错误，不拨号**。
这条不是防御性编程，是契约要求：「用户点了拨之后才签发一次性令牌」只有在"没有令牌就拨不出去"
时才有意义。

## 事件循环为什么在另一个线程里

MCP 是同步的一行一答循环，而一通电话是长期存在的 asyncio 任务（后台 `asyncio.Task` 跑
`RehearsalRunner`）。如果工具调用时才 `run_until_complete` 一下主循环，通话就只在"模型发工具
调用"的那几毫秒里推进 —— 播放/等按键的 sleep 到点后一次性快进，时间语义全错。所以本模块起一个
常驻循环线程（`Runtime`），每次工具调用用 `run_coroutine_threadsafe` + `.result(timeout)` 取结果：
后台通话按墙钟推进，工具调用是同步的。

环境变量：`VOICE_ENABLED`（0/false/no/off 时不启动）、
`VOICE_APPROVAL_SECRET`（缺失即 fail closed）、`TTS_PROVIDER`（默认 gsvi，离线用 qwen-stub）、
`VOICE_EVIDENCE_DIR`、`VOICE_PLAYBACK_SPEED`、`VOICE_MAX_CALL_SECONDS`、`VOICE_DEBUG_LOG`。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from typing import Any, Coroutine

from .approval import (
    ApprovalError,
    NonceStore,
    SECRET_ENV,
    approve,
    secret_from_env,
)
from .calls import CallError, CallManager, list_scripts, turn_wait_seconds

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "voice", "version": "1.0.0"}
ENABLED_ENV = "VOICE_ENABLED"
DEBUG_LOG_ENV = "VOICE_DEBUG_LOG"
_FALSEY = ("0", "false", "no", "off")

TOOL_INITIATE = "initiate_call"
TOOL_CONTINUE = "continue_call"
TOOL_SPEAK = "speak_to_user"
TOOL_END = "end_call"
TOOL_STATUS = "call_status"
TOOL_SCRIPTS = "list_scripts"

BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "通话简报（写进 call_start 的 brief_hash，并被话术模板渲染）",
    "properties": {
        "goal": {"type": "string", "description": "这通电话要达到什么目的（会念进开场白）"},
        "items": {"type": "array", "items": {"type": "string"}, "description": "要点列表"},
        "when": {"type": "string", "description": "时间，例如 明天上午 10 点 或 2026-11-24T18:00+08:00"},
        "script_id": {
            "type": "string",
            "description": "内置话术 id（list_scripts 可查），默认 confirm-appointment",
        },
        "auto_script": {
            "type": "boolean",
            "description": "true（默认）= 先由内置话术自动走完；false = 只念开场白，其余交给 continue_call",
        },
    },
    "additionalProperties": True,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": TOOL_INITIATE,
        "description": (
            "拨出外呼。必须带后端签发的一次性 approval_token（用户点了拨之后才有）。"
            "令牌校验失败直接返回结构化错误且不拨号。成功返回 call_id。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "被叫号码，例如 +8613800000000"},
                "brief": BRIEF_SCHEMA,
                "opening_text": {
                    "type": "string",
                    "description": "开场白，省略则由 brief + 内置话术渲染",
                },
                "approval_token": {
                    "type": "string",
                    "description": "v1.<payload_b64>.<sig_b64>（HMAC-SHA256，120 秒有效、一次性）",
                },
            },
            "required": ["to", "brief", "approval_token"],
        },
    },
    {
        "name": TOOL_CONTINUE,
        "description": (
            "说下一句并回读状态（半双工：本句播完才返回）。不传 text 就是纯回读。"
            "返回 {status, transcript_tail, awaiting}。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string", "description": "initiate_call 返回的 call_id"},
                "text": {"type": "string", "description": "这一轮要说的话；省略则只回读"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": TOOL_SPEAK,
        "description": "往通话里插一句话，不等播完就返回（适合插播提醒）。返回 {ok}。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string"},
                "text": {"type": "string", "description": "要插进去说的话"},
            },
            "required": ["call_id", "text"],
        },
    },
    {
        "name": TOOL_END,
        "description": "挂断（可选最后一句告别）。返回 {outcome, duration_ms, transcript_path}。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "call_id": {"type": "string"},
                "farewell": {"type": "string", "description": "挂断前最后说的一句"},
            },
            "required": ["call_id"],
        },
    },
    {
        "name": TOOL_STATUS,
        "description": "查询一通电话的实时状态：{state, steps_done, digits, last_event_at}。",
        "inputSchema": {
            "type": "object",
            "properties": {"call_id": {"type": "string"}},
            "required": ["call_id"],
        },
    },
    {
        "name": TOOL_SCRIPTS,
        "description": "列出内置话术清单（每套的 id / title / 步骤数）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


# --------------------------------------------------------------------------- 小工具
def voice_enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env.get(ENABLED_ENV) if env is not None else os.getenv(ENABLED_ENV)) or "1"
    return raw.strip().lower() not in _FALSEY


def trace(event: str, **fields: Any) -> None:
    """可选的 JSONL 追踪（`VOICE_DEBUG_LOG=<path>`）。默认关闭，且永不抛异常。"""
    path = os.getenv(DEBUG_LOG_ENV)
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _ok(payload: dict[str, Any]) -> dict[str, Any]:
    body = {"ok": True, **payload}
    return {
        "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
        "isError": False,
    }


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    body = {"ok": False, "error": {"code": code, "message": message, **extra}}
    return {
        "content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
        "isError": True,
    }


def _args(arguments: Any) -> dict[str, Any]:
    return arguments if isinstance(arguments, dict) else {}


def _text_argument(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


# --------------------------------------------------------------------------- 常驻循环
class Runtime:
    """一个常驻事件循环线程 + 一个 CallManager + 一个 nonce 表（进程内单例）。"""

    def __init__(self, manager: CallManager | None = None, nonces: NonceStore | None = None) -> None:
        self.nonces = nonces or NonceStore()
        self.calls = manager or CallManager()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._serve_forever, name="voice-event-loop", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)

    def _serve_forever(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.call_soon(self._ready.set)
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass

    def run(self, coro: Coroutine[Any, Any, Any], timeout: float) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout)

    def close(self, timeout: float = 30.0) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.run(self.calls.aclose(), timeout)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass


_runtime: Runtime | None = None


def runtime() -> Runtime:
    global _runtime
    if _runtime is None:
        _runtime = Runtime()
    return _runtime


def close_runtime() -> None:
    global _runtime
    if _runtime is not None:
        _runtime.close()
        _runtime = None


# --------------------------------------------------------------------------- 工具
def tool_initiate(arguments: Any) -> dict[str, Any]:
    args = _args(arguments)
    to = _text_argument(args, "to")
    token = _text_argument(args, "approval_token")
    brief = args.get("brief")
    brief = brief if isinstance(brief, dict) else {}

    if not voice_enabled():
        return _err("voice_disabled", f"{ENABLED_ENV}=0：本进程不提供外呼能力。")
    if not to:
        return _err("to_missing", "initiate_call 需要 to（被叫号码）。")
    if not token:
        return _err(
            "approval_token_missing",
            "initiate_call 必须带 approval_token（后端 POST /agent/{sid}/voice/approval 签发的"
            "一次性令牌，用户点了拨之后才有）。没有令牌不拨号。",
        )

    secret = secret_from_env()
    if secret is None:
        return _err(
            "secret_missing",
            f"服务端未配置 {SECRET_ENV}：一律拒绝外呼（fail closed），不拨号。",
        )

    # 准入先于一切副作用：验不过就不拉起事件循环、不建通话、不拨号。
    try:
        grant = approve(token, to=to, secret=secret, nonces=runtime().nonces)
    except ApprovalError as exc:
        trace("approval_rejected", code=exc.code, to=to)
        return _err(exc.code, exc.message)

    state = runtime()

    opening = _text_argument(args, "opening_text")
    try:
        payload = state.run(
            state.calls.initiate(
                to,
                brief,
                opening,
                script_id=brief.get("script_id"),
                # 契约 v1.8.1：令牌里的 sid 就是"发起这次外呼的会话"，事件上报必须带上它。
                session_id=grant.sid,
            ),
            timeout=30.0,
        )
    except CallError as exc:
        return _err(exc.code, exc.message, **exc.extra)
    except Exception as exc:
        return _err("initiate_failed", f"{type(exc).__name__}: {exc}")

    payload["approval"] = {
        "exp": grant.exp,
        "seconds_left": grant.seconds_left,
        "brief_hash": grant.brief_hash,
        "nonce": grant.nonce,
    }
    trace("call_started", call_id=payload.get("call_id"), to=payload.get("to"))
    return _ok(payload)


def tool_continue(arguments: Any) -> dict[str, Any]:
    args = _args(arguments)
    call_id = _text_argument(args, "call_id")
    if not call_id:
        return _err("call_id_missing", "continue_call 需要 call_id。")
    state = runtime()
    text = args.get("text")
    text = text.strip() if isinstance(text, str) and text.strip() else None
    try:
        payload = state.run(
            state.calls.continue_call(call_id, text), timeout=turn_wait_seconds() + 20.0
        )
    except CallError as exc:
        return _err(exc.code, exc.message, **exc.extra)
    except Exception as exc:
        return _err("continue_failed", f"{type(exc).__name__}: {exc}")
    return _ok(payload)


def tool_speak(arguments: Any) -> dict[str, Any]:
    args = _args(arguments)
    call_id = _text_argument(args, "call_id")
    text = _text_argument(args, "text")
    if not call_id:
        return _err("call_id_missing", "speak_to_user 需要 call_id。")
    if not text:
        return _err("text_missing", "speak_to_user 需要非空的 text。")
    state = runtime()
    try:
        payload = state.run(state.calls.speak(call_id, text), timeout=20.0)
    except CallError as exc:
        return _err(exc.code, exc.message, **exc.extra)
    except Exception as exc:
        return _err("speak_failed", f"{type(exc).__name__}: {exc}")
    return _ok(payload)


def tool_end(arguments: Any) -> dict[str, Any]:
    args = _args(arguments)
    call_id = _text_argument(args, "call_id")
    if not call_id:
        return _err("call_id_missing", "end_call 需要 call_id。")
    farewell = _text_argument(args, "farewell")
    state = runtime()
    try:
        payload = state.run(state.calls.end(call_id, farewell), timeout=120.0)
    except CallError as exc:
        return _err(exc.code, exc.message, **exc.extra)
    except Exception as exc:
        return _err("end_failed", f"{type(exc).__name__}: {exc}")
    trace("call_ended", call_id=call_id, outcome=payload.get("outcome"))
    return _ok(payload)


def tool_status(arguments: Any) -> dict[str, Any]:
    args = _args(arguments)
    call_id = _text_argument(args, "call_id")
    if not call_id:
        return _err("call_id_missing", "call_status 需要 call_id。")
    state = runtime()
    try:
        payload = state.calls.status(call_id)
    except CallError as exc:
        return _err(exc.code, exc.message, **exc.extra)
    except Exception as exc:
        return _err("status_failed", f"{type(exc).__name__}: {exc}")
    return _ok(payload)


def tool_scripts(arguments: Any) -> dict[str, Any]:
    scripts = list_scripts()
    return _ok({"scripts": scripts, "count": len(scripts)})


HANDLERS = {
    TOOL_INITIATE: tool_initiate,
    TOOL_CONTINUE: tool_continue,
    TOOL_SPEAK: tool_speak,
    TOOL_END: tool_end,
    TOOL_STATUS: tool_status,
    TOOL_SCRIPTS: tool_scripts,
}


def call_tool(name: Any, arguments: Any) -> dict[str, Any]:
    handler = HANDLERS.get(name) if isinstance(name, str) else None
    if handler is None:
        return _err(
            "unknown_tool",
            f"未知工具：{name!r}（本服务器提供：{', '.join(TOOL_NAMES)}）",
        )
    return handler(arguments)


# --------------------------------------------------------------------------- 协议
def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """一条请求 -> 一条响应（通知不回）。"""
    method = message.get("method")
    message_id = message.get("id")
    trace("recv", method=method, id=message_id)
    if method is None or message_id is None:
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
        trace("tools/call", name=params.get("name"))
        result = call_tool(params.get("name"), params.get("arguments"))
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
        except Exception as exc:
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
    if not voice_enabled():
        print(f"voice MCP server 未启动：{ENABLED_ENV}=0（外呼能力已关闭）。", file=sys.stderr)
        return 0
    trace(
        "start",
        cwd=os.getcwd(),
        python=sys.executable,
        secret=bool(secret_from_env()),
        evidence=os.getenv("VOICE_EVIDENCE_DIR") or "",
        tools=list(TOOL_NAMES),
    )
    started = time.time()
    try:
        code = serve()
    except KeyboardInterrupt:
        code = 0
    finally:
        close_runtime()
        trace("exit", code=code, uptime_s=round(time.time() - started, 1))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
