#!/usr/bin/env python3
"""最小 stdio MCP server：只暴露一个工具 web_search_fast（契约 v1.3 P1）。

为什么是独立进程：SDK 只把 mcp 这一个网关工具交给模型，服务器必须出现在 .mcp.json 里
才会被真正拉起（Session.create 会静默丢弃它不认识的工具名，实测见 docs/plan-subagents §0.6.3）。

为什么工具名不带"search"之外的花样：渠道清单写在工作模式的系统提示里（决策 A），
模型按 server=search / name=web_search_fast 直接送调用，中间不再经过 action=list 摸索。

纯标准库 + app.tools.search（stdlib + httpx）；任何异常都变成 isError 的 MCP 结果，
绝不让 stdio 循环死掉。没有可用 provider 时返回结构化错误（fail closed），
绝不返回空列表假装检索成功。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

# 这个文件的父目录是 backend/：MCP 子进程的 cwd 是仓库根，靠 sys.path 找到 app 包。
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.tools.search import providers  # noqa: E402 - sys.path 必须先布置好

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "search", "version": "1.0.0"}

# 检索真跑在这个子进程里，后端进程的 /health 只读它自己的内存快照 —— 没有心跳，那边的
# last_ok_at 永远是 null。默认打本机 8000；后端换了端口就用 SEARCH_EVENTS_URL 覆盖。
EVENTS_URL_ENV = "SEARCH_EVENTS_URL"
DEFAULT_EVENTS_URL = "http://127.0.0.1:8000/internal/search-events"
EVENTS_TIMEOUT = 1.5  # 秒；心跳宁可丢，也不许拖住模型等结果

TOOL_NAME = "web_search_fast"
# 这行描述是契约里的原文，逐字保留（渠道清单见 modes.py 的 prompt_suffix）。
TOOL_DESCRIPTION = "快速通用网页搜索，适合日常信息检索"
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "要检索的内容（必填）"},
        "max_results": {
            "type": "integer",
            "description": "最多返回多少条来源，默认 5，上限 20",
            "minimum": 1,
            "maximum": 20,
        },
    },
    "required": ["query"],
}

TOOLS = [{"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "inputSchema": TOOL_SCHEMA}]


def trace(event: str, **fields: Any) -> None:
    """可选的 JSONL 追踪（SEARCH_DEBUG_LOG=<path>）；永不抛异常，永不打断 MCP 会话。"""
    path = os.getenv("SEARCH_DEBUG_LOG")
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def tool_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def heartbeat(payload: dict[str, Any]) -> None:
    """把一次检索的**结果元数据**报给后端（POST /internal/search-events）。

    三条硬约束，顺序就是优先级：

    1. **只发四个字段**：ok / provider / code / latency_ms。query、命中的来源、密钥一个字节都
       不出这个进程 —— 心跳是健康信号，不是检索内容的第二条出口。
    2. **尽力而为**：1.5s 超时，任何异常（连不上、403、后端没起、超时、返回不是 JSON）全部吞掉。
       检索结果绝不能因为心跳失败而变样或变慢到不可用。
    3. **不写 stdout**：stdout 是 MCP 协议通道，任何一行日志都会污染帧；要查就开 SEARCH_DEBUG_LOG。
    """
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    ok = payload.get("ok") is True
    body: dict[str, Any] = {
        "ok": ok,
        "provider": str(payload.get("provider") or "unknown"),
        # ok=false 时后端要求 code（缺了是 422）；失败却没码时补一个兜底码，而不是发一份不合法的
        # 心跳 —— 但绝不编造"成功"。
        "code": code if isinstance(code, str) and code else (None if ok else "search_failed"),
        "latency_ms": payload.get("latency_ms"),
    }
    if body["latency_ms"] is None:
        body.pop("latency_ms")
    url = (os.getenv(EVENTS_URL_ENV) or "").strip() or DEFAULT_EVENTS_URL
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=EVENTS_TIMEOUT) as response:
            response.read(2048)  # 读完再关，别把连接吊在半路
    except Exception:
        return


def call_web_search(arguments: Any) -> dict[str, Any]:
    """一次检索：结构化 payload 原样回给模型（成功和失败都是 JSON）。"""
    args = arguments if isinstance(arguments, dict) else {}
    query = args.get("query")
    query = query.strip() if isinstance(query, str) else ""
    if not query:
        payload = {
            "ok": False,
            "error": {
                "code": "search_query_required",
                "message": f"{TOOL_NAME} 缺少必填参数 query，这次检索没有发生。",
            },
            "results": [],
        }
        return tool_result(json.dumps(payload, ensure_ascii=False), True)

    payload = providers.search(query, args.get("max_results"))
    heartbeat(payload)
    text = json.dumps(payload, ensure_ascii=False)
    trace(
        "web_search",
        query=query[:120],
        ok=payload.get("ok"),
        provider=payload.get("provider"),
        code=(payload.get("error") or {}).get("code"),
        count=payload.get("count"),
        latency_ms=payload.get("latency_ms"),
    )
    return tool_result(text, payload.get("ok") is not True)


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    """一条请求 -> 一条响应信封（通知不回包，返回 None）。"""
    method = message.get("method")
    message_id = message.get("id")
    trace("recv", method=method, id=message_id)
    if method is None:
        return None
    if message_id is None:  # notifications/initialized 等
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
        if name != TOOL_NAME:
            result = tool_result(f"未知工具：{name}（本服务器只提供 {TOOL_NAME}）", True)
        else:
            result = call_web_search(params.get("arguments"))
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
        except Exception as exc:  # noqa: BLE001 - 一次调用永远不能杀死会话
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
        python=sys.executable,
        provider=providers.resolve_provider(),
        debug_log=os.getenv("SEARCH_DEBUG_LOG"),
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
