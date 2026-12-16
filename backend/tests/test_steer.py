from __future__ import annotations

import asyncio

import httpx

from app.config import Settings
from app.main import create_app

from .helpers import parse_sse


def run(coro):
    return asyncio.run(coro)


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.05,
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


def test_steer_unknown_session_returns_404():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            return await client.post("/agent/s-missing/steer", json={"message": "嗨"})
        finally:
            await client.aclose()
            await app.state.runtime.aclose()

    response = run(scenario())
    assert response.status_code == 404


def test_steer_idle_session_returns_409():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            streamed = await client.post("/agent/stream", json={"prompt": "你好"})
            session_id = parse_sse(streamed.text)[0]["data"]["session_id"]
            return await client.post(f"/agent/{session_id}/steer", json={"message": "嗨"})
        finally:
            await client.aclose()
            await app.state.runtime.aclose()

    response = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "session idle"}


def test_steer_during_stream_returns_200_and_emits_queue_event():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            first = await client.post("/agent/stream", json={"prompt": "预热"})
            session_id = parse_sse(first.text)[0]["data"]["session_id"]
            turn = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "长任务", "session_id": session_id})
            )
            for _ in range(300):
                state = await client.get(f"/agent/{session_id}/state")
                if state.json().get("busy"):
                    break
                await asyncio.sleep(0.01)
            steer = await client.post(f"/agent/{session_id}/steer", json={"message": "补一句"})
            body = (await turn).text
            return steer, body
        finally:
            await client.aclose()
            await app.state.runtime.aclose()

    steer, body = run(scenario())
    assert steer.status_code == 200, steer.text
    assert steer.json()["message"] == "补一句"
    events = parse_sse(body)
    queue_events = [event for event in events if event["event"] == "queue"]
    assert queue_events, [event["event"] for event in events]
    assert any("补一句" in event["data"]["steering"] for event in queue_events)
