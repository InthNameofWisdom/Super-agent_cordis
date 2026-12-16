"""Scripted stand-in for super_sdk.Session with the same async surface."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any


CONTEXT_WINDOW = 262144
CONTEXT_FLOOR = 900

# Contract §3.7 offline mode: the fake echoes instead of thinking, so it must say so.
FAKE_PREFIX = "【fake 模拟】收到："
FAKE_NOTE = "；本机未调用真实模型。"
FAKE_TOOL_NOTE = "（fake 模拟）工具结果已收到，内容为脚本化回放。"
ECHO_CHARS = 60
# When does the scripted tool call fire? Only on an *intent to touch files* -- the Chinese verbs a
# user actually types plus the read-only tool names of this repo. This keeps the offline mode
# honest: a greeting gets a greeting, not a phantom "read docs/sse-contract.md" on every turn.
TOOL_INTENT_WORDS = (
    "读",
    "打开",
    "打开文件",
    "看",
    "查看",
    "查找",
    "搜索",
    "列出",
    "列一下",
    "找",
    "write",
    "read",
    "open",
    "grep",
    "find",
    "ls",
    "cat",
    "search",
    "list",
    "fs_",
)


def wants_tools(text: str) -> bool:
    """True when the prompt asks for a file/tool action (see TOOL_INTENT_WORDS)."""
    lowered = str(text or "").lower()
    return any(word in lowered for word in TOOL_INTENT_WORDS)


def fake_reply(text: str) -> str:
    """The honest one-liner: what the user said, plus "no real model ran here"."""
    echo = " ".join(str(text or "").split())[:ECHO_CHARS]
    return f"{FAKE_PREFIX}{echo}{FAKE_NOTE}"


class FakeSession:
    def __init__(self, *, step_delay: float = 0.04, session_file: str | os.PathLike[str] | None = None) -> None:
        # session_file mirrors the SDK's persisted transcript so the offline modes exercise the
        # same "write a jsonl, reopen it later" path as a real session (contract §3.7).
        self.session_file = str(session_file) if session_file else None
        self.session_name: str | None = None
        self.step_delay = max(0.0, step_delay)
        self._context_tokens = 1200
        self._input_tokens = 0
        self._output_tokens = 0
        self._tool_calls = 0
        self._tool_results = 0
        self._auto_compaction = True
        self.session_id = f"fake-{int(time.time() * 1000)}"
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._turn = 0
        self._aborted = False
        self._streaming = False
        self._messages: list[dict[str, Any]] = []
        self._closed = False
        self._steering: list[str] = []

    @classmethod
    def open(cls, path: str | os.PathLike[str], *, step_delay: float = 0.0) -> "FakeSession":
        """Reopen a transcript written by an earlier FakeSession (the offline 'open:<file>')."""
        session = cls(step_delay=step_delay, session_file=path)
        session._load()
        return session

    def _load(self) -> None:
        if not self.session_file:
            return
        try:
            raw = Path(self.session_file).read_text(encoding="utf-8")
        except OSError:
            return
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("role"), str):
                self._messages.append(item)
        for item in self._messages:
            self._context_tokens += 40 + len(str(item.get("content") or ""))

    def _flush(self) -> None:
        if not self.session_file:
            return
        path = Path(self.session_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            body = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in self._messages)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            return

    async def messages(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._messages]

    async def set_session_name(self, name: str) -> None:
        self.session_name = name

    def events(self) -> Any:
        return _Stream(self)

    def steer(self, text: str) -> None:
        self._steering.append(text)
        if self._streaming:
            asyncio.create_task(self._emit_queue())

    async def _emit_queue(self) -> None:
        await self._queue.put(
            {"type": "queue_update", "steering": list(self._steering), "followUp": []}
        )

    async def prompt(self, text: str) -> None:
        self._aborted = False
        self._steering = []
        self._turn += 1
        self._streaming = True
        self._messages.append({"role": "user", "content": text})
        self._input_tokens += 40 + len(text)
        self._context_tokens += 40 + len(text)
        try:
            await self._emit("agent_start", {})
            await self._emit("message_start", {"message": {"role": "assistant"}})
            head = fake_reply(text)
            if self._aborted:
                return
            await self._emit(
                "message_update",
                {"assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": head}},
            )
            # The tool call is scripted, not derived from the turn: it fires only when the prompt
            # itself asks for a file action (see TOOL_INTENT_WORDS), so a plain greeting ends as a
            # plain greeting. The event names/fields stay exactly what the real SDK emits.
            reply = head
            if wants_tools(text):
                if self._aborted:
                    return
                await self._emit(
                    "message_update",
                    {
                        "assistantMessageEvent": {
                            "type": "toolcall_start",
                            "contentIndex": 1,
                            "id": "call_fake_1",
                            "toolName": "read",
                        }
                    },
                )
                await self._emit(
                    "tool_execution_start",
                    {"toolCallId": "call_fake_1", "toolName": "read", "args": {"path": "docs/sse-contract.md"}},
                )
                self._tool_calls += 1
                self._tool_results += 1
                self._context_tokens += 260
                await self._emit(
                    "tool_execution_end",
                    {
                        "toolCallId": "call_fake_1",
                        "toolName": "read",
                        "result": {"content": [{"type": "text", "text": "# SSE 契约（fake 结果）"}]},
                        "isError": False,
                    },
                )
                if self._aborted:
                    return
                await self._emit(
                    "message_update",
                    {
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "contentIndex": 0,
                            "delta": FAKE_TOOL_NOTE,
                        }
                    },
                )
                reply = head + FAKE_TOOL_NOTE
            self._messages.append({"role": "assistant", "content": reply})
            await self._emit("message_end", {"message": {"role": "assistant"}})
            await self._emit("agent_settled", {})
        finally:
            self._streaming = False
            self._flush()
            await self._queue.put({"__end__": self._turn})

    async def _emit(self, kind: str, data: dict[str, Any]) -> None:
        if self.step_delay:
            await asyncio.sleep(self.step_delay)
        await self._queue.put({"type": kind, **data})

    async def abort(self) -> None:
        self._aborted = True

    def _context(self) -> dict[str, Any]:
        used = self._context_tokens
        return {
            "used": used,
            "window": CONTEXT_WINDOW,
            "percent": round(used / CONTEXT_WINDOW * 100, 1),
        }

    async def stats(self) -> dict[str, Any]:
        self._output_tokens += 12
        return {
            "session_id": self.session_id,
            "tokens": {
                "input": self._input_tokens,
                "output": self._output_tokens,
                "cache_read": 0,
                "cache_write": 0,
                "total": self._input_tokens + self._output_tokens,
            },
            "context": self._context(),
            "messages": {
                "user": sum(1 for message in self._messages if message["role"] == "user"),
                "assistant": sum(1 for message in self._messages if message["role"] == "assistant"),
                "total": len(self._messages),
            },
            "tools": {"calls": self._tool_calls, "results": self._tool_results},
            "cost": 0.0,
            "auto_compaction": self._auto_compaction,
        }

    async def compact(self, instructions: str | None = None) -> dict[str, Any]:
        before = self._context()
        if self._context_tokens > CONTEXT_FLOOR:
            self._context_tokens = max(CONTEXT_FLOOR, int(self._context_tokens * 0.4))
            reason = None
        else:
            reason = "Nothing to compact"
        after = self._context()
        return {
            "before": before,
            "after": after,
            "compacted": after["used"] < before["used"],
            "reason": reason,
        }

    async def set_auto_compaction(self, enabled: bool) -> bool:
        self._auto_compaction = bool(enabled)
        return self._auto_compaction

    async def state(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "auto_compaction_enabled": self._auto_compaction,
            "model": {"id": "fake-1", "provider": "fake"},
            "is_streaming": self._streaming,
            "message_count": len(self._messages),
            "session_file": self.session_file,
            "session_name": self.session_name,
            "thinking_level": "off",
            "tools": ["read"],
        }

    async def tools(self) -> list[str]:
        return ["read"]

    async def available_models(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "fake-1",
                "name": "Fake 1",
                "provider": "fake",
                "baseUrl": None,
                "contextWindow": CONTEXT_WINDOW,
                "maxTokens": 4096,
            }
        ]

    async def aclose(self) -> None:
        self._closed = True

    def close(self) -> None:
        self._closed = True


class _Stream:
    def __init__(self, session: FakeSession) -> None:
        self._session = session
        self._base = session._turn

    def __aiter__(self) -> "_Stream":
        return self

    async def __anext__(self) -> dict[str, Any]:
        while True:
            item = await self._session._queue.get()
            turn = item.get("__end__")
            if turn is not None:
                if turn <= self._base:
                    continue
                raise StopAsyncIteration
            return item
