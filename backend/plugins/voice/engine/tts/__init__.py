"""Voice capability: provider factory, sentence pipeline, LRU cache.

`TTS_PROVIDER` selects the backend:

* `gsvi` (default) — the real GPT-SoVITS-Inference service (`plugins.voice.engine.tts.gsvi`).
* `qwen-stub` — a silence WAV stub (`plugins.voice.engine.tts.qwen`); `describe()["stub"]` is True so nothing
  downstream can mistake it for a working Qwen backend.

Above the provider sits P0.1 — `segmenter` (split), `cache` (LRU), `pipeline` (bounded prefetch,
ordered chunks, cache hits, cancellable). GSVI cannot stream, so the pipeline is what makes a long
announcement start playing after one *sentence* instead of after the whole text.
"""

from __future__ import annotations

import os
from typing import Any

from .base import TtsError, TtsProvider, TtsResult
from .cache import LruTtsCache, cache_key
from .gsvi import GsviProvider
from .pipeline import DEFAULT_PREFETCH, SpeechChunk, TtsPipeline, TtsPipelineError
from .qwen import QwenStubProvider
from .segmenter import segment_text

DEFAULT_PROVIDER = "gsvi"
PROVIDERS: dict[str, type[TtsProvider]] = {
    GsviProvider.name: GsviProvider,
    QwenStubProvider.name: QwenStubProvider,
}

_cache: dict[tuple[str, str], TtsProvider] = {}


def provider_name() -> str:
    raw = os.getenv("TTS_PROVIDER")
    name = (raw or DEFAULT_PROVIDER).strip().lower() or DEFAULT_PROVIDER
    return name


def get_tts_provider(name: str | None = None) -> TtsProvider:
    """Return the configured provider, reusing it while the configuration is unchanged.

    The cache key carries the resolved provider *and* its GSVI endpoint, so a test (or an
    operator) that changes TTS_PROVIDER / TTS_GSVI_BASE_URL gets a fresh instance instead of
    a stale one, while identical configuration keeps returning the same object.
    """
    resolved = (name or provider_name()).strip().lower()
    factory = PROVIDERS.get(resolved)
    if factory is None:
        raise ValueError(
            f"未知的 TTS_PROVIDER={resolved!r}，可用：{sorted(PROVIDERS)}"
        )
    base_url = os.getenv("TTS_GSVI_BASE_URL", "") if resolved == GsviProvider.name else ""
    key = (resolved, base_url or "")
    cached = _cache.get(key)
    if cached is None:
        cached = factory()
        _cache[key] = cached
    return cached


def list_providers() -> dict[str, Any]:
    """The available names plus each provider's honest self-description."""
    return {
        "default": DEFAULT_PROVIDER,
        "selected": provider_name(),
        "available": sorted(PROVIDERS),
        "providers": [
            {"name": provider_name_, **PROVIDERS[provider_name_]().describe()}
            for provider_name_ in sorted(PROVIDERS)
        ],
    }


__all__ = [
    "DEFAULT_PREFETCH",
    "LruTtsCache",
    "SpeechChunk",
    "TtsError",
    "TtsPipeline",
    "TtsPipelineError",
    "TtsProvider",
    "TtsResult",
    "GsviProvider",
    "QwenStubProvider",
    "cache_key",
    "segment_text",
    "get_tts_provider",
    "list_providers",
    "provider_name",
    "PROVIDERS",
]
