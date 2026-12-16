"""Pending `ask_user` questions: registration, answer resolution, long-poll wait.

Contract §3.3: a question lives in-process, is broadcast to every streaming session as a
`question` SSE frame, and is resolved globally by `question_id` (not per session).
"""

from __future__ import annotations

import asyncio
import math
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import sdk_bridge

DEFAULT_TIMEOUT = 300.0
MAX_TIMEOUT = 900.0
# An answered question stays resolvable for a short while so a repeat answer gets 409,
# then it expires and `/answer` degrades to 404.
ANSWERED_TTL = 60.0

STATUS_PENDING = "pending"
STATUS_ANSWERED = "answered"
STATUS_TIMEOUT = "timeout"
STATUS_CANCELLED = "cancelled"


class NoActiveTurn(RuntimeError):
    """Raised when nothing is streaming: the MCP process turns this into a tool error text."""


class QuestionNotFound(LookupError):
    """Unknown or expired question id."""


class AlreadyAnswered(RuntimeError):
    """The question already carried an answer."""


def new_question_id() -> str:
    return f"q-{secrets.token_hex(3)}"


def clamp_timeout(value: Any, *, default: float = DEFAULT_TIMEOUT, maximum: float = MAX_TIMEOUT) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        return default
    return min(seconds, maximum)


def normalize_answer(labels: Any, custom: Any) -> dict[str, Any]:
    """Contract §3.3 answer shape; labels/custom must not both be empty."""
    items: list[str] = []
    if isinstance(labels, (list, tuple)):
        for label in labels:
            text = label.strip() if isinstance(label, str) else ""
            if text and text not in items:
                items.append(text)
    text = custom.strip() if isinstance(custom, str) else ""
    if not items and not text:
        raise ValueError("labels and custom cannot both be empty")
    return {"labels": items, "custom": text or None}


@dataclass
class PendingQuestion:
    question_id: str
    data: dict[str, Any]
    timeout: float
    future: asyncio.Future[dict[str, Any] | None]
    status: str = STATUS_PENDING
    expires_at: float | None = None


class QuestionRegistry:
    """In-process question table.

    `broadcast` pushes one SSE frame to every live `event_stream` (returns the number of
    streams it reached); `has_active_turn` reports whether any stream is registered.
    """

    def __init__(
        self,
        *,
        broadcast: Callable[[sdk_bridge.SseEvent], int],
        has_active_turn: Callable[[], bool],
        default_timeout: float = DEFAULT_TIMEOUT,
        max_timeout: float = MAX_TIMEOUT,
        answered_ttl: float = ANSWERED_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._broadcast = broadcast
        self._has_active_turn = has_active_turn
        self.default_timeout = default_timeout
        self.max_timeout = max_timeout
        self.answered_ttl = answered_ttl
        self._clock = clock
        self._pending: dict[str, PendingQuestion] = {}

    def __len__(self) -> int:
        return len(self._pending)

    def pending_ids(self) -> list[str]:
        self._purge()
        return list(self._pending)

    def get(self, question_id: str) -> PendingQuestion | None:
        self._purge()
        return self._pending.get(question_id)

    def create(
        self,
        *,
        question: str,
        header: str | None = None,
        options: Any = None,
        multi_select: bool = False,
        allow_custom: bool = True,
        timeout_seconds: Any = None,
    ) -> PendingQuestion:
        """Register + broadcast one question. Raises NoActiveTurn when no stream is live."""
        if not self._has_active_turn():
            raise NoActiveTurn("no active turn")
        text = question.strip() if isinstance(question, str) else ""
        if not text:
            raise ValueError("question is required")
        self._purge()
        question_id = new_question_id()
        while question_id in self._pending:
            question_id = new_question_id()
        event = sdk_bridge.question_event(
            question_id,
            question=text,
            header=header,
            options=options,
            multi_select=multi_select,
            allow_custom=allow_custom,
        )
        pending = PendingQuestion(
            question_id=question_id,
            data=event.data,
            timeout=clamp_timeout(timeout_seconds, default=self.default_timeout, maximum=self.max_timeout),
            future=asyncio.get_running_loop().create_future(),
        )
        delivered = self._broadcast(event)
        if delivered <= 0:
            raise NoActiveTurn("no active turn")
        self._pending[question_id] = pending
        return pending

    async def wait(self, pending: PendingQuestion) -> dict[str, Any]:
        """Long-poll: block (without touching the event loop) until answered or timed out."""
        try:
            answer = await asyncio.wait_for(asyncio.shield(pending.future), timeout=pending.timeout)
        except asyncio.TimeoutError:
            self._expire(pending, STATUS_TIMEOUT)
            return {"status": STATUS_TIMEOUT, "answer": None}
        except asyncio.CancelledError:
            self._expire(pending, STATUS_CANCELLED)
            raise
        return {"status": STATUS_ANSWERED, "answer": answer}

    def answer(self, question_id: str, labels: Any = None, custom: Any = None) -> dict[str, Any]:
        """Resolve one question globally: 404 unknown/expired, 409 already answered."""
        self._purge()
        pending = self._pending.get(question_id)
        if pending is None:
            raise QuestionNotFound(question_id)
        if pending.status == STATUS_ANSWERED or pending.future.done():
            raise AlreadyAnswered(question_id)
        answer = normalize_answer(labels, custom)
        pending.status = STATUS_ANSWERED
        pending.expires_at = self._clock() + self.answered_ttl
        if not pending.future.done():
            pending.future.set_result(answer)
        return answer

    def drop(self, question_id: str) -> None:
        pending = self._pending.pop(question_id, None)
        if pending is not None and not pending.future.done():
            pending.future.cancel()

    def _expire(self, pending: PendingQuestion, status: str) -> None:
        pending.status = status
        self._pending.pop(pending.question_id, None)
        if not pending.future.done():
            pending.future.cancel()

    def _purge(self) -> None:
        now = self._clock()
        for question_id, pending in list(self._pending.items()):
            if pending.expires_at is not None and pending.expires_at <= now:
                self._pending.pop(question_id, None)
