"""Contract 3.5: sub-agent roster state machine, concurrency gate, wait, /internal/agents."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from app.agents import (
    AgentBusy,
    AgentLimitReached,
    AgentNotFound,
    AgentRoster,
    CHILD_SYSTEM_PROMPT,
    STATE_FAILED,
    STATE_FINISHED,
    STATE_RUNNING,
    STATE_SPAWNED,
)
from app.config import Settings
from app.fake_session import FakeSession
from app.main import create_app
from app.questions import NoActiveTurn


def run(coro):
    return asyncio.run(coro)


class SilentSession(FakeSession):
    """Never settles and emits nothing: the timeout / parent-turn-ended path."""

    def events(self) -> Any:
        return _Never()

    async def prompt(self, text: str) -> None:
        await asyncio.sleep(3600)


class FailingSession(FakeSession):
    async def prompt(self, text: str) -> None:
        raise RuntimeError("child exploded")


class SteerableSession(FakeSession):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.steered: list[str] = []

    def steer(self, text: str) -> None:
        self.steered.append(text)


class _Never:
    def __aiter__(self) -> "_Never":
        return self

    async def __anext__(self) -> dict[str, Any]:
        await asyncio.sleep(3600)
        raise StopAsyncIteration


class Sink:
    """Captures the snapshots the roster broadcasts (the SSE side)."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    def __call__(self, payload: dict[str, Any]) -> None:
        self.frames.append(dict(payload))

    def states(self, name: str) -> list[str]:
        return [frame["state"] for frame in self.frames if frame["name"] == name]


def make_roster(sink: Sink | None, factory, **overrides: Any) -> AgentRoster:
    base: dict[str, Any] = {
        "limit": 2,
        "timeout": 5.0,
        "model": "fake-1",
        "wait_default": 0.5,
        "wait_max": 2.0,
    }
    base.update(overrides)

    async def afactory():
        produced = factory()
        return await produced if asyncio.iscoroutine(produced) else produced

    return AgentRoster("s-test", factory=afactory, on_change=sink, **base)


async def wait_for_state(roster: AgentRoster, agent_id: str, state: str, timeout: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        agent = next((item for item in roster.agents() if item.agent_id == agent_id), None)
        if agent is not None and agent.state == state:
            return agent
        await asyncio.sleep(0.01)
    raise AssertionError(f"agent {agent_id} never reached {state}")


# -- roster: state machine -------------------------------------------------


def test_spawn_runs_and_finishes_with_result():
    async def scenario():
        sink = Sink()
        roster = make_roster(sink, lambda: FakeSession(step_delay=0.01))
        agent = await roster.spawn("researcher-1", "统计 docs 下章节数")
        assert agent.state == STATE_SPAWNED
        assert agent.agent_id.startswith("sub-")
        done = await wait_for_state(roster, agent.agent_id, STATE_FINISHED)
        await roster.aclose()
        return agent, done, sink

    agent, done, sink = run(scenario())
    assert done.result
    assert done.error is None
    assert done.duration_ms >= 0
    assert done.turns >= 1
    states = sink.states("researcher-1")
    assert states[0] == STATE_SPAWNED
    assert STATE_RUNNING in states
    assert states[-1] == STATE_FINISHED
    assert sink.frames[-1]["running"] == 0
    assert sink.frames[-1]["limit"] == 2


def test_unique_ids_and_name_reuse_creates_a_new_agent():
    async def scenario():
        roster = make_roster(None, lambda: FakeSession(step_delay=0.01))
        first = await roster.spawn("scout", "任务一")
        await wait_for_state(roster, first.agent_id, STATE_FINISHED)
        second = await roster.spawn("scout", "任务二")
        await wait_for_state(roster, second.agent_id, STATE_FINISHED)
        ids = {agent.agent_id for agent in roster.agents()}
        await roster.aclose()
        return first, second, ids

    first, second, ids = run(scenario())
    assert first.agent_id != second.agent_id
    assert len(ids) == 2


def test_same_name_while_running_is_refused():
    async def scenario():
        roster = make_roster(None, lambda: SilentSession())
        await roster.spawn("dup", "任务")
        with pytest.raises(AgentBusy) as excinfo:
            await roster.spawn("dup", "任务")
        roster.fail_unfinished("parent turn ended")
        await roster.aclose()
        return str(excinfo.value)

    message = run(scenario())
    assert "still running" in message
    assert "dup" in message


def test_limit_rejects_with_running_roster_in_text():
    async def scenario():
        roster = make_roster(None, lambda: SilentSession(), limit=2)
        await roster.spawn("a", "任务 a")
        await roster.spawn("b", "任务 b")
        with pytest.raises(AgentLimitReached) as excinfo:
            await roster.spawn("c", "任务 c")
        roster.fail_unfinished("parent turn ended")
        await roster.aclose()
        return str(excinfo.value)

    message = run(scenario())
    assert message == (
        "sub-agent limit reached (limit=2, running: a, b)."
        " Use wait_agents or reduce the fan-out."
    )


def test_wait_times_out_without_busy_polling():
    async def scenario():
        roster = make_roster(None, lambda: SilentSession(), wait_default=0.05, wait_max=0.2)
        await roster.spawn("slow", "任务")
        started = time.monotonic()
        payload = await roster.wait()
        elapsed = time.monotonic() - started
        roster.fail_unfinished("parent turn ended")
        await roster.aclose()
        return payload, elapsed

    payload, elapsed = run(scenario())
    assert payload["status"] == "timeout"
    assert payload["running"] == 1
    assert elapsed < 1.0


def test_wait_returns_as_soon_as_every_child_is_terminal():
    async def scenario():
        roster = make_roster(None, lambda: FakeSession(step_delay=0.01), limit=4)
        for name in ("a", "b", "c"):
            await roster.spawn(name, f"任务 {name}")
        payload = await roster.wait(timeout=5.0)
        await roster.aclose()
        return payload

    payload = run(scenario())
    assert payload["status"] == "finished"
    assert payload["running"] == 0
    assert len(payload["agents"]) == 3
    assert all(agent["state"] == STATE_FINISHED and agent["result"] for agent in payload["agents"])
    assert len({agent["id"] for agent in payload["agents"]}) == 3


def test_timeout_marks_agent_failed():
    async def scenario():
        roster = make_roster(None, lambda: SilentSession(), timeout=0.2)
        agent = await roster.spawn("slow", "任务")
        failed = await wait_for_state(roster, agent.agent_id, STATE_FAILED, timeout=3.0)
        await roster.aclose()
        return failed

    failed = run(scenario())
    assert "timeout" in (failed.error or "")


def test_exception_marks_agent_failed():
    async def scenario():
        roster = make_roster(None, lambda: FailingSession())
        agent = await roster.spawn("boom", "任务")
        failed = await wait_for_state(roster, agent.agent_id, STATE_FAILED, timeout=3.0)
        await roster.aclose()
        return failed

    failed = run(scenario())
    assert failed.error and "exception" in failed.error
    assert "child exploded" in failed.error


def test_spawn_failure_marks_agent_failed():
    async def factory():
        raise RuntimeError("cannot start")

    async def scenario():
        roster = make_roster(None, factory)
        agent = await roster.spawn("ghost", "任务")
        await roster.aclose()
        return agent

    agent = run(scenario())
    assert agent.state == STATE_FAILED
    assert "spawn failed" in (agent.error or "")


def test_parent_turn_end_fails_unfinished_children():
    async def scenario():
        sink = Sink()
        roster = make_roster(sink, lambda: SilentSession())
        agent = await roster.spawn("leftover", "任务")
        await wait_for_state(roster, agent.agent_id, STATE_RUNNING)
        failed_count = roster.fail_unfinished("parent turn ended")
        await roster.aclose()
        return agent, failed_count, sink

    agent, count, sink = run(scenario())
    assert count == 1
    assert agent.state == STATE_FAILED
    assert agent.error == "parent turn ended"
    assert sink.frames[-1]["state"] == STATE_FAILED
    assert sink.frames[-1]["error"] == "parent turn ended"


def test_message_steers_running_agent_and_refuses_finished_one():
    async def scenario():
        holder: dict[str, Any] = {}

        async def factory():
            holder["session"] = SteerableSession(step_delay=0.05)
            return holder["session"]

        roster = make_roster(None, factory)
        agent = await roster.spawn("steer-me", "任务")
        roster.message("steer-me", "只看 docs 目录")
        await wait_for_state(roster, agent.agent_id, STATE_FINISHED)
        with pytest.raises(AgentBusy) as excinfo:
            roster.message("steer-me", "再说一句")
        with pytest.raises(AgentNotFound):
            roster.message("nobody", "在吗")
        with pytest.raises(AgentNotFound):
            await roster.wait(["nobody"], timeout=0.05)
        await roster.aclose()
        return holder["session"], str(excinfo.value)

    session, message = run(scenario())
    assert session.steered == ["只看 docs 目录"]
    assert "not running" in message


def test_snapshot_and_stats_aggregate_child_tokens():
    async def scenario():
        roster = make_roster(None, lambda: FakeSession(step_delay=0.01))
        agent = await roster.spawn("usage", "任务")
        await wait_for_state(roster, agent.agent_id, STATE_FINISHED)
        snapshot = roster.snapshot()
        stats = roster.stats()
        await roster.aclose()
        return snapshot, stats

    snapshot, stats = run(scenario())
    assert snapshot["session_id"] == "s-test"
    assert snapshot["tokens_included"] is True
    assert snapshot["tokens"]["total"] > 0
    assert stats["count"] == 1
    assert stats["running"] == 0
    assert stats["limit"] == 2
    assert stats["tokens_included"] is True
    agent = snapshot["agents"][0]
    assert set(agent) >= {"id", "name", "state", "task", "result", "error", "turns", "duration_ms",
                          "model", "running", "limit", "started_at"}


# -- runtime: parent resolution and the child session factory --------------


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.01,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
        subagent_limit=2,
        subagent_timeout=5.0,
        subagent_wait_default=1.0,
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


def test_resolve_parent_cases():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        entry, _ = await runtime.registry.get_or_create(None)
        queue = asyncio.Queue()
        try:
            with pytest.raises(NoActiveTurn):
                runtime.resolve_parent(None)
            runtime.registry.streams.register(entry.session_id, queue)
            assert runtime.resolve_parent(None) == entry.session_id
            other = "s-other"
            other_queue = asyncio.Queue()
            runtime.registry.streams.register(other, other_queue)
            runtime.note_mcp_call(other, {"name": "mcp", "arguments": {"name": "spawn_agent",
                                                                     "task": "任务 x"}})
            assert runtime.resolve_parent(None, name="spawn_agent", task="任务 x") == other
            assert runtime.resolve_parent(entry.session_id) == entry.session_id
        finally:
            runtime.registry.streams.unregister(entry.session_id, queue)
            runtime.registry.streams.unregister("s-other", other_queue)
            await shutdown(app, client)

    run(scenario())


def test_child_session_is_read_only(monkeypatch):
    import super_sdk

    captured: dict[str, Any] = {}

    class DummySession:
        async def aclose(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def fake_create(**kwargs: Any) -> DummySession:
        captured.update(kwargs)
        return DummySession()

    monkeypatch.setattr(super_sdk.Session, "create", fake_create)
    settings = Settings(mode="real", provider="local", model="qwen3.8-27b", api_key="k")
    app = create_app(settings)
    runtime = app.state.runtime

    session = run(runtime._create_child_session())
    assert isinstance(session, object)
    assert captured["tools"] == ["read", "ls", "grep", "find"]
    assert "mcp" not in captured["tools"]
    assert captured["append_system_prompt"] == CHILD_SYSTEM_PROMPT


# -- /internal/agents and GET /agent/{sid}/agents --------------------------


def test_internal_agents_from_non_loopback_is_403():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings, client_addr=("10.1.2.3", 50000))
        try:
            return await client.post("/internal/agents", json={"action": "list"})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 403


def test_internal_agents_without_active_turn_is_409():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            return await client.post(
                "/internal/agents", json={"action": "spawn", "name": "a", "task": "任务"}
            )
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "no active turn"}


def test_internal_agents_flow_and_snapshot_endpoint():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        entry, _ = await runtime.registry.get_or_create(None)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        runtime.registry.streams.register(entry.session_id, queue)
        try:
            spawned = await client.post(
                "/internal/agents",
                json={"action": "spawn", "name": "researcher-1", "task": "统计 docs 下章节数"},
            )
            listed = await client.post("/internal/agents", json={"action": "list"})
            waited = await client.post(
                "/internal/agents", json={"action": "wait", "timeout_seconds": 5}
            )
            snapshot = await client.get(f"/agent/{entry.session_id}/agents")
            idle = await client.post(
                "/internal/agents", json={"action": "message", "name": "researcher-1",
                                          "message": "再说一句"},
            )
            unknown = await client.get("/agent/s-nope/agents")
            stats = await client.get(f"/agent/{entry.session_id}/stats")
            frames = []
            while not queue.empty():
                kind, value = queue.get_nowait()
                frames.append((kind, value.event, value.data))
            return spawned, listed, waited, snapshot, idle, unknown, stats, frames
        finally:
            runtime.registry.streams.unregister(entry.session_id, queue)
            await shutdown(app, client)

    spawned, listed, waited, snapshot, idle, unknown, stats, frames = run(scenario())
    assert spawned.status_code == 200
    agent = spawned.json()["agent"]
    assert agent["id"].startswith("sub-")
    assert agent["name"] == "researcher-1"
    assert agent["state"] == STATE_SPAWNED
    assert agent["limit"] == 2

    assert listed.json()["running"] >= 0
    assert waited.json()["status"] == "finished"
    assert waited.json()["agents"][0]["result"]

    body = snapshot.json()
    assert body["tokens_included"] is True
    assert body["agents"][0]["state"] == STATE_FINISHED
    assert body["agents"][0]["tools"] == ["read"]

    assert idle.status_code == 409
    assert unknown.status_code == 404
    assert stats.json()["subagents"]["limit"] == 2
    assert stats.json()["subagents"]["tokens_included"] is True

    agent_frames = [item for item in frames if item[1] == "agent"]
    assert agent_frames, "no agent snapshot frame reached the live stream"
    assert agent_frames[0][2]["state"] == STATE_SPAWNED
    assert {item[2]["state"] for item in agent_frames} >= {STATE_SPAWNED, STATE_RUNNING, STATE_FINISHED}
    assert all(set(item[2]) == {
        "id", "name", "state", "task", "result", "error", "turns", "duration_ms",
        "model", "running", "limit", "started_at",
    } for item in agent_frames)


def test_internal_agents_over_limit_is_429_with_the_roster_text():
    settings = make_settings(subagent_limit=1, fake_step_delay=5.0)

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        entry, _ = await runtime.registry.get_or_create(None)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        runtime.registry.streams.register(entry.session_id, queue)
        try:
            first = await client.post(
                "/internal/agents", json={"action": "spawn", "name": "a", "task": "任务 a"}
            )
            second = await client.post(
                "/internal/agents", json={"action": "spawn", "name": "b", "task": "任务 b"}
            )
            return first, second
        finally:
            runtime.registry.streams.unregister(entry.session_id, queue)
            await shutdown(app, client)

    first, second = run(scenario())
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["detail"] == (
        "sub-agent limit reached (limit=1, running: a)."
        " Use wait_agents or reduce the fan-out."
    )


def test_internal_agents_validates_input():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        entry, _ = await runtime.registry.get_or_create(None)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        runtime.registry.streams.register(entry.session_id, queue)
        try:
            no_name = await client.post("/internal/agents", json={"action": "spawn", "task": "任务"})
            no_task = await client.post("/internal/agents", json={"action": "spawn", "name": "a"})
            bad = await client.post("/internal/agents", json={"action": "explode"})
            unknown_wait = await client.post(
                "/internal/agents", json={"action": "wait", "names": ["ghost"],
                                          "timeout_seconds": 0.2},
            )
            return no_name, no_task, bad, unknown_wait
        finally:
            runtime.registry.streams.unregister(entry.session_id, queue)
            await shutdown(app, client)

    no_name, no_task, bad, unknown_wait = run(scenario())
    assert no_name.status_code == 422
    assert no_task.status_code == 422
    assert bad.status_code == 422
    assert unknown_wait.status_code == 404
