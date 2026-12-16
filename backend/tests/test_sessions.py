from __future__ import annotations

import asyncio

from app.sessions import AgentSession


class StubSdk:
    """Mimics the measured 0.0.39 shapes: camelCase stats + compaction_start/end events."""

    def __init__(self, *, events: list[dict], used: tuple[int, int], compact_delay: float = 0.0) -> None:
        self._events = events
        self._used = used
        self._calls = 0
        self._compact_delay = compact_delay
        self.instructions: list[str | None] = []

    async def events(self):
        for event in self._events:
            await asyncio.sleep(0)
            yield event

    async def compact(self, instructions: str | None = None) -> dict[str, int]:
        self.instructions.append(instructions)
        await asyncio.sleep(self._compact_delay)
        self._calls += 1
        return {"contextTokens": self._used[1], "contextWindow": 12000}

    async def session_stats(self) -> dict:
        return {
            "sessionId": "sdk-1",
            "userMessages": 1,
            "assistantMessages": 2,
            "totalMessages": 3,
            "toolCalls": 1,
            "toolResults": 1,
            "tokens": {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0, "total": 15},
            "cost": 0.0,
            "contextUsage": {
                "tokens": self._used[min(self._calls, 1)],
                "contextWindow": 12000,
                "percent": 1,
            },
        }

    async def state(self) -> dict:
        return {"auto_compaction_enabled": True}


def run(coro):
    return asyncio.run(coro)


def test_compact_reports_reason_from_this_call():
    sdk = StubSdk(
        events=[
            {"type": "compaction_start", "auto": False},
            {"type": "compaction_end", "summary": "", "tokensBefore": 9000, "error": "Nothing to compact"},
        ],
        used=(9000, 9000),
    )
    session = AgentSession(sdk, compaction_event_timeout=0.2)

    async def scenario():
        return await session.compact("保留结论")

    result = run(scenario())
    assert sdk.instructions == ["保留结论"]
    assert result["compacted"] is False
    assert result["reason"] == "Nothing to compact"
    assert result["before"] == {"used": 9000, "window": 12000, "percent": 75.0}
    assert result["after"] == result["before"]


def test_compact_with_real_shrink_has_no_reason():
    sdk = StubSdk(
        events=[
            {"type": "compaction_start", "auto": False},
            {"type": "compaction_end", "summary": "摘要", "tokensBefore": 9000},
        ],
        used=(9000, 2100),
    )
    session = AgentSession(sdk, compaction_event_timeout=0.2)

    result = run(session.compact(None))
    assert result["compacted"] is True
    assert result["reason"] is None
    assert result["after"]["used"] == 2100
    assert result["after"]["percent"] == 17.5


def test_compact_without_events_reports_no_reason():
    sdk = StubSdk(events=[], used=(9000, 9000))
    session = AgentSession(sdk, compaction_event_timeout=0.05)

    result = run(session.compact())
    assert result["compacted"] is False
    assert result["reason"] is None


def test_stats_normalizes_camel_case_and_never_raises_on_missing_fields():
    class Sparse:
        async def session_stats(self) -> dict:
            return {}

        async def state(self) -> dict:
            return {}

    result = run(AgentSession(Sparse()).stats())
    assert result["tokens"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0}
    assert result["context"] == {"used": None, "window": None, "percent": None}
    assert result["messages"] == {"user": 0, "assistant": 0, "total": 0}
    assert result["tools"] == {"calls": 0, "results": 0}
    assert result["cost"] == 0.0
    assert result["auto_compaction"] is True


def test_stats_maps_measured_camel_case_fields():
    sdk = StubSdk(events=[], used=(11510, 11510))
    result = run(AgentSession(sdk).stats())
    assert result["session_id"] == "sdk-1"
    assert result["tokens"] == {"input": 10, "output": 5, "cache_read": 0, "cache_write": 0, "total": 15}
    assert result["context"] == {"used": 11510, "window": 12000, "percent": 95.9}
    assert result["messages"] == {"user": 1, "assistant": 2, "total": 3}
    assert result["tools"] == {"calls": 1, "results": 1}
    assert result["auto_compaction"] is True


def test_set_auto_compaction_reads_the_flag_back():
    class Toggle:
        def __init__(self) -> None:
            self.enabled = True

        async def set_auto_compaction(self, enabled: bool) -> None:
            self.enabled = enabled

        async def state(self):
            from types import SimpleNamespace

            return SimpleNamespace(auto_compaction_enabled=self.enabled)

    sdk = Toggle()
    session = AgentSession(sdk)
    assert run(session.set_auto_compaction(False)) is False
    assert run(session.set_auto_compaction(True)) is True
