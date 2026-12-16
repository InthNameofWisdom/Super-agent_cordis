"""Contract §3.7: the session ledger, the resume path and the read-only endpoints.

Everything here runs on the offline "fake" session, which writes the same kind of jsonl the
real SDK writes, so "memory lost -> reopen the file -> history is back" is exercised for real
without a model (the live-model proof lives in scripts/verify_sessions.py).
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.session_store import FALLBACK_TITLE, SessionStore, make_title

from .helpers import parse_sse

LONG_PROMPT = "请把 docs 目录里所有文件的二级标题逐个列出来，并在最后给出一个汇总表，谢谢配合"


# A private SESSION_DIR inside the repo: the OS temp directory this project runs under is not
# listable from the sandboxed test process, and pytest's own tmp_path base hits the same wall.
SESSION_ROOT = Path(__file__).resolve().parents[1] / ".test-sessions"


@pytest.fixture()
def store_dir():
    """A private SESSION_DIR inside the repo (the OS temp dir is not listable in this sandbox)."""
    root = SESSION_ROOT / ("s-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(coro):
    return asyncio.run(coro)


def make_settings(store_dir: Path, **overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read",),
        fake_step_delay=0.0,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
        session_persist=True,
        session_dir=store_dir,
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


# -- title rules ------------------------------------------------------------
def test_title_collapses_newlines_trims_and_truncates():
    assert make_title("  你好\n\n世界  ") == "你好 世界"
    assert make_title("a" * 39, 40) == "a" * 39
    assert make_title("a" * 40, 40) == "a" * 40
    assert make_title("a" * 41, 40) == "a" * 40 + "…"
    assert make_title("\n \t ") == FALLBACK_TITLE
    assert make_title(LONG_PROMPT, 40) == LONG_PROMPT[:40] + "…"


# -- ledger: atomic writes + corruption self-heal ---------------------------
def test_index_write_is_atomic_and_leaves_no_temp_file(store_dir):
    store = SessionStore(store_dir, enabled=True)
    store.record("s-1", title="第一个", session_file="/tmp/a.jsonl", message_count=2)
    store.record("s-2", title="第二个", session_file="/tmp/b.jsonl")

    raw = (store_dir / "index.json").read_text(encoding="utf-8")
    payload = json.loads(raw)  # a complete, parseable document (never a half-written one)
    assert [item["session_id"] for item in payload["sessions"]] == ["s-1", "s-2"]
    assert [item.name for item in store_dir.iterdir()] == ["index.json"]

    # A leftover temp file from a killed process must not disturb a later read/write.
    (store_dir / ".index-dead.tmp").write_text("{ broken", encoding="utf-8")
    store.record("s-1", message_count=4)
    assert SessionStore(store_dir).get("s-1")["message_count"] == 4


def test_corrupt_index_is_backed_up_and_rebuilt(store_dir):
    index = store_dir / "index.json"
    index.write_text("{ this is not json", encoding="utf-8")
    store = SessionStore(store_dir, enabled=True)

    assert store.all() == []
    assert (store_dir / "index.json.bak").read_text(encoding="utf-8") == "{ this is not json"
    assert not index.exists()

    store.record("s-new", title="重建", session_file="/tmp/c.jsonl")
    assert [item["session_id"] for item in SessionStore(store_dir).all()] == ["s-new"]


def test_index_keeps_a_user_title_and_updates_timestamps(store_dir):
    store = SessionStore(store_dir, enabled=True)
    first = store.record("s-1", title="首条消息", session_file="/tmp/a.jsonl", message_count=2)
    assert first["title"] == "首条消息"

    # A later turn must not overwrite the title, but must move message_count.
    second = store.record("s-1", title="另一条消息", message_count=6)
    assert second["title"] == "首条消息"
    assert second["message_count"] == 6
    assert second["created_at"] == first["created_at"]

    renamed = store.set_title("s-1", "我起的名字")
    assert renamed["title"] == "我起的名字"
    assert store.record("s-1", title="又来一条")["title"] == "我起的名字"
    assert store.set_title("nope", "x") is None


# -- GET /sessions ----------------------------------------------------------
def test_sessions_are_sorted_newest_first_and_dead_rows_are_flagged(store_dir):
    keep_a = store_dir / "a.jsonl"
    keep_b = store_dir / "b.jsonl"
    for path in (keep_a, keep_b):
        path.write_text("\n", encoding="utf-8")
    payload = {
        "version": 1,
        "sessions": [
            {"session_id": "s-old", "title": "旧", "created_at": 100, "updated_at": 100,
             "message_count": 1, "session_file": str(keep_a)},
            {"session_id": "s-new", "title": "新", "created_at": 100, "updated_at": 300,
             "message_count": 8, "session_file": str(keep_b)},
            {"session_id": "s-gone", "title": "丢了", "created_at": 100, "updated_at": 400,
             "message_count": 3, "session_file": str(store_dir / "vanished.jsonl")},
        ],
    }
    (store_dir / "index.json").write_text(json.dumps(payload), encoding="utf-8")

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    # A row whose jsonl is gone is still listed (the user remembers it) but flagged, so the UI can
    # say "记录已被清理" instead of offering a conversation that cannot be opened.
    assert [item["session_id"] for item in body["sessions"]] == ["s-gone", "s-new", "s-old"]
    assert [item["transcript"] for item in body["sessions"]] == [False, True, True]
    assert body["sessions"][0]["updated_at"] == 400
    assert body["sessions"][1]["updated_at"] == 300
    assert body["dir_exists"] is True
    assert Path(body["session_dir"]).name == store_dir.name


def test_sessions_before_anything_is_empty_and_dir_may_not_exist(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir / "not-yet"))
        try:
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    assert body["sessions"] == []
    assert body["dir_exists"] is False


# -- mode on the ledger (contract §3.7 v1.8.2) -------------------------------
def test_sessions_report_the_mode_they_were_created_with(store_dir):
    """The ledger row remembers the mode, so the list can show/filter by it."""

    async def scenario():
        app, client = await open_app(
            make_settings(store_dir, mcp_config_path=store_dir / "mcp.json")
        )
        try:
            chat_raw = await client.post("/agent/stream", json={"prompt": "你好", "mode": "chat"})
            chat_sid = parse_sse(chat_raw.text)[0]["data"]["session_id"]
            work_raw = await client.post("/agent/stream", json={"prompt": "你好", "mode": "work"})
            work_sid = parse_sse(work_raw.text)[0]["data"]["session_id"]
            listed = (await client.get("/sessions")).json()
            on_disk = json.loads((store_dir / "index.json").read_text(encoding="utf-8"))
            return chat_sid, work_sid, listed, on_disk
        finally:
            await shutdown(app, client)

    chat_sid, work_sid, listed, on_disk = run(scenario())
    by_id = {item["session_id"]: item["mode"] for item in listed["sessions"]}
    assert by_id[chat_sid] == "chat"
    assert by_id[work_sid] == "work"
    stored = {row["session_id"]: row["mode"] for row in on_disk["sessions"]}
    assert stored == {chat_sid: "chat", work_sid: "work"}, "the mode is on the row itself"


def test_a_legacy_row_without_mode_is_reported_as_work(store_dir):
    """A row written before the field existed must not be guessed into "chat"."""
    transcript = store_dir / "legacy.jsonl"
    transcript.write_text("\n", encoding="utf-8")
    payload = {
        "version": 1,
        "sessions": [
            {"session_id": "s-legacy", "title": "旧会话", "created_at": 100, "updated_at": 200,
             "message_count": 2, "session_file": str(transcript)},
        ],
    }
    (store_dir / "index.json").write_text(json.dumps(payload), encoding="utf-8")

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    assert [item["session_id"] for item in body["sessions"]] == ["s-legacy"]
    assert body["sessions"][0]["mode"] == "work", "historical default, never a guess at chat"


def test_rename_never_changes_the_mode(store_dir):
    async def scenario():
        app, client = await open_app(
            make_settings(store_dir, mcp_config_path=store_dir / "mcp.json")
        )
        try:
            raw = await client.post("/agent/stream", json={"prompt": "你好", "mode": "chat"})
            sid = parse_sse(raw.text)[0]["data"]["session_id"]
            before = (await client.get("/sessions")).json()["sessions"][0]["mode"]
            # A stray "mode" in the PATCH body is not a way to switch: the field is immutable.
            renamed = await client.patch(
                "/sessions/" + sid, json={"title": "改个名字", "mode": "work"}
            )
            after = (await client.get("/sessions")).json()["sessions"][0]["mode"]
            row = json.loads((store_dir / "index.json").read_text(encoding="utf-8"))["sessions"][0]
            return before, renamed, after, row
        finally:
            await shutdown(app, client)

    before, renamed, after, row = run(scenario())
    assert before == "chat"
    assert renamed.status_code == 200 and renamed.json()["title"] == "改个名字"
    assert after == "chat", "renaming must not move the session to another mode"
    assert row["title"] == "改个名字" and row["mode"] == "chat"


def test_persist_off_lists_live_sessions_with_their_mode(store_dir):
    """SESSION_PERSIST=0 has no ledger, so /sessions reads the registry (mode included)."""

    async def scenario():
        app, client = await open_app(
            make_settings(
                store_dir, session_persist=False, mcp_config_path=store_dir / "mcp.json"
            )
        )
        try:
            raw = await client.post("/agent/stream", json={"prompt": "你好", "mode": "chat"})
            sid = parse_sse(raw.text)[0]["data"]["session_id"]
            return sid, (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    sid, body = run(scenario())
    assert [item["session_id"] for item in body["sessions"]] == [sid]
    row = body["sessions"][0]
    assert row["mode"] == "chat"
    assert row["active"] is True and row["session_file"] is None
    assert row["created_at"] is None and row["updated_at"] is None, "nothing was persisted"
    assert not (store_dir / "index.json").exists(), "no ledger row may be invented"


# -- PATCH /sessions/{id} ---------------------------------------------------
def test_patch_renames_200_unknown_404_and_empty_title_422(store_dir):
    keep = store_dir / "a.jsonl"
    keep.write_text("", encoding="utf-8")
    (store_dir / "index.json").write_text(
        json.dumps({"sessions": [{"session_id": "s-1", "title": "旧名字", "created_at": 1,
                                  "updated_at": 1, "message_count": 2,
                                  "session_file": str(keep)}]}),
        encoding="utf-8",
    )

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            ok = await client.patch("/sessions/s-1", json={"title": "  我的会话  "})
            empty = await client.patch("/sessions/s-1", json={"title": "   "})
            unknown = await client.patch("/sessions/s-nope", json={"title": "x"})
            listing = await client.get("/sessions")
            return ok, empty, unknown, listing.json()
        finally:
            await shutdown(app, client)

    ok, empty, unknown, listing = run(scenario())
    assert ok.status_code == 200
    assert ok.json() == {"session_id": "s-1", "title": "我的会话"}
    assert empty.status_code == 422
    assert unknown.status_code == 404
    assert listing["sessions"][0]["title"] == "我的会话"


# -- GET /agent/{id}/messages ----------------------------------------------
def test_messages_from_memory_after_a_turn(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            response = await client.get("/agent/" + sid + "/messages")
            return sid, response
        finally:
            await shutdown(app, client)

    sid, response = run(scenario())
    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == sid
    assert [item["role"] for item in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["text"] == "你好"


def test_messages_restore_from_index_without_touching_the_registry(store_dir):
    transcript = store_dir / "old.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "上一轮的问题"}, ensure_ascii=False),
                json.dumps({"role": "assistant", "content": "上一轮的回答"}, ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (store_dir / "index.json").write_text(
        json.dumps({"sessions": [{"session_id": "s-old", "title": "旧", "created_at": 1,
                                  "updated_at": 2, "message_count": 2,
                                  "session_file": str(transcript)}]}),
        encoding="utf-8",
    )

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            response = await client.get("/agent/s-old/messages")
            return response, app.state.runtime.registry.peek("s-old")
        finally:
            await shutdown(app, client)

    response, entry = run(scenario())
    assert response.status_code == 200
    assert response.json() == {
        "session_id": "s-old",
        "messages": [
            {"role": "user", "text": "上一轮的问题"},
            {"role": "assistant", "text": "上一轮的回答"},
        ],
    }
    assert entry is None  # read-only: a temporary open must not land in the registry


def test_messages_unknown_404_and_missing_file_409(store_dir):
    (store_dir / "index.json").write_text(
        json.dumps({"sessions": [{"session_id": "s-lost", "title": "丢了", "created_at": 1,
                                  "updated_at": 2, "message_count": 2,
                                  "session_file": str(store_dir / "gone.jsonl")}]}),
        encoding="utf-8",
    )

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            missing = await client.get("/agent/s-lost/messages")
            unknown = await client.get("/agent/s-nope/messages")
            return missing, unknown
        finally:
            await shutdown(app, client)

    missing, unknown = run(scenario())
    assert missing.status_code == 409
    assert missing.json() == {"detail": "session file missing"}
    assert unknown.status_code == 404


# -- switching back to an old session --------------------------------------
def test_switch_back_resumes_the_transcript_instead_of_starting_empty(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            first = parse_sse((await client.post("/agent/stream", json={"prompt": LONG_PROMPT})).text)
            sid = first[0]["data"]["session_id"]
            listed = (await client.get("/sessions")).json()
            # "Memory lost": the entry is gone (TTL reap / process restart), the file is not.
            await app.state.runtime.registry.close(sid)
            assert app.state.runtime.registry.peek(sid) is None

            second_raw = (await client.post("/agent/stream", json={
                "prompt": "刚才那件事，我让你做什么？", "session_id": sid})).text
            second = parse_sse(second_raw)
            state = (await client.get("/agent/" + sid + "/state")).json()
            messages = (await client.get("/agent/" + sid + "/messages")).json()
            return sid, listed, second, state, messages
        finally:
            await shutdown(app, client)

    sid, listed, second, state, messages = run(scenario())

    assert listed["sessions"][0]["session_id"] == sid
    assert listed["sessions"][0]["title"] == make_title(LONG_PROMPT, 40)
    assert listed["sessions"][0]["active"] is True
    assert listed["sessions"][0]["session_file"].endswith(".jsonl")

    assert second[0]["event"] == "session"
    assert second[0]["data"]["session_id"] == sid
    assert second[0]["data"]["created"] is False  # shape unchanged, value says "not new"
    assert state["resumed_from_file"] is True
    assert state["message_count"] == 4  # two turns: restored conversation + this one

    texts = [item["text"] for item in messages["messages"]]
    assert len(texts) == 4
    assert texts[0] == LONG_PROMPT  # the first turn really came back from the file
    assert [item["role"] for item in messages["messages"]] == [
        "user", "assistant", "user", "assistant"
    ]


def test_persist_off_keeps_pure_memory_behaviour(store_dir):
    async def scenario():
        app, client = await open_app(make_settings(store_dir, session_persist=False))
        try:
            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            state = (await client.get("/agent/" + sid + "/state")).json()
            listed = (await client.get("/sessions")).json()
            # No ledger row, but the live session can still be renamed (nothing to persist).
            renamed = await client.patch("/sessions/" + sid, json={"title": "临时名字"})
            return state, listed, renamed
        finally:
            await shutdown(app, client)

    state, listed, renamed = run(scenario())
    assert state["session_file"] is None
    assert state["resumed_from_file"] is False
    # No ledger row was ever written, but /sessions still reports the live session (mode included).
    assert len(listed["sessions"]) == 1
    live = listed["sessions"][0]
    assert live["session_file"] is None and live["active"] is True
    assert live["mode"] == "work", "an unrecorded mode falls back to work"
    assert not (store_dir / "index.json").exists()
    assert renamed.status_code == 200 and renamed.json()["title"] == "临时名字"

def test_child_sessions_are_never_written_to_disk(store_dir):
    """A sub-agent is a throwaway worker: it must not create a transcript or a ledger row."""

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            parent = await client.post("/agent/stream", json={"prompt": "你好"})
            parent_sid = parse_sse(parent.text)[0]["data"]["session_id"]
            child = await app.state.runtime._create_child_session()
            child_state = await child.state()
            files = sorted(path.name for path in store_dir.rglob("*.jsonl"))
            ledger = (await client.get("/sessions")).json()
            return parent_sid, child_state, files, ledger
        finally:
            await shutdown(app, client)

    parent_sid, child_state, files, ledger = run(scenario())
    assert child_state["session_file"] is None
    assert len(files) == 1  # exactly the parent's transcript, nothing from the child
    assert [item["session_id"] for item in ledger["sessions"]] == [parent_sid]
