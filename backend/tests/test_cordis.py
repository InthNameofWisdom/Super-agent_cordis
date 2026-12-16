"""契约 3.6：Cordis 插件桥（白名单、错误映射、计数、to_thread、/internal/cordis）。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import cordis_bridge
from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]


def run(coro):
    return asyncio.run(coro)


class StubBridge(cordis_bridge.CordisBridge):
    """可注入的假传输层：记录调用线程、可设耗时、可设抛错。"""

    backend_name = "stub"

    def __init__(self, *, delay: float = 0.0, error: str | None = None) -> None:
        super().__init__(timeout=5.0)
        self.delay = delay
        self.error = error
        self.touched = 0
        self.worker_thread: int | None = None
        self.started = False
        self.closed = False

    def _start_blocking(self) -> None:
        self.started = True

    def _close_blocking(self) -> None:
        self.closed = True

    def _call_blocking(self, tool: str, arguments: dict[str, Any] | None) -> str:
        self.touched += 1
        self.worker_thread = threading.get_ident()
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise cordis_bridge.CordisError(self.error)
        return json.dumps({"tool": tool, "arguments": arguments or {}}, ensure_ascii=False)


# -- 白名单 ----------------------------------------------------------------


def test_whitelist_rejects_before_any_transport_touch():
    bridge = StubBridge()

    async def scenario():
        with pytest.raises(cordis_bridge.CordisToolNotAllowed) as excinfo:
            await bridge.call("destroy_everything", {"path": "/"})
        return str(excinfo.value)

    message = run(scenario())
    assert "destroy_everything" in message
    assert "system_info" in message, "the refusal must name the allowlist"
    assert bridge.touched == 0, "a rejected plugin never reaches the transport"
    assert bridge.stats() == {"calls": 0, "failures": 1, "backend": "stub"}


def test_allowlist_has_only_read_only_plugins():
    # search 是唯一的联网插件（契约 v1.3 P1）：一次 outbound GET、无凭据、无写入、无子进程。
    assert cordis_bridge.PLUGIN_ALLOWLIST == ("system_info", "search")


def test_closed_bridge_refuses_calls():
    bridge = StubBridge()

    async def scenario():
        await bridge.start()
        await bridge.close()
        with pytest.raises(cordis_bridge.CordisError) as excinfo:
            await bridge.call("system_info")
        return str(excinfo.value)

    message = run(scenario())
    assert "关闭" in message
    assert bridge.closed is True


# -- 错误映射与计数 --------------------------------------------------------


def test_success_and_failure_both_count():
    ok = StubBridge()
    bad = StubBridge(error="plugin blew up")

    async def scenario():
        first = await ok.call("system_info", {"verbose": True})
        with pytest.raises(cordis_bridge.CordisError) as excinfo:
            await bad.call("system_info")
        return first, str(excinfo.value)

    first, message = run(scenario())
    assert json.loads(first)["tool"] == "system_info"
    assert json.loads(first)["arguments"] == {"verbose": True}
    assert message == "plugin blew up"
    assert ok.stats() == {"calls": 1, "failures": 0, "backend": "stub"}
    assert bad.stats() == {"calls": 1, "failures": 1, "backend": "stub"}


def test_unexpected_exception_becomes_a_cordis_error():
    class Boom(StubBridge):
        def _call_blocking(self, tool, arguments):
            raise ValueError("raw runtime crash")

    bridge = Boom()

    async def scenario():
        with pytest.raises(cordis_bridge.CordisError) as excinfo:
            await bridge.call("system_info")
        return str(excinfo.value)

    assert "raw runtime crash" in run(scenario())
    assert bridge.stats()["failures"] == 1


# -- 异步约束：阻塞调用必须在工作线程里 ------------------------------------


def test_blocking_call_does_not_block_the_event_loop():
    """技术验证：0.3s 的同步阻塞调用期间，事件循环必须还能跑 ticker。"""

    bridge = StubBridge(delay=0.3)
    ticks = 0

    async def ticker(stop: asyncio.Event) -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    async def scenario():
        stop = asyncio.Event()
        ticking = asyncio.create_task(ticker(stop))
        result = await bridge.call("system_info")
        stop.set()
        await ticking
        return result

    started = time.monotonic()
    result = run(scenario())
    elapsed = time.monotonic() - started
    assert "system_info" in result
    assert elapsed >= 0.3, "the stub really slept"
    assert ticks >= 10, f"event loop kept running during the blocking call (ticks={ticks})"
    assert bridge.worker_thread is not None
    assert bridge.worker_thread != threading.get_ident(), "the call ran off the event-loop thread"


# -- 真实 sidecar ----------------------------------------------------------


@pytest.mark.skipif(not shutil.which("node"), reason="node is required for the sidecar backend")
def test_sidecar_system_info_matches_the_real_machine():
    bridge = cordis_bridge.SidecarBridge(timeout=15.0)
    expected_node = subprocess.run(
        [shutil.which("node") or "node", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()

    async def scenario():
        await bridge.start()
        try:
            return await bridge.call("system_info")
        finally:
            await bridge.close()

    payload = json.loads(run(scenario()))
    assert payload["platform"] == sys.platform, (payload["platform"], sys.platform)
    assert payload["node"] == expected_node, (payload["node"], expected_node)
    assert payload["cpu_count"] == os.cpu_count(), (payload["cpu_count"], os.cpu_count())
    assert payload["cwd"] == str(ROOT), payload["cwd"]
    assert payload["pid"] > 0
    assert payload["memory_total_mb"] > 0
    assert bridge.stats() == {"calls": 1, "failures": 0, "backend": "sidecar"}
    assert bridge._proc is None, "close() reaped the sidecar process"


@pytest.mark.skipif(not shutil.which("node"), reason="node is required for the sidecar backend")
def test_sidecar_bad_script_is_unavailable_not_a_crash():
    bridge = cordis_bridge.SidecarBridge(script=ROOT / "backend" / "cordis" / "missing.mjs")

    async def scenario():
        with pytest.raises(cordis_bridge.CordisUnavailable) as excinfo:
            await bridge.start()
        return str(excinfo.value)

    assert "missing.mjs" in run(scenario())


def test_pycordis_missing_module_is_unavailable():
    bridge = cordis_bridge.PycordisBridge(module_name="pycordis_not_installed_here")

    async def scenario():
        with pytest.raises(cordis_bridge.CordisUnavailable) as excinfo:
            await bridge.start()
        return str(excinfo.value)

    message = run(scenario())
    assert "pycordis" in message
    assert "sidecar" in message, "the error must point at the working backend"


def test_pycordis_connection_failure_is_unavailable(monkeypatch):
    """Windows 上的真实失败形状：import 成功、连接时 pass_fds 断言炸掉。"""

    def factory(**_kwargs):
        raise AssertionError("pass_fds not supported on Windows")

    monkeypatch.setitem(sys.modules, "pycordis_fake", types.SimpleNamespace(Client=factory))
    bridge = cordis_bridge.PycordisBridge(module_name="pycordis_fake")

    async def scenario():
        with pytest.raises(cordis_bridge.CordisUnavailable) as excinfo:
            await bridge.start()
        return str(excinfo.value)

    assert "pass_fds" in run(scenario())


def test_pycordis_adapter_calls_the_client_off_the_loop(monkeypatch):
    seen: dict[str, Any] = {}

    class FakeClient:
        def __init__(self, plugins=None) -> None:
            seen["plugins"] = plugins

        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            seen["thread"] = threading.get_ident()
            seen["args"] = (name, arguments)
            return {"plugin": name, "echo": arguments}

        def close(self) -> None:
            seen["closed"] = True

    monkeypatch.setitem(sys.modules, "pycordis_fake2", types.SimpleNamespace(Client=FakeClient))
    bridge = cordis_bridge.PycordisBridge(module_name="pycordis_fake2")

    async def scenario():
        await bridge.start()
        try:
            return await bridge.call("system_info", {"a": 1})
        finally:
            await bridge.close()

    assert json.loads(run(scenario()))["plugin"] == "system_info"
    assert seen["plugins"] == ["system_info", "search"], "only whitelisted plugins are handed to the runtime"
    assert seen["args"] == ("system_info", {"a": 1})
    assert seen["thread"] != threading.get_ident()
    assert seen["closed"] is True
    assert bridge.stats() == {"calls": 1, "failures": 0, "backend": "pycordis"}


def test_unknown_backend_name_is_unavailable():
    with pytest.raises(cordis_bridge.CordisUnavailable):
        cordis_bridge.create_bridge(backend="telepathy")
    assert isinstance(cordis_bridge.create_bridge(backend="sidecar"), cordis_bridge.SidecarBridge)
    assert isinstance(
        cordis_bridge.create_bridge(backend="pycordis"), cordis_bridge.PycordisBridge
    )

# -- /internal/cordis、/health、lifespan ----------------------------------


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.01,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
    )
    base.update(overrides)
    return Settings(**base)


async def open_app(settings: Settings, client_addr: tuple[str, int] = ("127.0.0.1", 43210)):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client_addr), base_url="http://test"
    )
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


def test_disabled_by_default_starts_nothing_and_returns_409():
    settings = make_settings()
    assert settings.cordis_enabled is False
    assert settings.cordis_backend == "sidecar"
    assert settings.cordis_timeout == 10.0

    async def scenario():
        app, client = await open_app(settings)
        try:
            health = await client.get("/health")
            call = await client.post("/internal/cordis", json={"tool": "system_info"})
            stats = await client.get("/internal/cordis/stats")
            return health.json(), call, stats.json(), app.state.runtime.cordis
        finally:
            await shutdown(app, client)

    health, call, stats, bridge = run(scenario())
    assert health["cordis"] == {"enabled": False, "backend": None}
    assert bridge is None, "CORDIS_ENABLED=0 must not spawn anything"
    assert call.status_code == 409
    assert stats == {
        "enabled": False,
        "backend": None,
        "calls": 0,
        "failures": 0,
        "allowlist": ["system_info", "search"],
    }


def test_internal_cordis_from_non_loopback_is_403():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings, client_addr=("10.1.2.3", 50000))
        try:
            return await client.post("/internal/cordis", json={"tool": "system_info"})
        finally:
            await shutdown(app, client)

    assert run(scenario()).status_code == 403


def test_health_reports_the_running_backend_and_call_counts():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        stub = StubBridge()
        await stub.start()
        runtime.cordis = stub
        try:
            health = (await client.get("/health")).json()
            ok = await client.post("/internal/cordis", json={"tool": "system_info"})
            refused = await client.post("/internal/cordis", json={"tool": "rm_rf"})
            stats = (await client.get("/internal/cordis/stats")).json()
            return health, ok, refused, stats
        finally:
            await shutdown(app, client)

    health, ok, refused, stats = run(scenario())
    assert health["cordis"] == {"enabled": True, "backend": "stub"}
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert json.loads(ok.json()["result"]) == {"tool": "system_info", "arguments": {}}
    assert refused.status_code == 200
    assert refused.json()["ok"] is False
    assert "rm_rf" in refused.json()["error"]
    assert stats["calls"] == 1 and stats["failures"] == 1
    assert stats["enabled"] is True and stats["backend"] == "stub"


def test_failing_plugin_returns_ok_false_not_a_500():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        app.state.runtime.cordis = StubBridge(error="plugin unavailable")
        try:
            return await client.post("/internal/cordis", json={"tool": "system_info"})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": "plugin unavailable"}


def test_enabled_startup_and_shutdown_own_the_sidecar():
    if not shutil.which("node"):
        pytest.skip("node is required for the sidecar backend")
    settings = make_settings(cordis_enabled=True, cordis_backend="sidecar", cordis_timeout=15.0)
    holder: dict[str, Any] = {}

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        bridge = runtime.cordis
        holder["bridge"] = bridge
        try:
            holder["health"] = (await client.get("/health")).json()
            holder["call"] = (await client.post("/internal/cordis", json={"tool": "system_info"})).json()
        finally:
            await shutdown(app, client)

    run(scenario())
    assert holder["health"]["cordis"] == {"enabled": True, "backend": "sidecar"}
    assert holder["call"]["ok"] is True
    assert json.loads(holder["call"]["result"])["platform"] == sys.platform
    assert holder["bridge"]._proc is None, "lifespan shutdown reaped the sidecar"


def test_broken_backend_does_not_take_the_api_down(monkeypatch):
    """pycordis 起不来时：/health enabled=false、/internal/cordis 409、后端照常提供服务。"""

    class Broken(cordis_bridge.CordisBridge):
        backend_name = "pycordis"

        def _start_blocking(self) -> None:
            raise cordis_bridge.CordisUnavailable("pass_fds not supported on Windows")

        def _close_blocking(self) -> None:
            return None

        def _call_blocking(self, tool, arguments):
            return ""

    monkeypatch.setattr(
        cordis_bridge, "create_bridge", lambda **_kwargs: Broken(timeout=1.0)
    )
    settings = make_settings(cordis_enabled=True, cordis_backend="pycordis")

    async def scenario():
        app, client = await open_app(settings)
        try:
            health = (await client.get("/health")).json()
            call = await client.post("/internal/cordis", json={"tool": "system_info"})
            return health, call, app.state.runtime.cordis
        finally:
            await shutdown(app, client)

    health, call, bridge = run(scenario())
    assert health["ok"] is True
    assert health["cordis"] == {"enabled": False, "backend": None}
    assert call.status_code == 409
    assert bridge is None
