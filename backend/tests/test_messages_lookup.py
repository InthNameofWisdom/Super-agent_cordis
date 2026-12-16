"""Contract §3.7: `/messages` must find a transcript even when the ledger forgot the row.

The user-visible bug this pins down: `.sessions/index.json` is rewritten/lost (or a whole
`index.json` is dropped by hand) while `.sessions/<mode>/<stamp>_<id>.jsonl` is still on disk.
The old handler answered `404 session not found` -- indistinguishable from a typo'd id -- and the
conversation looked deleted. A row that outlives its file must equally stay visible in
`GET /sessions` with `transcript: false`.

Also pinned here: the offline fake must not pretend to call a tool on every turn (see
`app.fake_session.TOOL_INTENT_WORDS`).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.fake_session import FakeSession, fake_reply

from .test_history import make_settings, open_app, run, shutdown, store_dir  # noqa: F401

SID = "s-1a2b3c4d"
LOST = {"detail": "transcript missing", "reason": "session_row_and_file_missing"}


def write_lines(path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8"
    )


def write_index(directory, rows) -> None:
    (directory / "index.json").write_text(
        json.dumps({"sessions": rows}, ensure_ascii=False), encoding="utf-8"
    )


def row(session_id: str, session_file: str | None, *, updated_at: int = 100) -> dict:
    return {
        "session_id": session_id,
        "title": "会话 " + session_id,
        "created_at": 90,
        "updated_at": updated_at,
        "message_count": 2,
        "session_file": session_file,
    }


# -- ① the live path stays exactly as it was --------------------------------
def test_messages_served_from_the_live_registry(store_dir):
    from .helpers import parse_sse

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            live = app.state.runtime.registry.peek(sid) is not None
            return sid, live, await client.get(f"/agent/{sid}/messages")
        finally:
            await shutdown(app, client)

    sid, live, response = run(scenario())
    assert live is True
    assert response.status_code == 200
    body = response.json()
    assert body["session_id"] == sid
    assert [item["role"] for item in body["messages"]] == ["user", "assistant"]


# -- ② the ledger row still knows where the transcript is -------------------
def test_messages_read_from_the_ledger_row(store_dir):
    transcript = store_dir / "work" / f"2026-12-02-23-21-46_{SID}.jsonl"
    write_lines(
        transcript,
        [{"role": "user", "content": "上一轮的问题"}, {"role": "assistant", "content": "上一轮的回答"}],
    )
    write_index(store_dir, [row(SID, str(transcript))])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            response = await client.get(f"/agent/{SID}/messages")
            return response, app.state.runtime.registry.peek(SID)
        finally:
            await shutdown(app, client)

    response, entry = run(scenario())
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SID,
        "messages": [
            {"role": "user", "text": "上一轮的问题"},
            {"role": "assistant", "text": "上一轮的回答"},
        ],
    }
    assert entry is None, "reading history must not materialize the session in the registry"


# -- ③ the row is gone but the jsonl is still there (the reported bug) -------
def test_messages_fall_back_to_the_transcript_on_disk(store_dir):
    transcript = store_dir / "fake" / f"2026-12-02-23-21-46_{SID}.jsonl"
    write_lines(
        transcript,
        [{"role": "user", "content": "记录还在吗"}, {"role": "assistant", "content": "还在"}],
    )
    write_index(store_dir, [])  # the row was dropped, the file was not
    assert (store_dir / "index.json").is_file()

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            response = await client.get(f"/agent/{SID}/messages")
            listed = (await client.get("/sessions")).json()
            return response, listed, app.state.runtime.registry.peek(SID)
        finally:
            await shutdown(app, client)

    response, listed, entry = run(scenario())
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SID,
        "messages": [
            {"role": "user", "text": "记录还在吗"},
            {"role": "assistant", "text": "还在"},
        ],
    }
    assert entry is None
    assert listed["sessions"] == [], "no ledger row exists, so nothing is listed"


def test_messages_fallback_also_finds_a_transcript_in_the_session_dir_root(store_dir):
    transcript = store_dir / f"2026-12-02-23-21-46_{SID}.jsonl"
    write_lines(transcript, [{"role": "user", "content": "顶层"}])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return await client.get(f"/agent/{SID}/messages")
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200
    assert response.json()["messages"] == [{"role": "user", "text": "顶层"}]


def test_messages_fallback_does_not_match_a_foreign_session_id(store_dir):
    """`_s-1a2b.jsonl` is not `_s-1a2b3c4d.jsonl`: the suffix match must not be fuzzy."""
    write_lines(store_dir / "fake" / "2026-12-02-23-21-46_s-1a2b.jsonl", [{"role": "user", "content": "别人的"}])
    write_index(store_dir, [])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return await client.get(f"/agent/{SID}/messages")
        finally:
            await shutdown(app, client)

    assert run(scenario()).status_code == 404


# -- ④ nothing anywhere: a distinguishable 404 -----------------------------
def test_messages_404_says_the_record_is_gone_not_the_id_wrong(store_dir):
    write_index(store_dir, [row("s-keep", str(store_dir / "keep.jsonl"))])
    write_lines(store_dir / "keep.jsonl", [{"role": "user", "content": "在"}])

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return await client.get(f"/agent/{SID}/messages")
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 404
    assert response.json() == LOST


# -- ⑤ /sessions marks rows whose transcript is gone -----------------------
def test_sessions_rows_carry_a_transcript_flag(store_dir):
    alive = store_dir / "work" / f"2026-12-02-23-21-46_s-aaaa1111.jsonl"
    write_lines(alive, [{"role": "user", "content": "还在"}])
    write_index(
        store_dir,
        [
            row("s-aaaa1111", str(alive), updated_at=200),
            row("s-bbbb2222", str(store_dir / "work" / "gone.jsonl"), updated_at=100),
        ],
    )

    async def scenario():
        app, client = await open_app(make_settings(store_dir))
        try:
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    by_id = {item["session_id"]: item for item in body["sessions"]}
    assert set(by_id) == {"s-aaaa1111", "s-bbbb2222"}, "a row with a dead file is still listed"
    assert by_id["s-aaaa1111"]["transcript"] is True
    assert by_id["s-bbbb2222"]["transcript"] is False, "the UI can now say 记录已被清理"
    assert [item["session_id"] for item in body["sessions"]] == ["s-aaaa1111", "s-bbbb2222"]


def test_sessions_transcript_is_false_without_a_ledger(store_dir):
    """SESSION_PERSIST=0 has no rows to point at a file, so the flag is an honest false."""

    async def scenario():
        app, client = await open_app(
            make_settings(store_dir, session_persist=False, mcp_config_path=store_dir / "mcp.json")
        )
        try:
            from .helpers import parse_sse

            raw = (await client.post("/agent/stream", json={"prompt": "你好"})).text
            sid = parse_sse(raw)[0]["data"]["session_id"]
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    assert [item["transcript"] for item in body["sessions"]] == [False]


# -- ⑥ the fake is honest about what it did --------------------------------
async def drive_fake(text: str) -> tuple[list[dict], FakeSession]:
    """Run one turn on the fake and collect the raw SDK-shaped events it emitted."""
    session = FakeSession(step_delay=0.0)
    stream = session.events()
    seen: list[dict] = []

    async def consume() -> None:
        async for item in stream:
            seen.append(item)

    reader = asyncio.create_task(consume())
    await session.prompt(text)
    await asyncio.wait_for(reader, timeout=5.0)
    return seen, session


def kinds(events: list[dict]) -> list[str]:
    return [str(item.get("type")) for item in events]


def nested_kinds(events: list[dict]) -> list[str]:
    """`toolcall_start` rides inside a `message_update`, not as its own top-level type."""
    return [
        str(item["assistantMessageEvent"].get("type"))
        for item in events
        if item.get("type") == "message_update" and isinstance(item.get("assistantMessageEvent"), dict)
    ]


def test_fake_greeting_does_not_call_a_tool():
    events, session = run(drive_fake("你好呀"))
    assert "toolcall_start" not in nested_kinds(events)
    assert "tool_execution_start" not in kinds(events)
    # The turn still finishes normally.
    assert kinds(events)[0] == "agent_start"
    assert kinds(events)[-1] == "agent_settled"
    texts = "".join(
        item["assistantMessageEvent"]["delta"]
        for item in events
        if item.get("type") == "message_update"
    )
    assert texts.startswith("【fake 模拟】")
    assert "你好呀" in texts
    assert session._messages[-1]["content"].startswith("【fake 模拟】")


def test_fake_read_request_calls_the_read_tool_exactly_once():
    events, session = run(drive_fake("帮我读一下 docs/sse-contract.md"))
    assert nested_kinds(events).count("toolcall_start") == 1
    assert kinds(events).count("tool_execution_start") == 1
    assert kinds(events).count("tool_execution_end") == 1
    start = next(item for item in events if item.get("type") == "tool_execution_start")
    assert start["toolName"] == "read"
    texts = "".join(
        item["assistantMessageEvent"]["delta"]
        for item in events
        if item.get("type") == "message_update" and item["assistantMessageEvent"]["type"] == "text_delta"
    )
    assert "【fake 模拟】" in texts
    assert "本机未调用真实模型" in texts


@pytest.mark.parametrize("word", ["读", "打开", "看", "查找", "搜索", "列出", "read", "grep", "find", "ls", "fs_"])
def test_fake_tool_intent_words_all_trigger_the_call(word):
    events, _ = run(drive_fake(f"请{word}一下"))
    assert nested_kinds(events).count("toolcall_start") == 1


def test_fake_reply_echoes_and_truncates_to_60_chars():
    long_prompt = "请" * 80
    text = fake_reply(long_prompt)
    assert text == "【fake 模拟】收到：" + "请" * 60 + "；本机未调用真实模型。"


def test_fake_stream_over_sse_only_shows_tool_events_when_asked(store_dir):
    """/agent/stream is the user-visible path: no `tool_start` for a greeting."""

    async def stream_once(prompt: str) -> list[str]:
        from .helpers import parse_sse

        app, client = await open_app(make_settings(store_dir))
        try:
            raw = (await client.post("/agent/stream", json={"prompt": prompt})).text
            return [event["event"] for event in parse_sse(raw)]
        finally:
            await shutdown(app, client)

    greeting = run(stream_once("你好"))
    assert "tool_start" not in greeting
    assert "tool_end" not in greeting

    asking = run(stream_once("帮我读一下 docs"))
    assert asking.count("tool_start") == 1
    assert asking.count("tool_end") == 1
