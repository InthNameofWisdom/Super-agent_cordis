from __future__ import annotations

import asyncio

import httpx

from app.config import Settings
from app.main import create_app

from .helpers import parse_sse, terminal_events


def run(coro):
    return asyncio.run(coro)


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


async def open_app(settings: Settings):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


def test_stream_first_event_session_last_done():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            # The fake only dials its scripted tool on a file-intent prompt (fake_session.py), so
            # this asks for one: the event *shape* below is what this test pins, not the intent.
            response = await client.post("/agent/stream", json={"prompt": "帮我读一下 docs"})
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            return response.text
        finally:
            await shutdown(app, client)

    raw = run(scenario())
    events = parse_sse(raw)
    assert events, raw
    assert events[0]["event"] == "session"
    assert events[0]["data"]["created"] is True
    assert isinstance(events[0]["data"]["session_id"], str)
    assert events[-1]["event"] == "done"
    assert len(terminal_events(events)) == 1
    names = [event["event"] for event in events]
    assert "delta" in names and "tool_start" in names and "tool_end" in names
    deltas = "".join(event["data"]["text"] for event in events if event["event"] == "delta")
    assert deltas.strip()


def test_stream_tool_pair_ids_match_and_preview_present():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi, read docs"})
            return response.text
        finally:
            await shutdown(app, client)

    events = parse_sse(run(scenario()))
    starts = [event["data"] for event in events if event["event"] == "tool_start"]
    ends = [event["data"] for event in events if event["event"] == "tool_end"]
    assert starts and ends
    assert [item["id"] for item in starts] == [item["id"] for item in ends]
    assert ends[0]["is_error"] is False
    assert ends[0]["preview"]


def test_second_post_while_streaming_returns_409():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        registry = app.state.runtime.registry
        try:
            entry, created = await registry.get_or_create("s-held")
            assert created is True
            await registry.begin_turn(entry)
            try:
                busy = await client.post("/agent/stream", json={"prompt": "again", "session_id": "s-held"})
            finally:
                registry.end_turn(entry)
            free = await client.post("/agent/stream", json={"prompt": "again", "session_id": "s-held"})
            return busy, free
        finally:
            await shutdown(app, client)

    busy, free = run(scenario())
    assert busy.status_code == 409
    assert busy.headers["content-type"].startswith("application/json")
    assert busy.json() == {"detail": "session busy"}
    assert free.status_code == 200
    assert parse_sse(free.text)[0]["data"] == {"session_id": "s-held", "created": False}


class _Request:
    async def is_disconnected(self) -> bool:
        return False


def test_client_disconnect_aborts_the_session():
    settings = make_settings(fake_step_delay=0.2)

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            entry, _ = await runtime.registry.get_or_create("s-drop")
            await runtime.registry.begin_turn(entry)
            stream = runtime.event_stream(entry, "hi", True, _Request())
            first = await anext(stream)
            assert first["event"] == "session"
            await stream.aclose()
            return entry
        finally:
            await shutdown(app, client)

    entry = run(scenario())
    assert entry.session._aborted is True
    assert entry.lock.locked() is False


def test_abort_ends_stream_with_aborted_stop_reason():
    settings = make_settings(fake_step_delay=0.03)

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            entry, _ = await runtime.registry.get_or_create("s-abort")
            await runtime.registry.begin_turn(entry)
            stream = runtime.event_stream(entry, "hi", True, _Request())
            chunks = [await anext(stream), await anext(stream)]
            abort = await client.post("/agent/s-abort/abort")
            assert abort.status_code == 200
            async for chunk in stream:
                chunks.append(chunk)
            return chunks, entry
        finally:
            await shutdown(app, client)

    chunks, entry = run(scenario())
    raw = "\n".join(f"event: {chunk['event']}\ndata: {chunk['data']}\n" for chunk in chunks)
    events = parse_sse(raw)
    assert events[0]["event"] == "session"
    assert events[-1]["event"] == "done"
    assert events[-1]["data"] == {"session_id": "s-abort", "stop_reason": "aborted"}
    assert len(terminal_events(events)) == 1
    assert entry.lock.locked() is False


def test_turn_timeout_ends_with_timeout_stop_reason():
    settings = make_settings(fake_step_delay=0.4, turn_timeout=0.3)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi"})
            return response.text
        finally:
            await shutdown(app, client)

    events = parse_sse(run(scenario()))
    assert events[0]["event"] == "session"
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["stop_reason"] == "timeout"
    assert len(terminal_events(events)) == 1


def test_state_delete_and_health():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            health = await client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["ok"] is True
            # Contract 3.6: /health also carries the Cordis bridge state (disabled by default).
            assert set(body) == {"ok", "sdk_version", "mode", "provider", "cordis", "search"}
            assert body["cordis"] == {"enabled": False, "backend": None}
            models = await client.get("/models")
            assert models.status_code == 200
            assert isinstance(models.json(), list)

            stream = await client.post("/agent/stream", json={"prompt": "hi"})
            session_id = parse_sse(stream.text)[0]["data"]["session_id"]

            state = await client.get(f"/agent/{session_id}/state")
            assert state.status_code == 200
            assert state.json()["session_id"] == session_id
            assert state.json()["busy"] is False

            deleted = await client.delete(f"/agent/{session_id}")
            assert deleted.status_code == 200
            assert deleted.json() == {"ok": True, "session_id": session_id}
            assert (await client.get(f"/agent/{session_id}/state")).status_code == 404
            assert (await client.delete(f"/agent/{session_id}")).status_code == 404
            assert (await client.post(f"/agent/{session_id}/abort")).status_code == 404
        finally:
            await shutdown(app, client)

    run(scenario())


def test_empty_prompt_is_rejected():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            return await client.post("/agent/stream", json={"prompt": ""})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 422


def test_session_reuse_with_explicit_id_reports_created_false():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = parse_sse((await client.post("/agent/stream", json={"prompt": "a"})).text)
            session_id = first[0]["data"]["session_id"]
            second = parse_sse((await client.post("/agent/stream", json={"prompt": "b", "session_id": session_id})).text)
            return first, second
        finally:
            await shutdown(app, client)

    first, second = run(scenario())
    assert first[0]["data"]["created"] is True
    assert second[0]["data"] == {"session_id": first[0]["data"]["session_id"], "created": False}
    assert second[-1]["event"] == "done"


def test_mock_mode_runs_the_real_sdk():
    settings = make_settings(mode="mock", provider="mock", model="mock-1", mock_chunk_delay=0.0)

    async def scenario():
        app, client = await open_app(settings)
        try:
            health = await client.get("/health")
            response = await client.post("/agent/stream", json={"prompt": "读取文件"})
            return health.json(), response.text
        finally:
            await shutdown(app, client)

    health, raw = run(scenario())
    assert health["provider"] == "mock"
    events = parse_sse(raw)
    names = [event["event"] for event in events]
    assert events[0]["event"] == "session"
    assert "delta" in names and "tool_start" in names and "tool_end" in names
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["stop_reason"] == "settled"
    assert len(terminal_events(events)) == 1
