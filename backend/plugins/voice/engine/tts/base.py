"""TTS provider abstraction (语音能力 P0).

Every provider speaks the same three-method surface so the calling layer never needs to
know whether it is talking to a real cluster or a stub:

* `synthesize(...) -> TtsResult` — text in, audio bytes + real measured latency out.
* `health() -> dict` — must never raise; a dead backend is data, not an exception.
* `describe() -> dict` — the honest self-description (a stub says `stub: true`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


class TtsError(RuntimeError):
    """A synthesis attempt that produced no usable audio.

    `message` is the human/model readable reason (a provider's own Chinese error text is
    passed through verbatim), `raw` keeps the first 200 bytes/chars of the offending body so
    a failure can be diagnosed without re-running the request, `base_url` names the backend
    so a connection failure is unambiguous.
    """

    def __init__(
        self,
        message: str,
        *,
        raw: str | bytes | None = None,
        base_url: str | None = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.raw = raw
        self.base_url = base_url
        self.status = status


@dataclass(frozen=True, slots=True)
class TtsResult:
    """One synthesised utterance. `latency_ms` is measured, never estimated.

    `cached` is set by :class:`plugins.voice.engine.tts.cache.LruTtsCache` when the audio came from the cache: such a
    result reports `latency_ms=0`, so no caller can mistake a cache hit for a fast synthesis.
    """

    audio: bytes
    mime: str
    provider: str
    voice: str | None
    latency_ms: int
    request_id: str | None = None
    cached: bool = False


class TtsProvider(ABC):
    """The contract. Subclasses keep `name` stable: it is the value of TTS_PROVIDER."""

    name = "abstract"

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        fmt: str = "mp3",
        timeout: float = 120,
    ) -> TtsResult:
        """Render `text` to audio. Raises :class:`TtsError` instead of returning junk."""

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """Probe the backend. Never raises."""

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        """What this provider actually is, including `stub` when it is not real."""
