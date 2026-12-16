"""In-process LRU cache for synthesised audio (语音 P0.1).

Synthesis is expensive and the same sentence is spoken again and again in an outbound-call flow
(greetings, prompt menus, error notices). Caching by content means a repeat costs nothing:

* key = provider + voice + speed + fmt + sha256(text);
* default 32 entries / 10 minutes TTL (`TTS_CACHE_MAX` / `TTS_CACHE_TTL_SECONDS`);
  `TTS_CACHE_MAX=0` disables the cache instead of silently keeping one entry;
* a hit comes back with `latency_ms=0` and `cached=True` — the number has to say "no synthesis
  happened", otherwise a cached call would lie about service latency;
* **only successful audio is stored**: the pipeline calls `put` after a synthesis returned, never in
  an error path, and an empty body is refused here as well;
* the clock is injectable, so a TTL test needs no `sleep`.
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import OrderedDict
from dataclasses import replace
from typing import Any, Callable

from .base import TtsResult

DEFAULT_MAX_ENTRIES = 32
DEFAULT_TTL_SECONDS = 600.0  # 10 minutes


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def cache_key(
    *,
    provider: str,
    voice: str | None,
    speed: float,
    text: str,
    fmt: str = "mp3",
) -> str:
    """Stable cache key. `fmt` is part of it because it changes the returned bytes."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"{provider}|{voice or ''}|{float(speed):.3f}|{fmt}|{digest}"


class LruTtsCache:
    """Bounded, TTL'd LRU of `TtsResult` keyed by `cache_key(...)`."""

    def __init__(
        self,
        max_entries: int | None = None,
        ttl_seconds: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        resolved_max = _env_int("TTS_CACHE_MAX", DEFAULT_MAX_ENTRIES) if max_entries is None else max_entries
        resolved_ttl = (
            _env_float("TTS_CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS) if ttl_seconds is None else ttl_seconds
        )
        if resolved_max < 0:
            raise ValueError(f"max_entries 必须 >= 0，收到 {resolved_max!r}")
        self.max_entries = resolved_max
        self.ttl_seconds = float(resolved_ttl)
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, TtsResult]] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._expired = 0
        self._evictions = 0

    # -- public surface ---------------------------------------------------
    def get(self, key: str) -> TtsResult | None:
        """Return the cached result with `latency_ms=0` / `cached=True`, or None."""
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return None
        expires_at, result = entry
        if self.ttl_seconds > 0 and expires_at <= self._clock():
            del self._entries[key]
            self._expired += 1
            self._misses += 1
            return None
        self._entries.move_to_end(key)  # mark as most recently used
        self._hits += 1
        return replace(result, latency_ms=0, cached=True)

    def put(self, key: str, result: TtsResult) -> None:
        """Store a *successful* result. Empty audio is refused rather than cached."""
        if self.max_entries == 0:
            return
        if not result.audio:
            return
        expires_at = (self._clock() + self.ttl_seconds) if self.ttl_seconds > 0 else float("inf")
        self._entries.pop(key, None)
        self._entries[key] = (expires_at, replace(result, cached=False))
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
            self._evictions += 1

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._entries

    def stats(self) -> dict[str, Any]:
        return {
            "entries": len(self._entries),
            "max_entries": self.max_entries,
            "ttl_seconds": self.ttl_seconds,
            "hits": self._hits,
            "misses": self._misses,
            "expired": self._expired,
            "evictions": self._evictions,
        }


__all__ = [
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TTL_SECONDS",
    "LruTtsCache",
    "cache_key",
]
