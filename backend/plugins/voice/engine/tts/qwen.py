"""Qwen TTS — **stub only** in this round.

There is no DashScope key on this host, so nothing here may pretend to be a real Qwen
backend. The stub returns 0.5s of digital silence as a playable 16 kHz mono WAV: enough to
prove the calling path (mime, byte count, latency accounting, playback plumbing) end to end,
and obvious to the ear that it is not speech.

`TTS_QWEN_STUB_FORBIDDEN=1` makes it refuse to run, so nobody can ship it as if it were the
real thing.
"""

from __future__ import annotations

import io
import os
import time
import wave
from typing import Any

from .base import TtsError, TtsProvider, TtsResult

SAMPLE_RATE = 16_000
SECONDS = 0.5
SAMPLE_WIDTH = 2  # 16-bit PCM


def _silence_wav(seconds: float = SECONDS, rate: int = SAMPLE_RATE) -> bytes:
    frames = int(rate * seconds)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(SAMPLE_WIDTH)
        handle.setframerate(rate)
        handle.writeframes(b"\x00" * (frames * SAMPLE_WIDTH))
    return buffer.getvalue()


def _forbidden() -> bool:
    raw = os.getenv("TTS_QWEN_STUB_FORBIDDEN")
    if raw is None:
        return False
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


class QwenStubProvider(TtsProvider):
    name = "qwen-stub"

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        fmt: str = "mp3",
        timeout: float = 120,
    ) -> TtsResult:
        if _forbidden():
            raise TtsError(
                "qwen-stub 已被 TTS_QWEN_STUB_FORBIDDEN=1 禁用：没有 DashScope key，本轮只有桩实现"
            )
        started = time.perf_counter()
        audio = _silence_wav()
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        return TtsResult(
            audio=audio,
            mime="audio/wav",
            provider=self.name,
            voice=voice or "qwen-stub-silence",
            latency_ms=latency_ms,
            request_id=None,
        )

    async def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "stub": True,
            "provider": self.name,
            "note": "桩实现：没有任何真实 Qwen 后端参与",
        }

    def describe(self) -> dict[str, Any]:
        return {
            "provider": self.name,
            "stub": True,
            "real": False,
            "sample_rate": SAMPLE_RATE,
            "seconds": SECONDS,
            "mime": "audio/wav",
            "note": "静音 WAV 桩：无 DashScope key，禁止当作真实 TTS 使用",
            "forbidden": _forbidden(),
        }
