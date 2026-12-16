"""Contract §3.8 (v1.7): session deletion and retention pruning.

Everything runs on the offline `fake` session and a private ledger inside the repo, so the
whole file is deterministic -- no sleeping on a timer, no real model. The live end-to-end proof
is scripts/verify_sessions.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest

from .test_history import make_settings, open_app, run, shutdown


SESSION_ROOT = Path(__file__).resolve().parents[1] / ".test-sessions"
DAY = 86400.0


@pytest.fixture()
def store_dir():
    root = SESSION_ROOT / ("p-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def write_index(directory: Path, rows: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "index.json").write_text(json.dumps({"version": 1, "sessions": rows}), encoding="utf-8")


def transcript(directory: Path, name: str, *, age_days: float = 0.0) -> Path:
    path = directory / name
    path.write_text("\n", encoding="utf-8")
    if age_days:
        stamp = time.time() - age_days * DAY
        os.utime(path, (stamp, stamp))
    return path


def row(session_id: str, path: Path | None, *, age_days: float, title: str = "会话") -> dict:
    stamp = int(time.time() - age_days * DAY)
    return {
        "session_id": session_id,
        "title": title,
        "created_at": stamp,
        "updated_at": stamp,
        "message_count": 2,
        "session_file": str(path) if path else None,
    }


async def open_streaming(app, session_id: str) -> asyncio.Queue:
    """Register a stream queue the way a running turn does: the session now looks busy."""
    queue: asyncio.Queue = asyncio.Queue()
    app.state.runtime.registry.streams.register(session_id, queue)
    return queue


# -- DELETE /sessions/{id} --------------------------------------------------
def test_delete_removes_the_row_and_the_transcript(store_dir):
    path = transcript(store_dir, "a.jsonl")
    write_index(store_dir, [row("s-1", path, age_days=0)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            response = await client.delete("/sessions/s-1")
            listing = (await client.get("/sessions")).json()
            return response, listing, path.exists()
        finally:
            await shutdown(app, client)

    response, listing, still_there = run(scenario())
    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == "s-1"
    assert body["deleted_files"] == [str(path)]
    assert body["active_closed"] is False
    assert "warnings" not in body
    assert still_there is False
    assert listing["sessions"] == []


def test_delete_closes_a_live_session_first(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            from .helpers import parse_sse

            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            live = app.state.runtime.registry.peek(sid) is not None
            response = await client.delete("/sessions/" + sid)
            return live, response, app.state.runtime.registry.peek(sid)
        finally:
            await shutdown(app, client)

    live, response, after = run(scenario())
    assert live is True
    assert response.status_code == 200
    assert response.json()["active_closed"] is True
    assert after is None


def test_delete_unknown_id_is_404(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return await client.delete("/sessions/s-nope")
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 404
    assert response.json() == {"detail": "session not found"}


def test_delete_while_streaming_is_409(store_dir):
    path = transcript(store_dir, "busy.jsonl")
    write_index(store_dir, [row("s-busy", path, age_days=0)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            queue = await open_streaming(app, "s-busy")
            try:
                response = await client.delete("/sessions/s-busy")
            finally:
                app.state.runtime.registry.streams.unregister("s-busy", queue)
            listing = (await client.get("/sessions")).json()
            return response, listing, path.exists()
        finally:
            await shutdown(app, client)

    response, listing, still_there = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "session busy"}
    assert [item["session_id"] for item in listing["sessions"]] == ["s-busy"]
    assert still_there is True


def test_delete_treats_a_held_turn_lock_as_busy(store_dir):
    """The turn lock covers the sliver before the stream queue registers itself."""

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            from .helpers import parse_sse

            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            entry = app.state.runtime.registry.peek(sid)
            await entry.lock.acquire()
            try:
                response = await client.delete("/sessions/" + sid)
            finally:
                entry.lock.release()
            after = (await client.get("/sessions")).json()
            return response, after
        finally:
            await shutdown(app, client)

    response, after = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "session busy"}
    assert len(after["sessions"]) == 1


def test_delete_degrades_to_a_warning_when_the_file_is_locked(store_dir, monkeypatch):
    """A transcript that will not come off the disk is a warning, never a 500."""
    path = transcript(store_dir, "locked.jsonl")
    write_index(store_dir, [row("s-locked", path, age_days=0)])
    original = Path.unlink

    def blocked(self, *args, **kwargs):
        if self.suffix == ".jsonl":
            raise PermissionError(13, "Access is denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", blocked)

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            response = await client.delete("/sessions/s-locked")
            listing = (await client.get("/sessions")).json()
            return response, listing
        finally:
            await shutdown(app, client)

    response, listing = run(scenario())
    assert response.status_code == 200
    body = response.json()
    assert body["deleted_files"] == []
    assert body["warnings"] and "Access is denied" in body["warnings"][0]
    assert listing["sessions"] == []  # the ledger row is gone even though the file stayed
    assert path.exists() is True


# -- POST /sessions/prune ---------------------------------------------------
def test_prune_defaults_to_the_configured_retention(store_dir):
    old = transcript(store_dir, "old.jsonl", age_days=40)
    fresh = transcript(store_dir, "fresh.jsonl")
    write_index(store_dir, [
        row("s-old", old, age_days=40, title="很旧"),
        row("s-fresh", fresh, age_days=1, title="很新"),
    ])

    async def scenario():
        app, client = await open_app(make_settings(store_dir, session_retention_days=30.0))
        try:
            response = await client.post("/sessions/prune", json={})
            listing = (await client.get("/sessions")).json()
            return response, listing
        finally:
            await shutdown(app, client)

    response, listing = run(scenario())
    assert response.status_code == 200
    body = response.json()
    assert body["retention_days"] == 30.0
    assert [item["session_id"] for item in body["removed"]] == ["s-old"]
    assert body["removed"][0]["title"] == "很旧"
    assert body["removed_files"] == 1
    assert body["skipped_active"] == []
    assert abs(body["cutoff"] - (time.time() - 30 * DAY)) <= 5
    assert [item["session_id"] for item in listing["sessions"]] == ["s-fresh"]
    assert old.exists() is False
    assert fresh.exists() is True


def test_prune_honours_an_explicit_older_than_days(store_dir):
    week = transcript(store_dir, "week.jsonl", age_days=7)
    write_index(store_dir, [row("s-week", week, age_days=7)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir, session_retention_days=30.0))
        try:
            keep = await client.post("/sessions/prune", json={"older_than_days": 30})
            prune = await client.post("/sessions/prune", json={"older_than_days": 3})
            return keep, prune, week.exists()
        finally:
            await shutdown(app, client)

    keep, prune, gone = run(scenario())
    assert keep.status_code == 200 and keep.json()["removed"] == []
    assert prune.status_code == 200
    assert [item["session_id"] for item in prune.json()["removed"]] == ["s-week"]
    assert prune.json()["retention_days"] == 3.0
    assert gone is False


def test_prune_rejects_zero_and_negative_days(store_dir):
    keep = transcript(store_dir, "keep.jsonl", age_days=90)
    write_index(store_dir, [row("s-keep", keep, age_days=90)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            zero = await client.post("/sessions/prune", json={"older_than_days": 0})
            negative = await client.post("/sessions/prune", json={"older_than_days": -1})
            return zero, negative
        finally:
            await shutdown(app, client)

    zero, negative = run(scenario())
    assert zero.status_code == 422
    assert negative.status_code == 422
    assert "greater than 0" in zero.json()["detail"]
    assert keep.exists() is True  # nothing was touched


def test_prune_skips_the_streaming_session_and_lists_it(store_dir):
    busy = transcript(store_dir, "busy.jsonl", age_days=90)
    idle = transcript(store_dir, "idle.jsonl", age_days=90)
    write_index(store_dir, [
        row("s-busy", busy, age_days=90),
        row("s-idle", idle, age_days=90),
    ])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            queue = await open_streaming(app, "s-busy")
            try:
                response = await client.post("/sessions/prune", json={})
            finally:
                app.state.runtime.registry.streams.unregister("s-busy", queue)
            listing = (await client.get("/sessions")).json()
            return response, listing
        finally:
            await shutdown(app, client)

    response, listing = run(scenario())
    body = response.json()
    assert body["skipped_active"] == ["s-busy"]
    assert [item["session_id"] for item in body["removed"]] == ["s-idle"]
    assert busy.exists() is True and idle.exists() is False
    assert [item["session_id"] for item in listing["sessions"]] == ["s-busy"]


def test_prune_sweeps_old_orphan_transcripts_only(store_dir):
    referenced = transcript(store_dir, "referenced.jsonl", age_days=0)
    orphan_old = transcript(store_dir, "orphan-old.jsonl", age_days=60)
    orphan_new = transcript(store_dir, "orphan-new.jsonl", age_days=0)
    write_index(store_dir, [row("s-1", referenced, age_days=0)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return await client.post("/sessions/prune", json={})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    body = response.json()
    assert response.status_code == 200
    assert body["removed"] == []  # the only ledger row is fresh
    assert body["removed_files"] == 1
    assert orphan_old.exists() is False
    assert orphan_new.exists() is True
    assert referenced.exists() is True


# -- the automatic sweep (contract §3.8 "自动清理策略") ----------------------
def test_automatic_sweep_prunes_and_logs_one_line_per_session(store_dir, caplog):
    """Drive the registry sweep directly: no sleeping on SESSION_SWEEP_SECONDS."""
    caplog.set_level(logging.INFO, logger="app.session_store")
    old = transcript(store_dir, "old.jsonl", age_days=1)
    write_index(store_dir, [row("s-old", old, age_days=1)])

    async def scenario():
        app, client = await open_app(
            make_settings(store_dir, session_retention_days=0.001, sweep_interval=3600.0)
        )
        try:
            await app.state.runtime.registry.sweep_once()
            return (await client.get("/sessions")).json(), old.exists()
        finally:
            await shutdown(app, client)

    listing, still_there = run(scenario())
    assert listing["sessions"] == []
    assert still_there is False
    pruned = [record.getMessage() for record in caplog.records if "session pruned" in record.getMessage()]
    assert pruned == ["session pruned id=s-old age_days=1.0"]


def test_retention_zero_switches_the_sweep_off(store_dir, caplog):
    caplog.set_level(logging.INFO, logger="app.session_store")
    old = transcript(store_dir, "old.jsonl", age_days=400)
    write_index(store_dir, [row("s-old", old, age_days=400)])

    async def scenario():
        app, client = await open_app(make_settings(store_dir, session_retention_days=0.0))
        try:
            await app.state.runtime.registry.sweep_once()
            manual = await client.post("/sessions/prune", json={})
            return (await client.get("/sessions")).json(), manual
        finally:
            await shutdown(app, client)

    listing, manual = run(scenario())
    assert [item["session_id"] for item in listing["sessions"]] == ["s-old"]
    assert not [record for record in caplog.records if "session pruned" in record.getMessage()]
    # A manual prune that names no window has nothing to fall back on -> refuse instead of guessing.
    assert manual.status_code == 422
    assert old.exists() is True


# -- GET /sessions gains two fields ----------------------------------------
def test_sessions_reports_retention_days_and_total_bytes(store_dir):
    first = transcript(store_dir, "one.jsonl", age_days=0)
    second = transcript(store_dir, "two.jsonl", age_days=0)
    expected = first.stat().st_size + second.stat().st_size
    write_index(store_dir, [
        row("s-1", first, age_days=0),
        row("s-2", second, age_days=0),
    ])

    async def scenario():
        app, client = await open_app(make_settings(store_dir, session_retention_days=7.0))
        try:
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    assert body["retention_days"] == 7.0
    assert body["total_bytes"] == expected
    assert body["total_bytes"] > 0