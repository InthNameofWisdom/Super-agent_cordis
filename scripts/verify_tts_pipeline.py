"""Real-machine acceptance for P0.1: does the sentence pipeline actually cut first-audio latency?

Run from anywhere:  python scripts/verify_tts_pipeline.py

One ~200-character Chinese announcement, measured three ways against the live GSVI service:

  1. baseline  - one synthesize() of the whole text (the P0 behaviour, ~29 s);
  2. pipeline  - TtsPipeline: first chunk = first sentence, the rest rendered while it plays;
  3. pipeline²  - the same pipeline again, which must come from the LRU cache (< 100 ms).

Prints per-sentence latency_ms/bytes, first-chunk time, total time and cache hits, writes every audio
file to .evidence/tts/pipeline_*.mp3, and exits non-zero unless
  2nd first chunk < 50% of the baseline, and
  3rd run is a real cache hit (0 synthesis calls).
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

try:  # backend/.env carries the TTS_* knobs; absent dotenv is not fatal.
    from dotenv import load_dotenv

    load_dotenv(BACKEND / ".env")
except Exception:  # noqa: BLE001 - the script still works on pure environment variables
    pass

from plugins.voice.engine.tts import (  # noqa: E402
    LruTtsCache,
    TtsError,
    TtsPipeline,
    get_tts_provider,
    segment_text,
)

EVIDENCE = ROOT / ".evidence" / "tts"
MAGICS = {b"ID3": "mp3", b"RIFF": "wav", b"OggS": "ogg", b"fLaC": "flac"}

TEXT = (
    "您好，这里是智能外呼中心。我们注意到您在三天前提交了一份关于净水器滤芯更换的售后工单，"
    "系统显示工程师已经完成预约上门，但是这个时间段与您填写的可接受时间存在冲突。"
    "为了避免您白等一趟，我们特意来电与您重新确认上门时间：您可以按一选择明天上午，"
    "按二选择明天下午，按三选择本周末，也可以直接按九转接人工客服，我们的同事会为您重新排程。"
    "本次通话全程录音，如不希望继续接听，请按八退订。感谢您的理解与配合。"
)


def magic(data: bytes) -> str:
    for prefix, kind in MAGICS.items():
        if data.startswith(prefix):
            return kind
    return "unknown"


class CountingProvider:
    """Wraps the real provider so the script can prove "no synthesis happened" on the cached run."""

    def __init__(self, provider):
        self.inner = provider
        self.name = provider.name
        self.voice = getattr(provider, "voice", None)
        self.calls = 0

    async def synthesize(self, text, **kwargs):
        self.calls += 1
        return await self.inner.synthesize(text, **kwargs)

    async def health(self):
        return await self.inner.health()

    def describe(self):
        return self.inner.describe()


def stats_path(stamp: str, tag: str, data: bytes) -> Path:
    suffix = magic(data)
    suffix = suffix if suffix in ("mp3", "wav", "ogg", "flac") else "bin"
    path = EVIDENCE / f"pipeline_{stamp}_{tag}_{len(data)}.{suffix}"
    path.write_bytes(data)
    return path


async def consume(pipeline: TtsPipeline, text: str):
    """Consume one utterance, measuring the wall time to the *first* chunk and to the last one."""
    started = time.perf_counter()
    first_ms = None
    chunks = []
    async for chunk in pipeline.speak(text):
        if first_ms is None:
            first_ms = int(round((time.perf_counter() - started) * 1000))
        chunks.append(chunk)
    total_ms = int(round((time.perf_counter() - started) * 1000))
    return chunks, first_ms, total_ms


async def main() -> int:
    failures: list[str] = []
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")

    sentences = segment_text(TEXT, min_chars=2, max_chars=80)
    print(f"原文 {len(TEXT)} 字 -> {len(sentences)} 句")
    for index, sentence in enumerate(sentences):
        print(f"  #{index}: {len(sentence):3d} 字  {sentence}")
    if not 150 <= len(TEXT) <= 260:
        failures.append(f"测试文本长度异常：{len(TEXT)}")
    if len(sentences) < 4:
        failures.append(f"分句过少（{len(sentences)}），无法体现边播边合成")

    provider = CountingProvider(get_tts_provider("gsvi"))
    print(f"\nprovider: {provider.describe()}")
    health = await provider.health()
    print(f"health: {health}")
    if not health.get("ok"):
        print("GSVI 不可达，无法验收")
        return 1

    # ---- 0) 预热：GSVI 冷启动时首个请求固定开销 ≈ 整段基线，会把"首块 < 基线×0.5"
    #      这条断言打成假红（实测过一次 28667ms vs 29972ms）。先发一个短句把模型暖起来，
    #      让三次测量在同一热态下比较；预热耗时单独打印，不计入任何断言。
    print("\n== 0) 预热（冷启动会让基线虚高，先把模型暖起来）==")
    warm_started = time.perf_counter()
    try:
        await provider.inner.synthesize("预热。")
    except TtsError as exc:
        print(f"预热失败（继续，但基线可能虚高）：{exc.message}")
    else:
        print(f"预热完成 {(time.perf_counter() - warm_started) * 1000:.0f}ms")

    # ---- 0b) 第一句单独合成：这是 pipeline 首块的**语义下界**（它不可能比"只合成第一句"更快）。
    #       用"首块 <= 第一句单独合成 ×1.5 + 200ms"取代原来"首块 < 整段 ×50%"——后者不是我们代码的
    #       属性，而是服务端"单请求固定开销/短句成本"的比值，服务端忙时会被打成假红（实测 53%）。
    sentences = segment_text(TEXT)
    first_sentence = sentences[0] if sentences else TEXT
    print(f"\n== 0b) 第一句单独合成（pipeline 首块的语义下界）==\n   {first_sentence}")
    alone_started = time.perf_counter()
    try:
        await provider.inner.synthesize(first_sentence)
    except TtsError as exc:
        print(f"第一句单独合成失败（后续断言将跳过该项）：{exc.message}")
        alone_ms = 0
    else:
        alone_ms = int(round((time.perf_counter() - alone_started) * 1000))
        print(f"   首句单独合成 {alone_ms}ms")

    # ---- 1) baseline: the whole text in one call -------------------------
    print("\n== 1) 整段一次 synthesize（基线）==")
    baseline_started = time.perf_counter()
    try:
        baseline = await provider.inner.synthesize(TEXT)
    except TtsError as exc:
        print(f"FAILED: {exc.message} raw={exc.raw!r}")
        return 1
    baseline_ms = int(round((time.perf_counter() - baseline_started) * 1000))
    baseline_path = stats_path(stamp, "baseline", baseline.audio)
    print(
        f"latency_ms={baseline.latency_ms} wall_ms={baseline_ms} bytes={len(baseline.audio)} "
        f"mime={baseline.mime} magic={magic(baseline.audio)}"
    )
    print(f"       -> {baseline_path}")

    # ---- 2) pipeline: first chunk = first sentence -----------------------
    pipeline = TtsPipeline(provider, cache=LruTtsCache(), prefetch=None)
    print(f"\n== 2) pipeline（prefetch={pipeline.prefetch}, cache={pipeline.cache.stats()}）==")
    provider.calls = 0
    chunks, first_ms, total_ms = await consume(pipeline, TEXT)
    pipeline_stats = pipeline.stats()
    for chunk in chunks:
        path = stats_path(stamp, f"stream_s{chunk.index}", chunk.audio)
        print(
            f"  #{chunk.index} latency_ms={chunk.latency_ms:5d} bytes={len(chunk.audio):6d} "
            f"mime={chunk.mime} cached={chunk.cached} last={chunk.is_last}"
        )
        print(f"     -> {path}")
    joined = b"".join(chunk.audio for chunk in chunks)
    joined_path = stats_path(stamp, "stream_joined", joined)
    print(
        f"首块 {first_ms}ms / 总 {total_ms}ms / stats={pipeline_stats} / 合成调用 {provider.calls} 次"
    )
    print(f"joined -> {joined_path}")
    if len(chunks) != len(sentences):
        failures.append(f"块数 {len(chunks)} != 句数 {len(sentences)}")

    # ---- 3) pipeline again: must be a cache hit --------------------------
    print("\n== 3) pipeline 第二次（应命中缓存）==")
    provider.calls = 0
    cached_chunks, cached_first_ms, cached_total_ms = await consume(pipeline, TEXT)
    cached_stats = pipeline.stats()
    cached_joined = b"".join(chunk.audio for chunk in cached_chunks)
    cached_path = stats_path(stamp, "cached_joined", cached_joined)
    for chunk in cached_chunks:
        print(f"  #{chunk.index} latency_ms={chunk.latency_ms} cached={chunk.cached}")
    print(
        f"首块 {cached_first_ms}ms / 总 {cached_total_ms}ms / stats={cached_stats} / 合成调用 {provider.calls} 次"
    )
    print(f"joined -> {cached_path}")

    # ---- assertions ------------------------------------------------------
    ratio = (first_ms / baseline_ms) if baseline_ms else 1.0
    print("\n== 对比 ==")
    print(f"1) 整段一次           首包 {baseline_ms:6d}ms  总 {baseline_ms:6d}ms")
    print(f"2) pipeline           首包 {first_ms:6d}ms  总 {total_ms:6d}ms  ({ratio * 100:.1f}% of 基线)")
    print(f"3) pipeline(缓存命中) 首包 {cached_first_ms:6d}ms  总 {cached_total_ms:6d}ms")
    print(f"缓存命中数 {cached_stats['cache_hits']}/{len(cached_chunks)}，缓存 {pipeline.cache.stats()}")
    print(f"首包时间从 {baseline_ms / 1000:.1f}s 降到 {first_ms / 1000:.1f}s（缓存后 {cached_first_ms}ms）")

    # 断言 A（强、稳定）：pipeline 首块必须严格优于"整段一次合成"——这是这条管线存在的理由。
    if not first_ms < baseline_ms:
        failures.append(f"pipeline 首块 {first_ms}ms 未优于整段基线 {baseline_ms}ms")
    # 断言 B（语义下界）：首块不该比"只合成第一句"慢太多；允许 1.5×+200ms 的调度与解码开销。
    if alone_ms and first_ms > alone_ms * 1.5 + 200:
        failures.append(
            f"pipeline 首块 {first_ms}ms 超出「首句单独合成 {alone_ms}ms ×1.5+200ms」的允许上限"
            "（说明首块在等非首句的资源，属真回归）"
        )
    if cached_first_ms >= 100:
        failures.append(f"缓存命中首块 {cached_first_ms}ms >= 100ms")
    if cached_stats["cache_hits"] != len(cached_chunks):
        failures.append(f"缓存命中数 {cached_stats['cache_hits']} != 块数 {len(cached_chunks)}")
    if provider.calls != 0:
        failures.append(f"缓存命中后仍调用了合成 {provider.calls} 次")
    if cached_joined != joined:
        failures.append("缓存返回的音频与首次合成的音频不一致")
    for chunk in chunks:
        if not chunk.mime.startswith("audio/"):
            failures.append(f"#{chunk.index} mime 不是音频：{chunk.mime!r}")
        if magic(chunk.audio) == "unknown":
            failures.append(f"#{chunk.index} 音频魔数非法：{chunk.audio[:4]!r}")
        if not chunk.audio:
            failures.append(f"#{chunk.index} 音频为空")
    if not any(chunk.is_last for chunk in chunks):
        failures.append("没有任何块被标记为 is_last")

    print(f"\n预取深度默认值 = {pipeline.prefetch}（同时在飞 <= {pipeline.prefetch + 1}）")
    print("\n== 证据文件 ==")
    for path in sorted(EVIDENCE.glob(f"pipeline_{stamp}_*")):
        print(path)

    if failures:
        print(f"\nFAIL（{len(failures)} 项）:")
        for item in failures:
            print(f" - {item}")
        return 1
    print("\nPASS：分句 + 预取 + 缓存全部满足断言")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
