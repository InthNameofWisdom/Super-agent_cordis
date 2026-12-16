"""P0.1 pipeline tests: segmentation, ordered prefetch, cancellation, failure, cache.

No network: the autouse fixture below makes an httpx.AsyncClient without an injected
httpx.MockTransport raise, exactly like tests/test_tts.py does.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from plugins.voice.engine.tts import (
    GsviProvider,
    LruTtsCache,
    TtsError,
    TtsPipeline,
    TtsPipelineError,
    TtsProvider,
    TtsResult,
    cache_key,
    segment_text,
)
from plugins.voice.engine.tts.segmenter import content_length

AUDIO = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 512


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_tts_env(monkeypatch):
    """No ambient TTS_* env may leak into a test (the real .env points at a live service)."""
    for name in (
        "TTS_PROVIDER",
        "TTS_GSVI_BASE_URL",
        "TTS_GSVI_VOICE",
        "TTS_QWEN_STUB_FORBIDDEN",
        "TTS_PIPELINE_PREFETCH",
        "TTS_PIPELINE_TIMEOUT",
        "TTS_CACHE_MAX",
        "TTS_CACHE_TTL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch):
    """Hard proof that this module never reaches the network."""
    original = httpx.AsyncClient.__init__

    def guarded(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            raise AssertionError("测试不得访问网络：必须注入 httpx.MockTransport")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", guarded)


class FakeProvider(TtsProvider):
    """A provider whose delay/failure is scripted per sentence text, and which counts concurrency."""

    name = "fake"

    def __init__(self, *, delay=0.0, delay_for=None, fail_for=None, voice="fake-voice"):
        self.base_delay = delay
        self.delay_for = delay_for
        self.fail_for = fail_for
        self.voice = voice
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.cancelled = 0

    async def synthesize(self, text, *, voice=None, speed=1.0, fmt="mp3", timeout=120):
        self.calls.append(text)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        started = time.perf_counter()
        try:
            delay = self.delay_for(text) if self.delay_for else self.base_delay
            if delay:
                await asyncio.sleep(delay)
            if self.fail_for is not None and self.fail_for(text):
                raise TtsError("假 provider 故意失败：" + text[:8])
            return TtsResult(
                audio=AUDIO,
                mime="audio/mpeg",
                provider=self.name,
                voice=voice or self.voice,
                latency_ms=max(1, int((time.perf_counter() - started) * 1000)),
            )
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1

    async def health(self):
        return {"ok": True, "stub": True}

    def describe(self):
        return {"provider": self.name, "stub": True}


async def collect(pipeline, text, **kwargs):
    return [chunk async for chunk in pipeline.speak(text, **kwargs)]


# --- segmentation ----------------------------------------------------------
SEGMENT_SAMPLES = [
    "您好，这里是智能外呼中心。我们注意到您提交了工单！请问方便沟通吗？",
    "第一句。第二句！第三句？第四句；第五句…第六句。",
    "圆周率 3.14 是常数。版本 v1.2 已发布！ e.g. 这是缩写。",
    "Hello world. This is fine! Is it? Yes; really.",
    "第一行内容\n第二行内容\r\n\n第三行内容",
    "  前后都有空白。  中间也有 空白  。  ",
    "没有任何断句符号的长句子" * 3,
    "短。很短。好。",
    "！！！……",
]


@pytest.mark.parametrize("text", SEGMENT_SAMPLES)
@pytest.mark.parametrize("max_chars", [10, 20, 80])
def test_segment_never_loses_a_character(text, max_chars):
    chunks = segment_text(text, max_chars=max_chars)
    if content_length(text) == 0:
        assert chunks == [], "纯标点/纯空白按契约跳过（没有可播报内容）"
        return
    assert "".join(chunks) == "".join(text.split())


@pytest.mark.parametrize("text", SEGMENT_SAMPLES)
def test_segment_chunks_are_ordered_slices(text):
    chunks = segment_text(text)
    joined = "".join(chunks)
    cursor = 0
    for chunk in chunks:
        cursor = joined.index(chunk, cursor) + len(chunk)
    assert cursor == len(joined)


def test_segment_keeps_punctuation_with_previous_sentence():
    assert segment_text("第一句。第二句！") == ["第一句。", "第二句！"]


def test_segment_merges_short_piece_forward():
    chunks = segment_text("好。今天天气不错。", min_chars=2)
    assert len(chunks) == 1 and chunks[0] == "好。今天天气不错。"


def test_segment_merges_dangling_punctuation_run():
    chunks = segment_text("第一句内容。！！！第二句内容。")
    assert chunks == ["第一句内容。！！！", "第二句内容。"]


def test_segment_drops_punctuation_only_text():
    assert segment_text("！！！……？") == []
    assert segment_text("   \n\t  ") == []


def test_segment_splits_long_sentence_at_secondary_mark():
    text = "第一部分内容比较长需要切分，第二部分内容也比较长，第三部分内容同样很长。"
    chunks = segment_text(text, max_chars=12)
    assert all(len(chunk) <= 12 for chunk in chunks)
    assert "".join(chunks) == "".join(text.split())
    assert any(chunk.endswith("，") for chunk in chunks)


def test_segment_hard_cuts_without_break():
    text = "一" * 30
    chunks = segment_text(text, max_chars=10)
    assert chunks == ["一" * 10, "一" * 10, "一" * 10]


def test_segment_newline_is_a_break():
    chunks = segment_text("第一行内容\n第二行内容")
    assert chunks == ["第一行内容", "第二行内容"]


def test_segment_english_decimal_and_abbreviation_stay_whole():
    chunks = segment_text("圆周率 3.14 是常数。")
    assert len(chunks) == 1 and "3.14" in chunks[0]


def test_segment_content_length_ignores_punctuation():
    assert content_length("好。") == 1
    assert content_length("……") == 0
    assert content_length("ok") == 2


def test_segment_rejects_impossible_limits():
    with pytest.raises(ValueError):
        segment_text("内容。", max_chars=0)
    with pytest.raises(ValueError):
        segment_text("内容。", min_chars=5, max_chars=4)
    with pytest.raises(ValueError):
        segment_text("内容。", min_chars=-1)


# --- pipeline: ordering, prefetch, cancellation, failure -------------------
def test_first_chunk_waits_only_for_the_first_sentence():
    text = "第一句在这里。第二句在这里。第三句在这里。第四句在这里。"
    sentences = segment_text(text)
    assert len(sentences) == 4
    provider = FakeProvider(delay_for=lambda t: 0.02 if t == sentences[0] else 0.4)
    pipeline = TtsPipeline(provider, prefetch=2)

    async def scenario():
        started = time.perf_counter()
        generator = pipeline.speak(text)
        first = await generator.__anext__()
        elapsed = time.perf_counter() - started
        rest = [chunk async for chunk in generator]
        return first, elapsed, rest

    first, elapsed, rest = run(scenario())
    assert first.index == 0 and first.text == sentences[0]
    assert elapsed < 0.2, f"首块等了整段：{elapsed:.3f}s（应当只等第一句 ~0.02s）"
    assert [chunk.index for chunk in rest] == [1, 2, 3]
    assert rest[-1].is_last is True and first.is_last is False
    assert pipeline.stats()["first_chunk_ms"] < 200


def test_prefetch_is_bounded_and_ordered():
    text = "".join(f"第{i}句内容在这里。" for i in range(8))
    sentences = segment_text(text)
    assert len(sentences) == 8
    provider = FakeProvider(delay=0.03)
    pipeline = TtsPipeline(provider, prefetch=2)

    chunks = run(collect(pipeline, text))
    assert [chunk.text for chunk in chunks] == sentences
    assert [chunk.index for chunk in chunks] == list(range(8))
    assert provider.max_in_flight <= pipeline.prefetch + 1, provider.max_in_flight
    assert provider.max_in_flight >= 2, "预取没有真的并发起来"
    stats = pipeline.stats()
    assert stats["sentences"] == 8
    assert stats["audio_bytes"] == sum(len(chunk.audio) for chunk in chunks)
    assert stats["cache_hits"] == 0
    assert 0 < stats["first_chunk_ms"] <= stats["total_ms"]


def test_prefetch_zero_is_sequential():
    text = "第一句内容。第二句内容。第三句内容。"
    provider = FakeProvider(delay=0.0)
    pipeline = TtsPipeline(provider, prefetch=0)
    assert len(run(collect(pipeline, text))) == 3
    assert provider.max_in_flight == 1


def test_aclose_cancels_every_in_flight_synthesis():
    text = "第一句内容。第二句内容。第三句内容。第四句内容。"
    sentences = segment_text(text)
    provider = FakeProvider(delay_for=lambda t: 0.01 if t == sentences[0] else 1.0)
    pipeline = TtsPipeline(provider, prefetch=2)

    async def scenario():
        generator = pipeline.speak(text)
        first = await generator.__anext__()
        await generator.aclose()
        await asyncio.sleep(0)
        return first, len(asyncio.all_tasks()), provider.cancelled

    first, alive, cancelled = run(scenario())
    assert first.index == 0
    assert alive == 1, f"取消后仍有 {alive - 1} 个后台任务存活"
    assert cancelled >= 2, provider.cancelled


def test_failure_yields_finished_chunks_then_raises():
    text = "第一句内容。第二句内容。第三句内容。"
    sentences = segment_text(text)
    provider = FakeProvider(delay=0.01, fail_for=lambda t: t == sentences[1])
    pipeline = TtsPipeline(provider, prefetch=1)

    async def scenario():
        seen = []
        caught = None
        try:
            async for chunk in pipeline.speak(text):
                seen.append(chunk)
        except TtsPipelineError as exc:
            caught = exc
        await asyncio.sleep(0)
        return seen, caught, len(asyncio.all_tasks())

    seen, caught, alive = run(scenario())
    assert [chunk.index for chunk in seen] == [0], "已成功的块必须先吐出来"
    assert caught is not None
    assert isinstance(caught, TtsError)
    assert caught.failed_index == 1
    assert caught.text == sentences[1]
    assert caught.total == 3
    assert "第 2/3 句" in caught.message
    assert alive == 1


def test_blank_text_yields_nothing():
    pipeline = TtsPipeline(FakeProvider())

    async def scenario():
        return [chunk async for chunk in pipeline.speak("   \n\t ")]

    assert run(scenario()) == []
    assert pipeline.stats()["sentences"] == 0


def test_pipeline_over_gsvi_mock_transport():
    def handler(request):
        return httpx.Response(200, content=AUDIO, headers={"content-type": "audio/wav"})

    provider = GsviProvider(base_url="http://gsvi.test:8000", transport=httpx.MockTransport(handler))
    pipeline = TtsPipeline(provider)
    chunks = run(collect(pipeline, "第一句内容。第二句内容。"))
    assert len(chunks) == 2
    assert chunks[0].mime == "audio/wav"
    assert chunks[0].cached is False


# --- cache -----------------------------------------------------------------
def _result(latency_ms=5200):
    return TtsResult(
        audio=AUDIO, mime="audio/mpeg", provider="fake", voice="v", latency_ms=latency_ms
    )


def test_cache_hit_is_zero_latency_and_flagged():
    now = [100.0]
    cache = LruTtsCache(max_entries=4, ttl_seconds=60, clock=lambda: now[0])
    key = cache_key(provider="fake", voice="v", speed=1.0, text="你好。")
    assert cache.get(key) is None
    cache.put(key, _result())
    hit = cache.get(key)
    assert hit is not None
    assert hit.latency_ms == 0 and hit.cached is True
    assert hit.audio == AUDIO
    assert cache.stats()["hits"] == 1


def test_cache_key_separates_voice_speed_and_text():
    base = dict(provider="fake", voice="v", speed=1.0, text="你好。")
    assert cache_key(**base) == cache_key(**base)
    assert cache_key(**base) != cache_key(**{**base, "voice": "w"})
    assert cache_key(**base) != cache_key(**{**base, "speed": 1.2})
    assert cache_key(**base) != cache_key(**{**base, "text": "你好！"})
    assert cache_key(**base) != cache_key(**{**base, "fmt": "wav"})


def test_cache_ttl_expiry():
    now = [0.0]
    cache = LruTtsCache(max_entries=4, ttl_seconds=10, clock=lambda: now[0])
    key = cache_key(provider="fake", voice="v", speed=1.0, text="你好。")
    cache.put(key, _result())
    assert cache.get(key) is not None
    now[0] = 10.5
    assert cache.get(key) is None
    assert cache.stats()["expired"] == 1


def test_cache_lru_eviction():
    cache = LruTtsCache(max_entries=2, ttl_seconds=0)
    keys = [cache_key(provider="fake", voice="v", speed=1.0, text=f"第{i}句。") for i in range(3)]
    cache.put(keys[0], _result())
    cache.put(keys[1], _result())
    assert cache.get(keys[0]) is not None  # touch -> keys[1] is now the LRU entry
    cache.put(keys[2], _result())
    assert cache.get(keys[1]) is None
    assert cache.get(keys[0]) is not None and cache.get(keys[2]) is not None
    assert cache.stats()["evictions"] == 1


def test_cache_refuses_empty_audio_and_can_be_disabled():
    disabled = LruTtsCache(max_entries=0, ttl_seconds=60)
    disabled.put("k", _result())
    assert len(disabled) == 0 and disabled.get("k") is None

    cache = LruTtsCache(max_entries=4, ttl_seconds=60)
    cache.put("k", TtsResult(audio=b"", mime="audio/mpeg", provider="fake", voice="v", latency_ms=1))
    assert len(cache) == 0


def test_cache_and_prefetch_defaults_from_env(monkeypatch):
    monkeypatch.setenv("TTS_PIPELINE_PREFETCH", "4")
    monkeypatch.setenv("TTS_CACHE_MAX", "7")
    monkeypatch.setenv("TTS_CACHE_TTL_SECONDS", "42.5")
    pipeline = TtsPipeline(FakeProvider())
    assert pipeline.prefetch == 4
    assert pipeline.cache.max_entries == 7
    assert pipeline.cache.ttl_seconds == 42.5


def test_pipeline_defaults_without_env():
    pipeline = TtsPipeline(FakeProvider())
    # 默认 0（串行）：单卡 GSVI 上 prefetch=2 会让首块从 4.8s 退化到 14.6s（实测，见 pipeline.py 注释）
    assert pipeline.prefetch == 0
    assert pipeline.cache.max_entries == 32
    assert pipeline.cache.ttl_seconds == 600.0


def test_pipeline_second_run_is_served_from_cache():
    text = "第一句内容。第二句内容。第三句内容。"
    provider = FakeProvider(delay=0.01)
    pipeline = TtsPipeline(provider)
    first_run = run(collect(pipeline, text))
    assert [chunk.cached for chunk in first_run] == [False, False, False]
    assert pipeline.stats()["cache_hits"] == 0
    calls = len(provider.calls)

    second_run = run(collect(pipeline, text))
    assert [chunk.cached for chunk in second_run] == [True, True, True]
    assert all(chunk.latency_ms == 0 for chunk in second_run)
    assert pipeline.stats()["cache_hits"] == 3
    assert len(provider.calls) == calls, "命中缓存时不应该再打 provider"
    assert [chunk.audio for chunk in second_run] == [chunk.audio for chunk in first_run]


def test_explicit_default_voice_shares_one_cache_entry():
    text = "第一句内容。第二句内容。"
    provider = FakeProvider(delay=0.0, voice="fake-voice")
    pipeline = TtsPipeline(provider)
    run(collect(pipeline, text))
    provider.calls.clear()
    chunks = run(collect(pipeline, text, voice="fake-voice"))
    assert all(chunk.cached for chunk in chunks)
    assert provider.calls == []


def test_pipeline_never_caches_a_failure():
    text = "第一句内容。第二句内容。"
    provider = FakeProvider(delay=0.0, fail_for=lambda t: True)
    pipeline = TtsPipeline(provider)
    with pytest.raises(TtsPipelineError):
        run(collect(pipeline, text))
    assert pipeline.cache.stats()["entries"] == 0
    assert len(provider.calls) >= 1
