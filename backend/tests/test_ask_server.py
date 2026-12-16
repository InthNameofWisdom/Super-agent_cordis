"""The stdio MCP server: one JSON-RPC line in, one out; the HTTP backend is faked here."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER = BACKEND_DIR / "mcp" / "ask_server.py"
ROOT = BACKEND_DIR.parent


class FakeBackend:
    """Canned /internal/questions responder: (status, body) chosen per test."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.status = status
        self.body = body if body is not None else {}
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None

    def __enter__(self) -> "FakeBackend":
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                backend.requests.append({"path": self.path, "body": payload})
                data = json.dumps(backend.body, ensure_ascii=False).encode("utf-8")
                self.send_response(backend.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, name="fake-backend", daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class McpClient:
    def __init__(self, backend_url: str, **extra_env: str) -> None:
        env = dict(os.environ, ASK_BACKEND_URL=backend_url, PYTHONIOENCODING="utf-8", **extra_env)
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
        assert line.strip(), f"no reply from MCP server; stderr={self.stderr()}"
        return json.loads(line)

    def request(self, message_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        return self.recv()

    def initialize(self) -> dict[str, Any]:
        reply = self.request(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def stderr(self) -> str:
        assert self.proc.stderr is not None
        try:
            self.proc.stderr.flush()
        except Exception:
            pass
        return ""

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


@pytest.fixture
def client_factory():
    created: list[McpClient] = []

    def make(backend_url: str, **extra_env: str) -> McpClient:
        client = McpClient(backend_url, **extra_env)
        created.append(client)
        return client

    yield make
    for client in created:
        client.close()


def ask_args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "question": "需要重启应用，您希望怎么重启？",
        "header": "重启方式",
        "options": [{"label": "我从 IDE 重启", "description": "推荐"}, {"label": "你来停旧进程并起新实例"}],
    }
    args.update(overrides)
    return args


def test_initialize_and_tools_list(client_factory):
    with FakeBackend() as backend:
        client = client_factory(backend.url)
        init = client.initialize()
        result = init["result"]
        assert result["protocolVersion"] == "2024-11-05"
        assert result["capabilities"] == {"tools": {}}

        listed = client.request(2, "tools/list")["result"]["tools"]
        assert [tool["name"] for tool in listed] == ["ask_user"]
        schema = listed[0]["inputSchema"]
        assert schema["required"] == ["question"]
        assert set(schema["properties"]) == {
            "question",
            "header",
            "options",
            "multi_select",
            "allow_custom",
        }


def test_tools_call_returns_readable_answer(client_factory):
    body = {
        "question_id": "q-1a2b3c",
        "status": "answered",
        "answer": {"labels": ["我从 IDE 重启"], "custom": None},
    }
    with FakeBackend(200, body) as backend:
        client = client_factory(backend.url)
        client.initialize()
        reply = client.request(
            2, "tools/call", {"name": "ask_user", "arguments": ask_args()}
        )
        result = reply["result"]
        assert result["isError"] is False
        assert result["content"] == [{"type": "text", "text": "用户选择：我从 IDE 重启；自定义补充：无"}]

        sent = backend.requests[0]
        assert sent["path"] == "/internal/questions"
        assert sent["body"]["question"] == "需要重启应用，您希望怎么重启？"
        assert sent["body"]["header"] == "重启方式"
        assert sent["body"]["options"] == [
            {"label": "我从 IDE 重启", "description": "推荐"},
            {"label": "你来停旧进程并起新实例", "description": None},
        ]


def test_tools_call_merges_custom_answer(client_factory):
    body = {
        "question_id": "q-1a2b3c",
        "status": "answered",
        "answer": {"labels": ["我从 IDE 重启"], "custom": "顺便清缓存"},
    }
    with FakeBackend(200, body) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})["result"]
        assert result["isError"] is False
        assert result["content"][0]["text"] == "用户选择：我从 IDE 重启；自定义补充：顺便清缓存"


def test_tools_call_timeout_text(client_factory):
    body = {"question_id": "q-1a2b3c", "status": "timeout", "answer": None}
    with FakeBackend(200, body) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})["result"]
        assert result["isError"] is False
        assert result["content"][0]["text"] == "用户未在超时时间内回答。"


def test_tools_call_no_active_turn_is_tool_error(client_factory):
    with FakeBackend(409, {"detail": "no active turn"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})["result"]
        assert result["isError"] is True
        assert result["content"][0]["text"] == "当前没有进行中的回合，无法提问。"


def test_tools_call_survives_dead_backend(client_factory):
    client = client_factory(f"http://127.0.0.1:{free_port()}")
    client.initialize()
    result = client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})["result"]
    assert result["isError"] is True
    assert "无法连接提问后端" in result["content"][0]["text"]
    # The stdio session must still be alive afterwards.
    listed = client.request(3, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["ask_user"]


class HangingBackend:
    """Accepts the POST and never answers: the wait must be bounded, not 900s."""

    def __enter__(self) -> "HangingBackend":
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                time.sleep(30.0)  # accept, then stall

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, name="hanging-backend", daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def test_tools_call_wait_is_bounded_when_the_backend_stalls(client_factory):
    with HangingBackend() as backend:
        client = client_factory(backend.url, ASK_HTTP_TIMEOUT_SECONDS="0.6")
        client.initialize()
        started = time.monotonic()
        result = client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})["result"]
        elapsed = time.monotonic() - started
        assert result["isError"] is True
        assert "无法连接提问后端" in result["content"][0]["text"]
        assert elapsed < 10.0, elapsed
        # still alive: a timed-out ask must not kill the MCP session
        assert [tool["name"] for tool in client.request(3, "tools/list")["result"]["tools"]] == ["ask_user"]


def test_debug_log_records_the_ask_lifecycle(client_factory):
    body = {"question_id": "q-debug", "status": "answered", "answer": {"labels": ["好"], "custom": None}}
    trace_dir = BACKEND_DIR / ".runtime"
    trace_dir.mkdir(parents=True, exist_ok=True)
    log_path = trace_dir / f"ask_trace_{uuid.uuid4().hex}.jsonl"
    try:
        with FakeBackend(200, body) as backend:
            client = client_factory(backend.url, ASK_DEBUG_LOG=str(log_path))
            client.initialize()
            client.request(2, "tools/call", {"name": "ask_user", "arguments": ask_args()})
            client.close()
        events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    finally:
        log_path.unlink(missing_ok=True)
    names = [event["event"] for event in events]
    for expected in ("start", "recv", "tools/call", "ask_request", "ask_response", "exit"):
        assert expected in names, names
    start = next(event for event in events if event["event"] == "start")
    assert Path(start["cwd"]) == ROOT
    assert start["backend"] == backend.url
    response = next(event for event in events if event["event"] == "ask_response")
    assert response["status"] == 200


def test_unknown_tool_and_unknown_method(client_factory):
    with FakeBackend() as backend:
        client = client_factory(backend.url)
        client.initialize()
        bad_tool = client.request(2, "tools/call", {"name": "nope", "arguments": {}})["result"]
        assert bad_tool["isError"] is True
        unknown = client.request(3, "resources/list")
        assert unknown["error"]["code"] == -32601
