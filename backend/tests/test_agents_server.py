"""The agents MCP server: one JSON-RPC line in, one out; the HTTP backend is faked here."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER = BACKEND_DIR / "mcp" / "agents_server.py"
ROOT = BACKEND_DIR.parent
TOOL_NAMES = ["spawn_agent", "check_agents", "wait_agents", "send_message"]
LIMIT_TEXT = (
    "sub-agent limit reached (limit=8, running: a, b, c)."
    " Use wait_agents or reduce the fan-out."
)


class FakeBackend:
    """Canned /internal/agents responder: (status, body) chosen per test."""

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
        env = dict(os.environ, AGENTS_BACKEND_URL=backend_url, PYTHONIOENCODING="utf-8", **extra_env)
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
        assert line.strip(), "no reply from the agents MCP server"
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

    def call(self, name: str, arguments: dict[str, Any], message_id: int = 2) -> dict[str, Any]:
        return self.request(message_id, "tools/call", {"name": name, "arguments": arguments})["result"]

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


def snapshot_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "session_id": "s-1a2b",
        "limit": 8,
        "running": 1,
        "tokens_included": True,
        "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0},
        "agents": [
            {
                "id": "sub-3f2a1b",
                "name": "researcher-1",
                "state": "finished",
                "task": "统计 docs 下章节数",
                "result": "共 12 个章节",
                "error": None,
                "turns": 2,
                "duration_ms": 8200,
                "model": "qwen3.8-27b",
                "running": 1,
                "limit": 8,
                "started_at": 1750000000,
            }
        ],
    }
    body.update(overrides)
    return body


def test_initialize_and_tools_list(client_factory):
    with FakeBackend() as backend:
        client = client_factory(backend.url)
        init = client.initialize()
        assert init["result"]["protocolVersion"] == "2024-11-05"
        assert init["result"]["capabilities"] == {"tools": {}}

        listed = client.request(2, "tools/list")["result"]["tools"]
        assert [tool["name"] for tool in listed] == TOOL_NAMES
        assert listed[0]["inputSchema"]["required"] == ["name", "task"]
        assert listed[3]["inputSchema"]["required"] == ["name", "message"]
        assert "timeout_seconds" in listed[2]["inputSchema"]["properties"]


def test_spawn_posts_the_action_and_renders_the_snapshot(client_factory):
    with FakeBackend(200, snapshot_body()) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("spawn_agent", {"name": "researcher-1", "task": "统计 docs 下章节数"})
        assert result["isError"] is False
        text = result["content"][0]["text"]
        assert "running 1/8" in text
        assert "sub-3f2a1b" in text
        assert "state=finished" in text
        assert "result=共 12 个章节" in text
        sent = backend.requests[0]
        assert sent["path"] == "/internal/agents"
        assert sent["body"] == {
            "action": "spawn",
            "name": "researcher-1",
            "task": "统计 docs 下章节数",
        }


def test_limit_refusal_keeps_the_backend_text(client_factory):
    with FakeBackend(429, {"detail": LIMIT_TEXT}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("spawn_agent", {"name": "d", "task": "任务 d"})
        assert result["isError"] is True
        assert result["content"][0]["text"] == LIMIT_TEXT


def test_no_active_turn_and_unknown_agent_are_tool_errors(client_factory):
    with FakeBackend(409, {"detail": "no active turn"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("check_agents", {})
        assert result["isError"] is True
        assert result["content"][0]["text"] == "no active turn"

    with FakeBackend(404, {"detail": "unknown sub-agent: ghost"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("send_message", {"name": "ghost", "message": "在吗"})
        assert result["isError"] is True
        assert "unknown sub-agent" in result["content"][0]["text"]


def test_check_and_wait_payloads(client_factory):
    with FakeBackend(200, snapshot_body()) as backend:
        client = client_factory(backend.url)
        client.initialize()
        listed = client.call("check_agents", {"names": ["researcher-1"]}, message_id=2)
        assert listed["isError"] is False
        waited = client.call("wait_agents", {"names": ["researcher-1"], "timeout_seconds": 900},
                             message_id=3)
        assert waited["isError"] is False
        assert backend.requests[0]["body"]["action"] == "list"
        assert backend.requests[1]["body"]["action"] == "wait"
        # 900 must be clamped to the backend's own ceiling, not passed through.
        assert backend.requests[1]["body"]["timeout_seconds"] == 300.0
        assert backend.requests[1]["body"]["names"] == ["researcher-1"]


def test_missing_arguments_never_reach_the_backend(client_factory):
    with FakeBackend(200, snapshot_body()) as backend:
        client = client_factory(backend.url)
        client.initialize()
        assert client.call("spawn_agent", {"name": "a"}, message_id=2)["isError"] is True
        assert client.call("spawn_agent", {"task": "任务"}, message_id=3)["isError"] is True
        assert client.call("send_message", {"name": "a"}, message_id=4)["isError"] is True
        assert client.call("nope", {}, message_id=5)["isError"] is True
        assert backend.requests == []


def test_survives_dead_backend(client_factory):
    client = client_factory(f"http://127.0.0.1:{free_port()}")
    client.initialize()
    result = client.call("check_agents", {})
    assert result["isError"] is True
    assert "无法连接子智能体后端" in result["content"][0]["text"]
    listed = client.request(3, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in listed] == TOOL_NAMES


def test_empty_roster_is_readable(client_factory):
    with FakeBackend(200, snapshot_body(agents=[], running=0)) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("check_agents", {})
        assert result["isError"] is False
        assert "(no sub-agents)" in result["content"][0]["text"]
