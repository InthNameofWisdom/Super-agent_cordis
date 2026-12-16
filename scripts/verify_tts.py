"""Real-machine acceptance for the TTS layer: three lengths against the live GSVI service.

Run from anywhere:  python scripts/verify_tts.py

Prints provider/voice/latency_ms/bytes/mime per synthesis, writes every audio file to
.evidence/tts/, reports p50/p90, and compares the stub through the *same* interface so the
stub cannot quietly differ from the real provider. Exit code 0 only if every assertion holds.

Only /v1/audio/speech and /version are ever touched — never the destructive GSVI endpoints
(/shutdown, /delete_model/{version}, /install_model, /upload).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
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

from plugins.voice.engine.tts import TtsError, get_tts_provider, list_providers  # noqa: E402

EVIDENCE = ROOT / ".evidence" / "tts"
MIN_BYTES = 4000
MAGICS = {b"ID3": "mp3", b"RIFF": "wav", b"OggS": "ogg", b"fLaC": "flac"}
TIMEOUT = float(os.getenv("TTS_VERIFY_TIMEOUT", "240"))

TEXTS = [
    ("short", "您好，我是一段外呼测试语音。"),
    ("medium", "您好，这里是智能外呼中心，本次来电是想确认您上周提交的售后工单是否已经处理完成，如需人工协助请按九。"),
    (
        "long",
        "您好，这里是智能外呼中心。我们注意到您在三天前提交了一份关于净水器滤芯更换的售后工单，"
        "系统显示工程师已经完成预约上门，但是这个时间段与您填写的可接受时间存在冲突。"
        "为了避免您白等一趟，我们特意来电与您重新确认上门时间：您可以按一选择明天上午，"
        "按二选择明天下午，按三选择本周末，也可以直接按九转接人工客服，我们的同事会为您重新排程。"
        "本次通话全程录音，如不希望继续接听，请按八退订。感谢您的理解与配合。",
    ),
]


def magic(path_bytes: bytes) -> str | None:
    for prefix, kind in MAGICS.items():
        if path_bytes.startswith(prefix):
            return kind
    return None


def percentile(values: list[int], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return float(ordered[0])
    index = (len(ordered) - 1) * q
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


async def main() -> int:
    failures: list[str] = []
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    print("== 目录 ==")
    print(json.dumps(list_providers(), ensure_ascii=False, indent=1))

    provider = get_tts_provider("gsvi")
    print(f"\n== 提供方 ==\n{json.dumps(provider.describe(), ensure_ascii=False)}")

    health = await provider.health()
    print(f"health: {json.dumps(health, ensure_ascii=False)}")
    if not health.get("ok"):
        failures.append(f"GSVI /version 不可达：{health.get('error')}")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    rows: list[dict] = []
    latencies: list[int] = []
    print("\n== GSVI 真实合成 ==")
    for label, text in TEXTS:
        try:
            result = await provider.synthesize(text, timeout=TIMEOUT)
        except TtsError as exc:
            failures.append(f"{label}: TtsError {exc.message} (raw={exc.raw!r})")
            print(f"{label:6s} FAILED: {exc.message}")
            continue
        kind = magic(result.audio) or "unknown"
        suffix = kind if kind in ("mp3", "wav", "ogg", "flac") else "bin"
        path = EVIDENCE / f"{stamp}_{label}_{result.provider}_{len(result.audio)}.{suffix}"
        path.write_bytes(result.audio)
        rows.append(
            {
                "label": label,
                "chars": len(text),
                "provider": result.provider,
                "voice": result.voice,
                "latency_ms": result.latency_ms,
                "bytes": len(result.audio),
                "mime": result.mime,
                "magic": kind,
                "file": str(path),
            }
        )
        latencies.append(result.latency_ms)
        print(
            f"{label:6s} chars={len(text):3d} provider={result.provider} voice={result.voice} "
            f"latency_ms={result.latency_ms} bytes={len(result.audio)} mime={result.mime} magic={kind}"
        )
        print(f"       -> {path}")
        if not result.mime.startswith("audio/"):
            failures.append(f"{label}: mime 不是音频：{result.mime!r}")
        if len(result.audio) <= MIN_BYTES:
            failures.append(f"{label}: 音频过小 {len(result.audio)} <= {MIN_BYTES}")
        if kind == "unknown":
            failures.append(f"{label}: 音频魔数非法，前 4 字节 {result.audio[:4]!r}")
        if not isinstance(result.latency_ms, int) or result.latency_ms <= 0:
            failures.append(f"{label}: latency_ms 缺失/非正：{result.latency_ms!r}")
        if result.voice is None:
            failures.append(f"{label}: voice 为空")

    p50 = percentile(latencies, 0.5)
    p90 = percentile(latencies, 0.9)
    print("\n== 延迟（GSVI 真实服务）==")
    print(f"samples={latencies} p50={p50:.0f}ms p90={p90:.0f}ms min={min(latencies, default=0)}ms max={max(latencies, default=0)}ms")

    # The stub through the SAME interface: proof that the abstraction is one shape, not two.
    print("\n== qwen-stub 对比（同一接口）==")
    previous = os.environ.get("TTS_PROVIDER")
    os.environ["TTS_PROVIDER"] = "qwen-stub"
    try:
        stub = get_tts_provider()
        print(f"describe: {json.dumps(stub.describe(), ensure_ascii=False)}")
        stub_result = await stub.synthesize(TEXTS[0][1])
    finally:
        if previous is None:
            os.environ.pop("TTS_PROVIDER", None)
        else:
            os.environ["TTS_PROVIDER"] = previous
    stub_kind = magic(stub_result.audio)
    stub_path = EVIDENCE / f"{stamp}_stub_{stub_result.provider}_{len(stub_result.audio)}.wav"
    stub_path.write_bytes(stub_result.audio)
    print(
        f"stub   provider={stub_result.provider} voice={stub_result.voice} "
        f"latency_ms={stub_result.latency_ms} bytes={len(stub_result.audio)} "
        f"mime={stub_result.mime} magic={stub_kind}"
    )
    print(f"       -> {stub_path}")
    if stub_result.provider != "qwen-stub" or stub_result.mime != "audio/wav" or stub_kind != "wav":
        failures.append(f"桩未按同一接口返回可播放 WAV：{stub_result.provider}/{stub_result.mime}/{stub_kind}")
    if stub.describe().get("stub") is not True:
        failures.append("桩的 describe() 没有声明 stub=true")

    print("\n== 证据文件 ==")
    for row in rows:
        print(row["file"])
    print(str(stub_path))

    if failures:
        print(f"\nFAIL（{len(failures)} 项）:")
        for item in failures:
            print(f" - {item}")
        return 1
    print("\nPASS：三次真实合成 + 桩对比全部满足断言")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
