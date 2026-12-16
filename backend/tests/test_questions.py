"""Contract §3.3: pending question table, /internal/questions and /agent/{sid}/answer."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from app import sdk_bridge
from app.config import ROOT_DIR, Settings
from app.main import Runtime, _is_ask_call, create_app
from app.questions import (
    AlreadyAnswered,
    NoActiveTurn,
    QuestionNotFound,
    QuestionRegistry,
)
from app.sessions import SessionEntry

from .helpers import FakeEvent, parse_sse, terminal_events

BACKEND_DIR = Path(__file__).resolve().parents[1]
# requestTimeoutMs of the project .mcp.json must exceed the backend's own TTL cap.
MAX_QUESTION_TIMEOUT_MS = 330_000


def run(coro):
    return asyncio.run(coro)


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.3,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
        question_timeout=5.0,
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


async def wait_until(predicate, timeout: float = 10.0, label: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {label}")


# -- registry unit tests ---------------------------------------------------


class RecordingSink:
    def __init__(self, *, active: bool = True) -> None:
        self.active = active
        self.events: list[sdk_bridge.SseEvent] = []

    def broadcast(self, event: sdk_bridge.SseEvent) -> int:
        if not self.active:
            return 0
        self.events.append(event)
        return 1

    def has_active_turn(self) -> bool:
        return self.active


def make_registry(sink: RecordingSink, **kwargs) -> QuestionRegistry:
    return QuestionRegistry(
        broadcast=sink.broadcast, has_active_turn=sink.has_active_turn, **kwargs
    )


def test_registry_answered_round_trip():
    sink = RecordingSink()

    async def scenario():
        registry = make_registry(sink)
        pending = registry.create(
            question="您希望怎么重启？",
            header="重启方式",
            options=[{"label": "我从 IDE 重启", "description": "推荐"}, {"label": "你来停旧进程"}],
        )
        waiter = asyncio.create_task(registry.wait(pending))
        await asyncio.sleep(0)
        answer = registry.answer(pending.question_id, ["我从 IDE 重启"], None)
        result = await waiter
        return pending, answer, result

    pending, answer, result = run(scenario())
    assert answer == {"labels": ["我从 IDE 重启"], "custom": None}
    assert result == {"status": "answered", "answer": answer}
    event = sink.events[0]
    assert event.event == "question"
    assert event.data["question_id"] == pending.question_id
    assert set(event.data) == {
        "question_id",
        "header",
        "question",
        "options",
        "multi_select",
        "allow_custom",
    }
    assert event.data["header"] == "重启方式"
    assert event.data["options"] == [
        {"label": "我从 IDE 重启", "description": "推荐"},
        {"label": "你来停旧进程", "description": None},
    ]
    assert event.data["multi_select"] is False and event.data["allow_custom"] is True


def test_registry_repeat_answer_is_already_answered():
    sink = RecordingSink()

    async def scenario():
        registry = make_registry(sink)
        pending = registry.create(question="继续吗？")
        assert pending.data["header"] == ""  # a JS frontend may type header as plain string
        registry.answer(pending.question_id, ["继续"], None)
        with pytest.raises(AlreadyAnswered):
            registry.answer(pending.question_id, ["停"], None)
        return registry, pending.question_id

    registry, question_id = run(scenario())
    # Still on file (so a repeat answer is 409, not 404) until ANSWERED_TTL expires.
    assert registry.pending_ids() == [question_id]


def test_registry_unknown_question_not_found():
    sink = RecordingSink()
    registry = make_registry(sink)
    with pytest.raises(QuestionNotFound):
        asyncio.run(registry.answer("q-missing", ["x"], None))


def test_registry_timeout_returns_timeout_and_expires():
    sink = RecordingSink()

    async def scenario():
        registry = make_registry(sink)
        pending = registry.create(question="有人吗？", timeout_seconds=0.05)
        result = await registry.wait(pending)
        with pytest.raises(QuestionNotFound):
            registry.answer(pending.question_id, ["晚了"], None)
        return result

    assert run(scenario()) == {"status": "timeout", "answer": None}


def test_registry_timeout_is_clamped_to_max():
    sink = RecordingSink()

    async def scenario():
        registry = make_registry(sink, default_timeout=300.0, max_timeout=900.0)
        pending = registry.create(question="多久？", timeout_seconds=100000)
        return pending.timeout

    assert run(scenario()) == 900.0


def test_registry_no_active_turn_raises():
    sink = RecordingSink(active=False)
    registry = make_registry(sink)
    with pytest.raises(NoActiveTurn):
        asyncio.run(registry.create(question="有人吗？"))


# -- endpoint tests --------------------------------------------------------


def test_internal_questions_without_stream_is_409():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/internal/questions", json={"question": "在吗？"})
            return response
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "no active turn"}


def test_internal_questions_from_non_loopback_is_403():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings, client_addr=("10.1.2.3", 50000))
        try:
            return await client.post("/internal/questions", json={"question": "在吗？"})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 403


def test_answer_status_codes():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            unknown = await client.post(
                "/agent/s-nope/answer", json={"question_id": "q-missing", "labels": ["A"]}
            )
            empty = await client.post(
                "/agent/s-nope/answer", json={"question_id": "q-missing", "labels": []}
            )
            return unknown, empty
        finally:
            await shutdown(app, client)

    unknown, empty = run(scenario())
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "question not found"}
    assert empty.status_code == 422


def test_question_event_injected_and_answer_resolves():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        registry = app.state.runtime.questions
        try:
            stream_task = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "提问测试"})
            )
            await wait_until(lambda: len(app.state.runtime.registry.streams) > 0, label="a live stream")
            session_id = app.state.runtime.registry.streams.session_ids()[0]

            ask_task = asyncio.create_task(
                client.post(
                    "/internal/questions",
                    json={
                        "question": "需要重启应用，您希望怎么重启？",
                        "header": "重启方式",
                        "options": [{"label": "我从 IDE 重启", "description": "推荐"}],
                        "multi_select": False,
                        "allow_custom": True,
                        "timeout_seconds": 5,
                    },
                )
            )
            await wait_until(lambda: bool(registry.pending_ids()), label="a registered question")
            question_id = registry.pending_ids()[0]

            answer = await client.post(
                f"/agent/{session_id}/answer",
                json={"question_id": question_id, "labels": ["我从 IDE 重启"], "custom": None},
            )
            repeat = await client.post(
                f"/agent/{session_id}/answer",
                json={"question_id": question_id, "labels": ["我从 IDE 重启"], "custom": None},
            )
            ask = await ask_task
            stream = await stream_task
            return session_id, question_id, answer, repeat, ask, stream.text
        finally:
            await shutdown(app, client)

    session_id, question_id, answer, repeat, ask, raw = run(scenario())
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "ok": True,
        "question_id": question_id,
        "answer": {"labels": ["我从 IDE 重启"], "custom": None},
    }
    assert repeat.status_code == 409
    assert repeat.json() == {"detail": "already answered"}
    assert ask.status_code == 200
    assert ask.json() == {
        "question_id": question_id,
        "status": "answered",
        "answer": {"labels": ["我从 IDE 重启"], "custom": None},
    }

    events = parse_sse(raw)
    names = [event["event"] for event in events]
    assert names[0] == "session"
    assert "question" in names, names
    questions = [event for event in events if event["event"] == "question"]
    assert len(questions) == 1
    data = questions[0]["data"]
    assert data == {
        "question_id": question_id,
        "header": "重启方式",
        "question": "需要重启应用，您希望怎么重启？",
        "options": [{"label": "我从 IDE 重启", "description": "推荐"}],
        "multi_select": False,
        "allow_custom": True,
    }
    # Mid-turn injection, never a terminal frame.
    assert names.index("question") < names.index(events[-1]["event"])
    assert len(terminal_events(events)) == 1
    assert events[-1]["event"] == "done"


def test_internal_questions_times_out_when_unanswered():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            stream_task = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "没人回答的提问"})
            )
            await wait_until(lambda: len(app.state.runtime.registry.streams) > 0, label="a live stream")
            ask = await client.post(
                "/internal/questions",
                json={"question": "有人吗？", "timeout_seconds": 0.1},
            )
            await stream_task
            return ask
        finally:
            await shutdown(app, client)

    ask = run(scenario())
    assert ask.status_code == 200
    body = ask.json()
    assert body["status"] == "timeout"
    assert body["answer"] is None
    assert body["question_id"].startswith("q-")


def test_question_broadcast_reaches_every_streaming_session():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "会话一", "session_id": "s-one"})
            )
            second = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "会话二", "session_id": "s-two"})
            )
            await wait_until(
                lambda: set(app.state.runtime.registry.streams.session_ids()) == {"s-one", "s-two"},
                label="two live streams",
            )
            ask = await client.post("/internal/questions", json={"question": "两边都看得到？", "timeout_seconds": 0.2})
            first_text = (await first).text
            second_text = (await second).text
            return ask.json()["question_id"], first_text, second_text
        finally:
            await shutdown(app, client)

    question_id, first_text, second_text = run(scenario())
    for raw in (first_text, second_text):
        questions = [event for event in parse_sse(raw) if event["event"] == "question"]
        assert [event["data"]["question_id"] for event in questions] == [question_id]

# -- wiring guards ---------------------------------------------------------


def test_project_mcp_example_registers_the_ask_server():
    """入库的是可读样例 `.mcp.json.example`：真正的 `.mcp.json` 是后端启动时生成的，
    `command` 写当前解释器的绝对路径（docs/sdk-notes §20）。这里钉住样例的形状与超时梯队。"""
    config = json.loads((ROOT_DIR / ".mcp.json.example").read_text(encoding="utf-8"))
    server = config["mcpServers"]["ask"]
    assert server["command"] == "python"  # 样例可读；生成的那份才是绝对路径
    assert server["args"] == ["backend/mcp/ask_server.py"]
    assert (ROOT_DIR / server["args"][0]).is_file()
    # Must outlive the backend TTL cap, or the MCP client would give up before the human answers.
    assert server["requestTimeoutMs"] >= MAX_QUESTION_TIMEOUT_MS


def test_env_tool_list_includes_mcp():
    env_text = (BACKEND_DIR / ".env").read_text(encoding="utf-8")
    tools_line = [line for line in env_text.splitlines() if line.startswith("AGENT_TOOLS=")]
    assert tools_line, "AGENT_TOOLS must stay explicit in .env"
    assert "mcp" in [item.strip() for item in tools_line[0].split("=", 1)[1].split(",")]


def test_backend_pins_the_working_directory_to_the_repo_root():
    """The SDK spawns MCP servers in the *process* cwd, so the repo-root-relative .mcp.json
    path only resolves if the backend pins its cwd (docs/sdk-notes §12)."""
    settings = make_settings()
    before = Path.cwd()

    async def scenario():
        app, _client = await open_app(settings)
        try:
            assert Path.cwd() == ROOT_DIR
            return Path.cwd()
        finally:
            await shutdown(app, _client)

    try:
        assert run(scenario()) == ROOT_DIR
    finally:
        os.chdir(before)


# -- ask guard: an ask tool call must never hang the turn silently -------


class AskStubSession:
    """First tool call is an mcp/ask_user; it either hangs forever or settles later."""

    def __init__(self, *, settle_after: float | None = None) -> None:
        self.settle_after = settle_after
        self.aborted = False

    async def events(self):
        yield FakeEvent(
            "tool_execution_start",
            toolCallId="call_ask",
            toolName="mcp",
            args={
                "action": "call",
                "server": "ask",
                "name": "ask_user",
                "arguments": {"question": "在吗？"},
            },
        )
        if self.settle_after is None:
            await asyncio.sleep(3600)  # the permanent hang the guard exists for
        await asyncio.sleep(self.settle_after)
        yield FakeEvent("agent_settled")

    async def prompt(self, text: str) -> None:
        return None

    async def abort(self) -> None:
        self.aborted = True

    def steer(self, text: str) -> None:
        return None


class LiveRequest:
    async def is_disconnected(self) -> bool:
        return False


async def collect_frames(runtime, entry):
    frames = []
    async for frame in runtime.event_stream(entry, "提问", True, LiveRequest()):
        frames.append({"event": frame["event"], "data": json.loads(frame["data"])})
    return frames


def test_ask_guard_turns_a_silent_hang_into_an_error():
    settings = make_settings(ask_guard=0.2, turn_timeout=5.0, heartbeat=5.0)

    async def scenario():
        runtime = Runtime(settings)
        session = AskStubSession()
        entry = SessionEntry(session_id="s-guard", session=session)
        await runtime.registry.begin_turn(entry)
        try:
            started = time.monotonic()
            frames = await collect_frames(runtime, entry)
            return frames, session, time.monotonic() - started
        finally:
            await runtime.aclose()

    frames, session, elapsed = run(scenario())
    terminals = [frame for frame in frames if frame["event"] in ("done", "error")]
    assert len(terminals) == 1, frames
    assert terminals[0]["event"] == "error"
    assert terminals[0]["data"]["code"] == "ask_unavailable"
    assert "ask_user" in terminals[0]["data"]["message"]
    assert frames[-1]["event"] == "error"
    assert session.aborted is True, "the guard must abort the parked turn"
    assert elapsed < 3.0, elapsed


def test_ask_guard_is_cleared_when_the_question_really_arrives():
    settings = make_settings(ask_guard=0.3, turn_timeout=10.0, heartbeat=5.0)

    async def scenario():
        runtime = Runtime(settings)
        session = AskStubSession(settle_after=0.8)
        entry = SessionEntry(session_id="s-guard-ok", session=session)
        await runtime.registry.begin_turn(entry)

        async def answer_soon() -> None:
            await asyncio.sleep(0.05)
            pending = runtime.questions.create(question="在吗？", options=[{"label": "在"}])
            await asyncio.sleep(0.05)
            runtime.questions.answer(pending.question_id, ["在"], None)

        task = asyncio.create_task(answer_soon())
        try:
            frames = await collect_frames(runtime, entry)
        finally:
            await task
            await runtime.aclose()
        return frames, session

    frames, session = run(scenario())
    names = [frame["event"] for frame in frames]
    assert "question" in names, names
    assert "error" not in names, names
    assert names[-1] == "done"
    assert session.aborted is False


def test_is_ask_call_detection():
    assert _is_ask_call({"name": "mcp", "args": {"action": "call", "name": "ask_user"}})
    assert _is_ask_call({"name": "mcp", "args": {"name": "ask_user"}})
    assert not _is_ask_call({"name": "mcp", "args": {"action": "status"}})
    assert not _is_ask_call({"name": "read", "args": {"path": "docs/x.md"}})
    assert not _is_ask_call({"name": "mcp", "args": "not-a-dict"})


