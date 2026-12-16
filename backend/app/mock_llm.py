"""A local OpenAI-compatible streaming server plus the models.json that points at it."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MockMessage = dict[str, Any]


def build_models_json(base_url: str, provider: str, model: str) -> dict[str, Any]:
    return {
        "providers": {
            provider: {
                "name": "Mock",
                "baseUrl": base_url,
                "api": "openai-completions",
                "apiKey": "mock-key",
                "compat": {
                    "supportsUsageInStreaming": False,
                    "supportsDeveloperRole": False,
                    "supportsReasoningEffort": False,
                },
                "models": [
                    {
                        "id": model,
                        "name": "Mock Model",
                        "contextWindow": 128000,
                        "maxTokens": 4096,
                    }
                ],
            }
        }
    }


def _text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return ""


class MockLLMServer:
    def __init__(
        self,
        *,
        tool_name: str = "read",
        tool_path: str = "docs/sse-contract.md",
        chunk_delay: float = 0.02,
        host: str = "127.0.0.1",
    ) -> None:
        self.tool_name = tool_name
        self.tool_path = tool_path
        self.chunk_delay = max(0.0, chunk_delay)
        self.host = host
        self.port = 0
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    def start(self) -> str:
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            server_version = "MockLLM/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.rstrip("/").endswith("/models"):
                    body = json.dumps({"object": "list", "data": [{"id": "mock-1"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(404)

            def do_POST(self) -> None:
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("content-length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self.send_error(400)
                    return
                server.requests.append(payload)
                server._respond(self, payload)

        httpd = ThreadingHTTPServer((self.host, 0), Handler)
        httpd.daemon_threads = True
        self.port = httpd.server_address[1]
        self._httpd = httpd
        thread = threading.Thread(target=httpd.serve_forever, name="mock-llm", daemon=True)
        thread.start()
        self._thread = thread
        return self.base_url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def write_models_json(self, directory: Path, *, provider: str = "mock", model: str = "mock-1") -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "models.json"
        path.write_text(
            json.dumps(build_models_json(self.base_url, provider, model), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path

    # -- response planning ---------------------------------------------

    def _plan(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        messages = [m for m in (payload.get("messages") or []) if isinstance(m, dict)]
        last_user = ""
        for message in reversed(messages):
            if message.get("role") == "user":
                last_user = _text_of(message)
                break
        last_role = messages[-1].get("role") if messages else None
        if last_role == "user":
            head = last_user.strip().replace("\n", " ")[:60] or "（空提示）"
            text = f"（mock）收到请求：{head}。我先读取 {self.tool_path} 看一下。"
            return text, {
                "id": "call_mock_1",
                "name": self.tool_name,
                "arguments": json.dumps({"path": self.tool_path}, ensure_ascii=False),
            }
        text = f"（mock）已读取 {self.tool_path}，本轮结束。"
        return text, None

    def _respond(self, handler: BaseHTTPRequestHandler, payload: dict[str, Any]) -> None:
        text, tool_call = self._plan(payload)
        model = payload.get("model") or "mock-1"
        if not payload.get("stream"):
            self._respond_json(handler, text, tool_call, model)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.end_headers()
        chunk_id = f"chatcmpl-mock-{int(time.time() * 1000)}"
        created = int(time.time())

        def emit(delta: dict[str, Any], finish: str | None = None) -> None:
            body = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            handler.wfile.write(b"data: " + json.dumps(body, ensure_ascii=False).encode("utf-8") + b"\n\n")
            handler.wfile.flush()
            if self.chunk_delay:
                time.sleep(self.chunk_delay)

        try:
            emit({"role": "assistant"})
            for piece in _split(text):
                emit({"content": piece})
            if tool_call is not None:
                emit(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": tool_call["id"],
                                "type": "function",
                                "function": {"name": tool_call["name"], "arguments": tool_call["arguments"]},
                            }
                        ]
                    }
                )
                emit({}, "tool_calls")
            else:
                emit({}, "stop")
            handler.wfile.write(b"data: [DONE]\n\n")
            handler.wfile.flush()
        except (ConnectionError, OSError):
            return

    def _respond_json(
        self,
        handler: BaseHTTPRequestHandler,
        text: str,
        tool_call: dict[str, Any] | None,
        model: str,
    ) -> None:
        message: MockMessage = {"role": "assistant", "content": text}
        finish = "stop"
        if tool_call is not None:
            message["tool_calls"] = [
                {
                    "id": tool_call["id"],
                    "type": "function",
                    "function": {"name": tool_call["name"], "arguments": tool_call["arguments"]},
                }
            ]
            finish = "tool_calls"
        body = json.dumps(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)


def _split(text: str, size: int = 6) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]
