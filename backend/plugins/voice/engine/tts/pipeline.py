"""Sentence-by-sentence TTS with bounded prefetch: play sentence 1 while 2..N are rendered (P0.1).

Why this exists: GSVI has no streaming synthesis (docs/sdk-notes.md §18.2) — one call returns the
whole utterance, so a 198-character announcement costs ~29 s before the first byte of audio exists.
Splitting it into sentences and prefetching them in the background turns that into
"first chunk = first sentence time" instead of "whole text time".
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator

from .base import TtsError, TtsProvider, TtsResult
from .cache import LruTtsCache, cache_key
from .segmenter import DEFAULT_MAX_CHARS, DEFAULT_MIN_CHARS, segment_text

# 默认 0 = 串行（不预取）。**这是实测决定的，不是保守**：
#   同一段 198 字、同一台单卡 GSVI，2026-11-23 实测
#     prefetch=0 → 首块  4.8s（≈ 首句单独合成 4.9s，正好是语义下界）
#     prefetch=2 → 首块 14.6s（3 路并发在单卡上互相抢，首块反而慢 3.2×）
#   预取只有在 TTS 后端能真正并发时才有收益（多卡 / 批处理 / 云 API）；
#   多卡或云端部署时用 TTS_PIPELINE_PREFETCH=1..2 打开。
DEFAULT_PREFETCH = 0
DEFAULT_TIMEOUT = 120.0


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


@dataclass(frozen=True, slots=True)
class SpeechChunk:
    """One playable piece of the utterance, in order. A zero latency means "came from the cache"."""

    index: int
    text: str
    audio: bytes
    mime: str
    latency_ms: int
    is_last: bool
    cached: bool = False


class TtsPipelineError(TtsError):
    """A sentence failed: failed_index and text say exactly which one and with what words."""

    def __init__(
        self,
        message: str,
        *,
        failed_index: int,
        text: str,
        total: int,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            raw=getattr(cause, "raw", None),
            base_url=getattr(cause, "base_url", None),
            status=getattr(cause, "status", None),
        )
        self.failed_index = failed_index
        self.text = text
        self.total = total
        self.cause = cause


class TtsPipeline:
    """Split, synthesise with bounded prefetch, yield in order. Shares one LruTtsCache.

    Contract of speak():

    * the first anext() waits for sentence 0 only, never for the whole text;
    * while chunk i is consumed, sentences i+1 .. i+prefetch are already synthesising, so at most
      prefetch + 1 requests are ever in flight against a single-GPU service (an unbounded fan-out
      would queue every sentence on one GPU and make all of them slower);
    * closing the iterator (barge-in) cancels every in-flight synthesis and waits for it to settle,
      so no background task survives the generator;
    * a failing sentence is never skipped silently: the chunks already produced are yielded first,
      then TtsPipelineError (a TtsError) carrying failed_index and the offending text is raised.
      Skipping would leave a hole in the announcement without anyone noticing.
    """

    def __init__(
        self,
        provider: TtsProvider,
        *,
        cache: LruTtsCache | None = None,
        prefetch: int | None = None,
        min_chars: int = DEFAULT_MIN_CHARS,
        max_chars: int = DEFAULT_MAX_CHARS,
        fmt: str = "mp3",
        timeout: float | None = None,
    ) -> None:
        resolved_prefetch = (
            _env_int("TTS_PIPELINE_PREFETCH", DEFAULT_PREFETCH) if prefetch is None else prefetch
        )
        if resolved_prefetch < 0:
            raise ValueError(f"prefetch 必须 >= 0，收到 {resolved_prefetch!r}")
        self.provider = provider
        self.cache = cache if cache is not None else LruTtsCache()
        self.prefetch = resolved_prefetch
        self.min_chars = min_chars
        self.max_chars = max_chars
        self.fmt = fmt
        self.timeout = _env_float("TTS_PIPELINE_TIMEOUT", DEFAULT_TIMEOUT) if timeout is None else timeout
        self._stats: dict[str, Any] = _empty_stats()

    def stats(self) -> dict[str, Any]:
        """Counters of the most recent speak() run (all zeros before the first one)."""
        return dict(self._stats)

    def _used_voice(self, voice: str | None) -> str | None:
        """The voice actually used, so None and "provider default" share one cache entry."""
        return voice or getattr(self.provider, "voice", None)

    async def _synthesize(self, text: str, *, voice: str | None, speed: float) -> TtsResult:
        key = cache_key(
            provider=getattr(self.provider, "name", "unknown"),
            voice=self._used_voice(voice),
            speed=speed,
            text=text,
            fmt=self.fmt,
        )
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        result = await self.provider.synthesize(
            text, voice=voice, speed=speed, fmt=self.fmt, timeout=self.timeout
        )
        # Only a returned result is cached: an exception never reaches this line.
        self.cache.put(key, result)
        return result

    async def speak(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
    ) -> AsyncIterator[SpeechChunk]:
        """Yield SpeechChunk in order, prefetching up to self.prefetch sentences ahead."""
        sentences = segment_text(text, min_chars=self.min_chars, max_chars=self.max_chars)
        stats = _empty_stats()
        stats["sentences"] = len(sentences)
        self._stats = stats
        if not sentences:
            return

        total = len(sentences)
        started = time.perf_counter()
        tasks: dict[int, asyncio.Task] = {}

        def launch(index: int) -> None:
            tasks[index] = asyncio.create_task(
                self._synthesize(sentences[index], voice=voice, speed=speed),
                name=f"tts-sentence-{index}",
            )

        next_launch = 0
        try:
            for index in range(total):
                # Keep exactly the window [index, index + prefetch] in flight: the sentence about
                # to be awaited plus the prefetch sentences rendering behind it. Launching is done
                # *here*, before popping index, so the new task never joins while the previous one
                # is still counted in flight (prefetch + 1 is a hard ceiling, not an average).
                while next_launch <= min(index + self.prefetch, total - 1):
                    launch(next_launch)
                    next_launch += 1
                task = tasks.pop(index)
                try:
                    result = await task
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    reason = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
                    raise TtsPipelineError(
                        f"第 {index + 1}/{total} 句合成失败：{reason}",
                        failed_index=index,
                        text=sentences[index],
                        total=total,
                        cause=exc,
                    ) from exc
                elapsed_ms = int(round((time.perf_counter() - started) * 1000))
                if index == 0:
                    stats["first_chunk_ms"] = elapsed_ms
                stats["total_ms"] = elapsed_ms
                stats["audio_bytes"] += len(result.audio)
                if result.cached:
                    stats["cache_hits"] += 1
                yield SpeechChunk(
                    index=index,
                    text=sentences[index],
                    audio=result.audio,
                    mime=result.mime,
                    latency_ms=result.latency_ms,
                    is_last=index == total - 1,
                    cached=result.cached,
                )
        finally:
            # barge-in / early exit / failure: nothing may outlive this generator.
            pending = [task for task in tasks.values() if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            tasks.clear()


def _empty_stats() -> dict[str, Any]:
    return {
        "sentences": 0,
        "first_chunk_ms": 0,
        "total_ms": 0,
        "audio_bytes": 0,
        "cache_hits": 0,
    }


__all__ = [
    "DEFAULT_PREFETCH",
    "SpeechChunk",
    "TtsPipeline",
    "TtsPipelineError",
]
