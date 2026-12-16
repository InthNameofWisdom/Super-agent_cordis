#!/usr/bin/env python3
"""最小 stdio MCP server：只暴露一个工具 `execute_cordis_tool`（契约 §3.6）。

桥在本进程之外（uvicorn 的 lifespan 里起停），这里只是模型面前的一层皮：每次调用变成一次
`POST /internal/cordis`，后端把插件返回值压成文本回填。工具失败（插件不存在/参数错/桥未启用/
运行时不可用）一律变成 `isError:true` 的 MCP 结果，绝不让异常穿出去。

只挂在主会话上：子智能体工具集固定 read,ls,grep,find（不含 mcp），所以这个服务器的任何工具
对子智能体都是"未知工具"——白名单之外还有一层结构性隔离。

纯标准库；stdin/stdout 一行一条 JSON-RPC。没有任何东西可以让 stdio 循环死掉。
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
SERVER_INFO = {"name": "cordis", "version": "1.0.0"}
DEFAULT_BACKEND = "http://127.0.0.1:8000"
# 桥本身的超时是 CORDIS_TIMEOUT_SECONDS（默认 10s）；HTTP 层要更宽，让后端先决定。
HTTP_TIMEOUT = float(os.getenv("CORDIS_HTTP_TIMEOUT_SECONDS") or 60.0)
# tools/list 时探测一次 /health：契约 3.6 要求"未启用时该工具不出现"。
PROBE_TIMEOUT = float(os.getenv("CORDIS_PROBE_TIMEOUT_SECONDS") or 5.0)

TOOL_NAME = "execute_cordis_tool"
TOOL_DESCRIPTION = (
    "调用一个已注册的 Cordis 只读插件并拿到它的真实返回值（文本或 JSON 字符串）。"
    "当前白名单有两个插件：system_info（返回本机平台/CPU 数/Node 版本/内存/工作目录等真实"
    "系统信息）与 search（arguments {\"query\":\"...\",\"max_results\":5}，返回带来源的多条检索结果，"
    "需要多源交叉核查时用）。"
    "写权限或破坏性插件一律未注册，调用会被拒绝；插件失败会返回 isError 文本而不是抛异常。"
)
TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "插件名，例如 system_info（必填）"},
        "arguments": {
            "type": "object",
            "description": "传给插件的参数对象；无参数可省略",
            "additionalProperties": True,
        },
    },
    "required": ["name"],
}

TOOLS = [{"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "inputSchema": TOOL_SCHEMA}]


def trace(event: str, **fields: Any) -> None:
    """可选的 JSONL 追踪（CORDIS_DEBUG_LOG=<path>）；永不抛异常，永不打断 MCP 会话。"""
    path = os.getenv("CORDIS_DEBUG_LOG")
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def backend_base() -> str:
    return (os.getenv("CORDIS_BACKEND_URL") or DEFAULT_BACKEND).rstrip("/")


def _json_or_text(body: bytes) -> Any:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"detail": text[:400]}


def post_call(payload: dict[str, Any], timeout: float = HTTP_TIMEOUT) -> tuple[int, Any]:
    """POST /internal/cordis。HTTP 状态码不抛；只有传输错误抛。"""
    url = backend_base() + "/internal/cordis"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    trace("cordis_request", url=url, tool=payload.get("tool"), timeout=timeout)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            trace(
                "cordis_response",
                status=int(response.status),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return int(response.status), _json_or_text(body)
    except urllib.error.HTTPError as exc:  # 403/409/422 也带 JSON body
        try:
            body = exc.read()
        except Exception:
            body = b""
        trace(
            "cordis_response",
            status=int(exc.code),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        return int(exc.code), _json_or_text(body)


def cordis_available() -> bool:
    """契约 3.6：未启用时工具**不出现**。

    只有后端明确说 `cordis.enabled == false` 才隐藏；探不到（后端还没起、/health 变了格式）
    就按可用处理——不能因为一次探测失败让整个会话永久失去这个工具，那时调用本身会给出清楚错误。
    """
    url = backend_base() + "/health"
    try:
        with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as response:
            body = _json_or_text(response.read())
    except Exception:  # noqa: BLE001 - 探测失败不改变可见性
        return True
    section = body.get("cordis") if isinstance(body, dict) else None
    if isinstance(section, dict) and section.get("enabled") is False:
        return False
    return True


def tool_result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def failed_payload(payload: dict[str, Any], text: str) -> dict[str, Any]:
    """插件自己说 `ok:false`：MCP 层必须跟着 `isError:true`，并原样保留整份 payload。

    提示词里写着"ok=false 表示没检索成功"，但提示词不是门禁：只要 isError 还是 false，模型就能把
    一次失败的检索当成成功文本，然后接着编。所以判定放在这里，和 search_server 保持同一条规则。
    正文 = 一行可读摘要 + 空行 + 原始 payload 的 JSON（error.code/message、attempts 等一个字段不丢）。
    """
    error = payload.get("error")
    if isinstance(error, dict):
        code, message = error.get("code"), error.get("message")
    else:
        code, message = None, error
    label = " - ".join(
        part.strip() for part in (code, message) if isinstance(part, str) and part.strip()
    )
    return tool_result(f"cordis 调用失败：{label or '插件返回 ok=false'}\n\n{text}", True)


def detail_of(body: Any, status: int) -> str:
    if isinstance(body, dict):
        for key in ("error", "detail"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if isinstance(body, str) and body.strip():
        return body.strip()
    return f"HTTP {status}"


def call_cordis(arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    name = args.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        return tool_result(f"{TOOL_NAME} 缺少必填参数 name（例如 system_info）。", True)
    payload: dict[str, Any] = {"tool": name}
    extra = args.get("arguments")
    if isinstance(extra, dict) and extra:
        payload["arguments"] = extra

    try:
        status, body = post_call(payload)
    except Exception as exc:  # noqa: BLE001 - 连接被拒/超时/坏 URL
        trace("cordis_failed", error=str(exc), backend=backend_base())
        return tool_result(
            f"无法连接 cordis 后端（{backend_base()}）：{exc}。"
            "这次插件调用没有发生，后端可能没在运行。",
            True,
        )

    if status == 409:
        return tool_result(
            f"Cordis 插件桥未启用（{detail_of(body, status)}）。"
            "需要后端以 CORDIS_ENABLED=1 启动后这个工具才可用。",
            True,
        )
    if status == 403:
        return tool_result("插件桥只接受本机回环地址的请求，本次来源被拒绝。", True)
    if not isinstance(body, dict):
        return tool_result(f"插件调用失败：HTTP {status} {detail_of(body, status)}", True)
    if body.get("ok") is True:
        result = body.get("result")
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        # 后端说 ok:true 只代表"桥把话带到了"；插件自己的 payload 才可能有 ok:false。
        if isinstance(result, dict) and result.get("ok") is False:
            return failed_payload(result, text)
        return tool_result(text)
    return failed_payload(body, json.dumps(body, ensure_ascii=False))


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
        visible = cordis_available()
        trace("tools/list", cordis_enabled=visible)
        result = {"tools": TOOLS if visible else []}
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
            result = call_cordis(params.get("arguments"))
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
        backend=backend_base(),
        python=sys.executable,
        http_timeout=HTTP_TIMEOUT,
        debug_log=os.getenv("CORDIS_DEBUG_LOG"),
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
