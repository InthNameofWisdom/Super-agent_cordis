"""cordis MCP server：一行 JSON-RPC 进、一行出；HTTP 后端在这里是假的。"""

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
SERVER = BACKEND_DIR / "mcp" / "cordis_server.py"
ROOT = BACKEND_DIR.parent
SYSTEM_INFO = json.dumps(
    {"platform": "win32", "cpu_count": 16, "node": "v24.16.0"}, ensure_ascii=False
)


class FakeBackend:
    """固定答复的 /internal/cordis：按测试指定 (status, body)。"""

    def __init__(self, status: int = 200, body: Any = None, health: Any = None) -> None:
        self.status = status
        self.body = body if body is not None else {}
        # /health 决定 tools/list 的可见性（契约 3.6：未启用时工具不出现）。
        self.health = health if health is not None else {"ok": True, "cordis": {"enabled": True, "backend": "sidecar"}}
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None

    def __enter__(self) -> "FakeBackend":
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                data = json.dumps(backend.health, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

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
        threading.Thread(target=httpd.serve_forever, name="fake-cordis-backend", daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def dead_port() -> int:
    """一个确定没人监听的端口：用来证明"后端不可用"不会打断 stdio 循环。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return port


class McpClient:
    def __init__(self, backend_url: str, **extra_env: str) -> None:
        env = dict(
            os.environ,
            CORDIS_BACKEND_URL=backend_url,
            PYTHONIOENCODING="utf-8",
            PYTHONUNBUFFERED="1",
            **extra_env,
        )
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
        assert line.strip(), "cordis MCP server produced no reply"
        return json.loads(line)

    def request(self, message_id: Any, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        return self.recv()

    def initialize(self) -> dict[str, Any]:
        reply = self.request(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def call(self, name: str, arguments: dict[str, Any] | None = None, message_id: Any = 2) -> dict[str, Any]:
        return self.request(message_id, "tools/call", {"name": name, "arguments": arguments or {}})["result"]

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


def test_tool_is_hidden_when_the_bridge_is_disabled(client_factory):
    """契约 3.6：未启用时该工具不出现（tools/list 返回空表），而不是"出现但一调就错"。"""

    with FakeBackend(health={"ok": True, "cordis": {"enabled": False, "backend": None}}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        listed = client.request(2, "tools/list")["result"]["tools"]
        assert listed == []
        # 即便硬调，也是"未启用"的工具错误，不是 500/崩溃。
        result = client.call("execute_cordis_tool", {"name": "system_info"}, message_id=3)
        assert result["isError"] is True


def test_tool_stays_visible_when_health_is_unreachable(client_factory):
    """探测失败不能永久剥夺这个工具：后端没起时仍然列出，调用本身会给出清楚错误。"""

    client = client_factory(f"http://127.0.0.1:{dead_port()}")
    client.initialize()
    listed = client.request(2, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["execute_cordis_tool"]


def test_initialize_and_tools_list(client_factory):
    with FakeBackend() as backend:
        client = client_factory(backend.url)
        init = client.initialize()
        assert init["result"]["protocolVersion"] == "2024-11-05"
        assert init["result"]["capabilities"] == {"tools": {}}
        assert init["result"]["serverInfo"]["name"] == "cordis"

        listed = client.request(2, "tools/list")["result"]["tools"]
        assert [tool["name"] for tool in listed] == ["execute_cordis_tool"]
        assert listed[0]["inputSchema"]["required"] == ["name"]
        assert "system_info" in listed[0]["description"]


def test_call_posts_the_tool_and_returns_the_plugin_text(client_factory):
    with FakeBackend(200, {"ok": True, "result": SYSTEM_INFO}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("execute_cordis_tool", {"name": "system_info"})
        assert result["isError"] is False
        assert result["content"][0]["text"] == SYSTEM_INFO
        assert backend.requests[0]["path"] == "/internal/cordis"
        assert backend.requests[0]["body"] == {"tool": "system_info"}


def test_arguments_are_forwarded_and_structured_results_are_serialized(client_factory):
    with FakeBackend(200, {"ok": True, "result": {"hostname": "nahida-desktop"}}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("execute_cordis_tool", {"name": "system_info", "arguments": {"x": 1}})
        assert result["isError"] is False
        assert json.loads(result["content"][0]["text"]) == {"hostname": "nahida-desktop"}
        assert backend.requests[0]["body"] == {"tool": "system_info", "arguments": {"x": 1}}


def test_disabled_backend_is_an_error_saying_it_is_not_enabled(client_factory):
    with FakeBackend(409, {"detail": "cordis disabled (CORDIS_ENABLED=0)"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("execute_cordis_tool", {"name": "system_info"})
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "未启用" in text
        assert "CORDIS_ENABLED=1" in text


def test_non_loopback_and_plugin_failures_keep_the_backend_text(client_factory):
    with FakeBackend(403, {"detail": "loopback only"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        assert "回环" in client.call("execute_cordis_tool", {"name": "system_info"})["content"][0]["text"]

    with FakeBackend(200, {"ok": False, "error": "plugin 未注册：rm_rf"}) as backend:
        client = client_factory(backend.url)
        client.initialize()
        result = client.call("execute_cordis_tool", {"name": "rm_rf"})
        assert result["isError"] is True
        assert "rm_rf" in result["content"][0]["text"]


def test_missing_name_and_unknown_tool_are_tool_errors(client_factory):
    with FakeBackend() as backend:
        client = client_factory(backend.url)
        client.initialize()
        missing = client.call("execute_cordis_tool", {})
        assert missing["isError"] is True
        assert "name" in missing["content"][0]["text"]
        unknown = client.call("other_tool", {}, message_id=3)
        assert unknown["isError"] is True
        assert "未知工具" in unknown["content"][0]["text"]
        assert backend.requests == [], "a malformed call never reaches the backend"


def test_unreachable_backend_does_not_crash_the_stdio_loop(client_factory):
    client = client_factory(f"http://127.0.0.1:{dead_port()}")
    client.initialize()
    first = client.call("execute_cordis_tool", {"name": "system_info"})
    assert first["isError"] is True
    assert "无法连接" in first["content"][0]["text"]
    # 同一条 stdio 会话还活着：再来一次 ping 必须仍有应答。
    assert client.request(3, "ping")["result"] == {}
    second = client.call("execute_cordis_tool", {"name": "system_info"}, message_id=4)
    assert second["isError"] is True
