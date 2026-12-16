from __future__ import annotations

import asyncio

import httpx

from app.config import Settings
from app.main import create_app

from .helpers import parse_sse

# "subagents" is the contract 3.5 addition: child usage is ours and is aggregated.
STATS_KEYS = {
    "session_id",
    "tokens",
    "context",
    "messages",
    "tools",
    "cost",
    "auto_compaction",
    "subagents",
}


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


async def new_session(client) -> str:
    response = await client.post("/agent/stream", json={"prompt": "读一下契约"})
    return parse_sse(response.text)[0]["data"]["session_id"]


def test_stats_shape_matches_contract():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            session_id = await new_session(client)
            response = await client.get(f"/agent/{session_id}/stats")
            return response
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == STATS_KEYS
    assert body["session_id"] != ""
    assert set(body["tokens"]) == {"input", "output", "cache_read", "cache_write", "total"}
    assert set(body["context"]) == {"used", "window", "percent"}
    assert set(body["messages"]) == {"user", "assistant", "total"}
    assert set(body["tools"]) == {"calls", "results"}
    assert body["subagents"]["tokens_included"] is True
    assert body["subagents"]["count"] == 0
    assert body["subagents"]["limit"] == 8
    assert body["context"]["used"] > 0
    assert body["context"]["window"] > 0
    assert isinstance(body["context"]["percent"], float)
    assert body["messages"]["user"] == 1
    assert body["tools"]["calls"] == 1
    assert isinstance(body["cost"], float)
    assert body["auto_compaction"] is True


def test_stats_unknown_session_is_404():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            return await client.get("/agent/s-missing/stats")
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 404


def test_compact_reduces_context_and_reports_before_after():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            session_id = await new_session(client)
            before = (await client.get(f"/agent/{session_id}/stats")).json()["context"]
            compact = await client.post(
                f"/agent/{session_id}/compact", json={"instructions": "保留关键结论"}
            )
            after = (await client.get(f"/agent/{session_id}/stats")).json()["context"]
            return before, compact, after
        finally:
            await shutdown(app, client)

    before, compact, after = run(scenario())
    assert compact.status_code == 200
    body = compact.json()
    assert set(body) == {"session_id", "before", "after", "compacted", "reason"}
    assert body["compacted"] is True
    assert body["reason"] is None
    assert body["after"]["used"] < body["before"]["used"]
    assert body["before"] == before
    assert body["after"] == after


def test_compact_without_body_and_second_run_is_not_compacted():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            session_id = await new_session(client)
            first = await client.post(f"/agent/{session_id}/compact")
            second = await client.post(f"/agent/{session_id}/compact", json={"instructions": None})
            return first, second
        finally:
            await shutdown(app, client)

    first, second = run(scenario())
    assert first.status_code == 200 and first.json()["compacted"] is True
    assert first.json()["reason"] is None
    assert second.status_code == 200
    assert second.json()["compacted"] is False
    assert second.json()["after"] == second.json()["before"]
    assert second.json()["reason"] == "Nothing to compact"


def test_compact_and_auto_compaction_unknown_session_is_404():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            return (
                await client.post("/agent/s-missing/compact", json={}),
                await client.post("/agent/s-missing/auto-compaction", json={"enabled": False}),
            )
        finally:
            await shutdown(app, client)

    compact, auto = run(scenario())
    assert compact.status_code == 404
    assert auto.status_code == 404


def test_compact_and_auto_compaction_are_409_while_streaming():
    async def scenario():
        app, client = await open_app(make_settings())
        registry = app.state.runtime.registry
        try:
            session_id = await new_session(client)
            entry = registry.peek(session_id)
            await registry.begin_turn(entry)
            try:
                compact = await client.post(f"/agent/{session_id}/compact", json={"instructions": None})
                auto = await client.post(
                    f"/agent/{session_id}/auto-compaction", json={"enabled": False}
                )
            finally:
                registry.end_turn(entry)
            idle = await client.post(
                f"/agent/{session_id}/auto-compaction", json={"enabled": False}
            )
            return compact, auto, idle
        finally:
            await shutdown(app, client)

    compact, auto, idle = run(scenario())
    assert compact.status_code == 409
    assert compact.json() == {"detail": "session busy"}
    assert auto.status_code == 409
    assert auto.json() == {"detail": "session busy"}
    assert idle.status_code == 200


def test_models_keeps_real_params_with_an_active_session():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            await new_session(client)
            models = await client.get("/models")
            return models
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200
    entries = response.json()
    assert set(entries[0]) == {"id", "name", "provider", "baseUrl", "contextWindow", "maxTokens"}
    assert entries[0]["id"] == "fake-1"
    assert entries[0]["contextWindow"] == 262144
    assert {entry["provider"] for entry in entries} == {"fake"}


def test_auto_compaction_toggles_and_stats_follow():
    async def scenario():
        app, client = await open_app(make_settings())
        try:
            session_id = await new_session(client)
            off = await client.post(
                f"/agent/{session_id}/auto-compaction", json={"enabled": False}
            )
            stats_off = (await client.get(f"/agent/{session_id}/stats")).json()
            on = await client.post(f"/agent/{session_id}/auto-compaction", json={"enabled": True})
            stats_on = (await client.get(f"/agent/{session_id}/stats")).json()
            return off, stats_off, on, stats_on, session_id
        finally:
            await shutdown(app, client)

    off, stats_off, on, stats_on, session_id = run(scenario())
    assert off.status_code == 200
    assert off.json() == {"session_id": session_id, "auto_compaction": False}
    assert stats_off["auto_compaction"] is False
    assert on.json() == {"session_id": session_id, "auto_compaction": True}
    assert stats_on["auto_compaction"] is True
