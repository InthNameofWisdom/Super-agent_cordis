"""本地外呼演练（Call Rehearsal）验收脚本 —— 不需要任何电话账号。

用法（仓库根目录）：

    python scripts/verify_call_rehearsal.py                  # 默认 --tts stub，离线，CI 可跑
    python scripts/verify_call_rehearsal.py --tts gsvi       # 打真 GSVI 服务（26.10.87.97:8000）
    python scripts/verify_call_rehearsal.py --scenario A     # 只跑一个场景

三个场景：

  A 正常按键 —— 3 步话术，第 2 步等按键，模拟 "1" 走 on_dtmf["1"] 到确认步，outcome=completed；
  B 打断+超时 —— 第 1 步播放中收到按键（barge-in）：断言 interrupted_digit 有值、pipeline 被取消、
                 不留后台任务；第 2 步无人按键，重试 1 次后走 on_retry_exhausted；
  C 挂机 —— 播放中收到 hangup：outcome=hung_up，后面的步骤一步都不执行。

每次打印：首音频延迟、每步播放时长、分支走向、总时长；音频 + 事件流 + 结果落 .evidence/call/。

退出码：0 = 全部断言通过；1 = 有断言失败；2 = 环境不可用（GSVI 不可达 / 桩被禁用），没验证。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

try:  # backend/.env 里放着 TTS_* 开关；没有 dotenv 也不致命
    from dotenv import load_dotenv

    load_dotenv(BACKEND / ".env")
except Exception:  # noqa: BLE001
    pass

from plugins.voice.engine.tts import LruTtsCache, TtsError, TtsPipeline, get_tts_provider  # noqa: E402
from plugins.voice.engine.voice import (  # noqa: E402
    END_STEP,
    CallLogger,
    CallScript,
    CallStep,
    RehearsalRunner,
    SimulatedChannel,
    build_script,
    load_events,
)

EVIDENCE = ROOT / ".evidence" / "call"
MAGICS = {b"ID3": "mp3", b"RIFF": "wav", b"OggS": "ogg", b"fLaC": "flac"}

STUB_SPEED = 8.0
GSVI_SPEED = 1.0
STUB_TIMEOUT_MS = 900
GSVI_TIMEOUT_MS = 1500


def _ms(value: int | None) -> str:
    return "-" if value is None else f"{value}ms"


def magic(data: bytes) -> str:
    for prefix, kind in MAGICS.items():
        if data.startswith(prefix):
            return kind
    return "bin"


# --------------------------------------------------------------------------- 话术
def script_a(timeout_ms: int) -> CallScript:
    """场景 A：正常按键 → 确认步。"""
    return build_script(
        "A-normal",
        "greet",
        [
            CallStep(id="greet", text="您好，这里是智能外呼中心。我们想和您确认一下上门时间。"),
            CallStep(
                id="menu",
                text="按一确认明天上午。按二改为明天下午。",
                wait_for="dtmf",
                timeout_ms=timeout_ms,
                retry=1,
                on_dtmf={"1": "confirm", "2": "reschedule"},
                on_retry_exhausted="fallback",
            ),
            CallStep(id="confirm", text="好的，已经为您确认明天上午。感谢您的配合。", next=END_STEP),
            CallStep(id="reschedule", text="好的，已经改到明天下午。感谢您的配合。", next=END_STEP),
            CallStep(id="fallback", text="没有听到您的按键，稍后会有同事与您联系。", next=END_STEP),
        ],
    )


def events_a() -> list[tuple]:
    """菜单那一步开始 200ms 后按下 1 —— step: 锚点，与 TTS 速度无关，stub/gsvi 都成立。

    别用 wait 锚点：runner 每一步开头就挂看门狗（合成期间也要在线），wait 锚点会被**第一步**的
    看门狗抢走，按键就记到开场白头上了。
    """
    return [("dtmf", "1", 200, "step:menu")]


def script_b(timeout_ms: int) -> CallScript:
    """场景 B：播放中被打断 + 第 2 步无人按键 → 重试 1 次 → on_retry_exhausted。"""
    return build_script(
        "B-barge-in",
        "intro",
        [
            CallStep(
                id="intro",
                text="您好，这里是智能外呼中心。我们注意到您提交了售后工单。工程师已经完成预约。",
            ),
            CallStep(
                id="menu",
                text="按一确认时间。按二重新安排。",
                wait_for="dtmf",
                timeout_ms=timeout_ms,
                retry=1,
                on_dtmf={"1": "confirm", "2": "confirm"},
                on_retry_exhausted="wrapup",
            ),
            CallStep(id="confirm", text="好的，已为您确认。", next=END_STEP),
            CallStep(id="wrapup", text="一直没有收到您的按键，我先把这次通话结束了。", next=END_STEP),
        ],
    )


def events_b() -> list[tuple]:
    """第 1 步刚开始播 100ms 就按键（barge-in）；之后不再有任何事件（第 2 步必然超时）。"""
    return [("dtmf", "1", 100, "play")]


def script_c(timeout_ms: int) -> CallScript:
    """场景 C：合成期间就被挂断（对方连一句话都没听完）。"""
    return build_script(
        "C-hangup",
        "intro",
        [
            CallStep(id="intro", text="您好，这里是智能外呼中心。占用您一分钟时间。"),
            CallStep(
                id="menu",
                text="按一确认。",
                wait_for="dtmf",
                timeout_ms=timeout_ms,
                retry=0,
                on_dtmf={"1": "confirm"},
            ),
            CallStep(id="confirm", text="好的，已确认。", next=END_STEP),
        ],
    )


def events_c() -> list[tuple]:
    """通话第 100ms 挂机 —— 那时第一块音频还没合成出来（真机要 5~10s），只能靠看门狗发现。

    旧实现用 play 锚点，等于"等我们开始播报之后对方才挂机"，那张"9.2s 才发现"的证据就是这么来的；
    改成绝对锚点正好钉住本次修复。
    """
    return [("hangup", None, 100)]


SCENARIOS = {
    "A": (script_a, events_a, "正常按键 → 分支到确认步"),
    "B": (script_b, events_b, "播放中被打断 + 第 2 步重试耗尽"),
    "C": (script_c, events_c, "播放中被挂机"),
}


# ----------------------------------------------------------------------- 探针
class CountingProvider:
    """数真实合成了几次（证明 barge-in 之后没有继续为没人听的内容烧 GPU）。"""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.name = inner.name
        self.voice = getattr(inner, "voice", None)
        self.calls: list[str] = []

    async def synthesize(self, text, **kwargs):
        self.calls.append(text)
        return await self.inner.synthesize(text, **kwargs)

    async def health(self):
        return await self.inner.health()

    def describe(self):
        return self.inner.describe()


class ProbePipeline(TtsPipeline):
    """记住 speak() 被关闭（aclose）了几次 —— barge-in 的证据。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.closed = 0
        self.speaks = 0

    async def speak(self, text, **kwargs):
        self.speaks += 1
        inner = TtsPipeline.speak(self, text, **kwargs)
        try:
            async for chunk in inner:
                yield chunk
        finally:
            self.closed += 1
            await inner.aclose()


@dataclass
class Run:
    scenario: str
    tts: str
    call_id: str
    result: object
    channel: SimulatedChannel
    pipeline: ProbePipeline
    provider: CountingProvider
    events: list[dict] = field(default_factory=list)
    audio_paths: list[Path] = field(default_factory=list)
    alive_tasks: int = 0


# ----------------------------------------------------------------------- 落盘
def dump_evidence(run: Run) -> None:
    folder = EVIDENCE / run.call_id
    folder.mkdir(parents=True, exist_ok=True)
    for index, played in enumerate(run.channel.played):
        path = folder / f"play_{index:02d}.{magic(played.audio)}"
        path.write_bytes(played.audio)
        run.audio_paths.append(path)
    summary = folder / "result.json"
    summary.write_text(
        json.dumps(run.result.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    run.audio_paths.append(summary)
    log_file = EVIDENCE / f"{run.call_id}.jsonl"
    if log_file.exists():
        run.audio_paths.append(log_file)
        run.events = load_events(log_file)


def print_run(run: Run) -> None:
    result = run.result
    print(f"  call_id    : {run.call_id}")
    print(f"  outcome    : {result.outcome}    error={result.error}")
    print(f"  分支走向   : {' -> '.join(result.branch_path()) or '(空)'}")
    print(f"  首音频延迟 : {_ms(result.first_audio_ms)}")
    print(f"  总时长     : {result.duration_ms} ms   digits={result.digits}")
    for index, step in enumerate(result.steps):
        print(
            f"    #{index} {step.step_id:<8} 首音频 {_ms(step.first_audio_ms):>6} "
            f"播放 {step.playback_ms:>5}ms attempts={step.attempts} "
            f"digits={step.digits_collected} "
            f"打断={step.interrupted_digit or '-'}@{step.interrupted_at_ms} "
            f"-> {step.matched_next or '(顺序/结束)'}"
        )
    print(f"  合成调用   : {len(run.provider.calls)} 次   pipeline aclose={run.pipeline.closed}")
    print(f"  通道事件   : {[(e.kind, e.digit, e.at_ms) for e in run.channel.delivered]}")
    print(f"  残留任务   : {run.alive_tasks}")
    key_events = [
        record
        for record in run.events
        if record.get("event") in ("dtmf", "hangup", "silence", "timeout")
    ]
    if key_events:
        print("  关键事件   : event / during / 对方动作 at_ms / 我们发现 detected_ms")
        for record in key_events[:8]:
            print(
                f"    {record['event']:<8} during={str(record.get('during')):<10} "
                f"at_ms={record.get('at_ms')} detected_ms={record.get('detected_ms')} "
                f"digit={record.get('digit')} matched={record.get('matched')}"
            )
    for record in key_events:
        if record.get("event") == "hangup":
            print(
                f"  >> 对方在 {record.get('at_ms')}ms 挂机 → 我们 {record.get('detected_ms')}ms 发现"
                f"（阶段={record.get('during')}；本场景首音频={_ms(result.first_audio_ms)}）"
            )
            break
    if run.audio_paths:
        print(f"  证据文件   : {len(run.audio_paths)} 个（{run.audio_paths[0].parent}）")
    if run.events:
        print("  事件流前 8 行：")
        for record in run.events[:8]:
            print(f"    {json.dumps(record, ensure_ascii=False)}")


# ----------------------------------------------------------------------- 执行
async def run_scenario(
    scenario: str, tts: str, *, speed: float, timeout_ms: int
) -> Run:
    builder, events, _label = SCENARIOS[scenario]
    script = builder(timeout_ms)
    call_id = f"{scenario}-{tts}-{time.strftime('%Y%m%d-%H%M%S')}"
    provider = CountingProvider(get_tts_provider("gsvi" if tts == "gsvi" else "qwen-stub"))
    pipeline = ProbePipeline(provider, cache=LruTtsCache(), prefetch=2)
    channel = SimulatedChannel(events(), playback_speed=speed)
    logger = CallLogger(log_dir=EVIDENCE)
    runner = RehearsalRunner(pipeline, channel, logger=logger)
    result = await runner.run(script, call_id=call_id)
    await asyncio.sleep(0)
    alive = [
        task
        for task in asyncio.all_tasks()
        if task is not asyncio.current_task() and not task.done()
    ]
    run = Run(
        scenario=scenario,
        tts=tts,
        call_id=call_id,
        result=result,
        channel=channel,
        pipeline=pipeline,
        provider=provider,
        alive_tasks=len(alive),
    )
    dump_evidence(run)
    return run


def check_a(run: Run) -> list[str]:
    result = run.result
    failures: list[str] = []
    if result.outcome != "completed":
        failures.append(f"A: outcome={result.outcome}，期望 completed")
    if result.branch_path() != ["greet", "menu", "confirm"]:
        failures.append(f"A: 分支走向 {result.branch_path()}，期望 greet->menu->confirm")
    if result.digits != ["1"]:
        failures.append(f"A: digits={result.digits}，期望 ['1']")
    if result.steps and result.steps[1].attempts != 1:
        failures.append(f"A: 第 2 步 attempts={result.steps[1].attempts}，期望 1")
    if result.first_audio_ms is None or result.first_audio_ms < 0:
        failures.append("A: 没有记录到首音频延迟")
    if not any(played.audio for played in run.channel.played):
        failures.append("A: 通道没有播放任何音频")
    if run.channel.played and all(played.duration_ms <= 0 for played in run.channel.played):
        failures.append("A: 播放的音频时长估算全是 0（estimate_duration_ms 有问题）")
    return failures


def check_b(run: Run) -> list[str]:
    result = run.result
    failures: list[str] = []
    intro = result.steps[0] if result.steps else None
    if intro is None or intro.interrupted_digit != "1":
        failures.append(f"B: 第 1 步 interrupted_digit={getattr(intro, 'interrupted_digit', None)}，期望 '1'")
    if intro is None or intro.interrupted_at_ms is None:
        failures.append("B: 第 1 步没有记录 interrupted_at_ms")
    if run.pipeline.closed < 1:
        failures.append("B: barge-in 之后 pipeline 生成器没有被 aclose")
    if run.alive_tasks:
        failures.append(f"B: barge-in 之后仍有 {run.alive_tasks} 个后台任务")
    if len(result.steps) < 2:
        failures.append("B: 第 2 步没有执行")
    else:
        menu = result.steps[1]
        if menu.attempts != 2:
            failures.append(f"B: 第 2 步 attempts={menu.attempts}，期望 2（retry=1）")
        if menu.matched_next != "wrapup":
            failures.append(f"B: 第 2 步 matched_next={menu.matched_next}，期望 wrapup")
    if result.outcome != "completed":
        failures.append(f"B: outcome={result.outcome}，期望 completed")
    if result.branch_path() != ["intro", "menu", "wrapup"]:
        failures.append(f"B: 分支走向 {result.branch_path()}，期望 intro->menu->wrapup")
    return failures


def check_c(run: Run) -> list[str]:
    result = run.result
    failures: list[str] = []
    if result.outcome != "hung_up":
        failures.append(f"C: outcome={result.outcome}，期望 hung_up")
    if len(result.steps) != 1:
        failures.append(f"C: 执行了 {len(result.steps)} 步，挂机后应当只剩 1 步")
    if result.branch_path() != ["intro"]:
        failures.append(f"C: 分支走向 {result.branch_path()}，期望 ['intro']")
    if result.steps and result.steps[0].interrupted_at_ms is None:
        failures.append("C: 没有记录被打断的位置")

    hangups = [record for record in run.events if record.get("event") == "hangup"]
    if not hangups:
        failures.append("C: 事件流里没有 hangup")
    else:
        hangup = hangups[0]
        if hangup.get("at_ms") != 100:
            failures.append(f"C: hangup at_ms={hangup.get('at_ms')}，期望 100")
        detected = hangup.get("detected_ms")
        if detected is None:
            failures.append("C: hangup 没有 detected_ms（发现时刻）")
        elif detected > 300:
            failures.append(
                f"C: 对方 100ms 挂机，我们 {detected}ms 才发现（要求 < 300ms：发现延迟不该由合成速度决定）"
            )
        if run.tts == "gsvi":
            # 真机合成一块要 5~10s：100ms 的挂机只可能发生在合成期间
            if hangup.get("during") != "synthesis":
                failures.append(
                    f"C: hangup during={hangup.get('during')!r}，期望 'synthesis'（真机合成要好几秒）"
                )
            if any(record.get("event") == "step_audio_first" for record in run.events):
                failures.append("C: 挂机之前不该有首音频（有就说明是播报期才发现）")
    return failures


CHECKS = {"A": check_a, "B": check_b, "C": check_c}


async def main_async(args) -> int:
    tts = args.tts
    speed = args.speed if args.speed is not None else (STUB_SPEED if tts == "stub" else GSVI_SPEED)
    timeout_ms = (
        args.timeout_ms
        if args.timeout_ms is not None
        else (STUB_TIMEOUT_MS if tts == "stub" else GSVI_TIMEOUT_MS)
    )

    print(f"== 本地外呼演练验收（tts={tts}, playback_speed={speed}, step_timeout={timeout_ms}ms）==")
    provider = get_tts_provider("gsvi" if tts == "gsvi" else "qwen-stub")
    print(f"provider: {provider.describe()}")
    if tts == "stub":
        print("注意：qwen-stub 是静音 WAV 桩（500ms/句），只能验证编排与传输层，不能代替真机音质验收。")

    if tts == "gsvi":
        health = await provider.health()
        print(f"health: {health}")
        if not health.get("ok"):
            print("\nGSVI 不可达，本次验收未执行（不是断言失败）：")
            print("  1) 确认服务 http://26.10.87.97:8000 正常，且 backend/.env 的 TTS_GSVI_BASE_URL 正确；")
            print("  2) 想先验编排逻辑，改用：python scripts/verify_call_rehearsal.py --tts stub")
            return 2

    wanted = [args.scenario] if args.scenario else ["A", "B", "C"]
    failures: list[str] = []
    runs: list[Run] = []
    try:
        for scenario in wanted:
            label = SCENARIOS[scenario][2]
            print(f"\n== 场景 {scenario}：{label} ==")
            print(f"话术: {json.dumps(SCENARIOS[scenario][0](timeout_ms).describe(), ensure_ascii=False)}")
            run = await run_scenario(scenario, tts, speed=speed, timeout_ms=timeout_ms)
            runs.append(run)
            print_run(run)
            found = CHECKS[scenario](run)
            failures.extend(found)
            print(f"  => {'PASS' if not found else 'FAIL'}")
    except TtsError as exc:
        print(f"\nTTS 合成失败，本次验收未完成（不是断言失败）：{exc.message}")
        print(f"  provider={getattr(exc, 'base_url', None) or tts} raw={getattr(exc, 'raw', None)!r}")
        print("  离线自检请用：python scripts/verify_call_rehearsal.py --tts stub")
        return 2
    except Exception as exc:  # noqa: BLE001 - 验收脚本不许抛栈
        print(f"\n验收脚本异常终止：{type(exc).__name__}: {exc}")
        return 2

    print("\n== 汇总 ==")
    for run in runs:
        result = run.result
        print(
            f"  {run.scenario}: outcome={result.outcome:<9} 首音频={result.first_audio_ms}ms "
            f"总时长={result.duration_ms}ms 分支={result.branch_path()}"
        )
    if failures:
        print(f"\nFAIL（{len(failures)} 项）:")
        for item in failures:
            print(f" - {item}")
        return 1
    print("\nPASS：三个场景的分支、打断、挂机、事件流全部符合断言")
    print(f"证据目录：{EVIDENCE}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="本地外呼演练验收（无需电话账号）")
    parser.add_argument("--tts", choices=("stub", "gsvi"), default="stub", help="stub=qwen-stub 离线；gsvi=真机")
    parser.add_argument("--scenario", choices=("A", "B", "C"), default=None, help="只跑一个场景")
    parser.add_argument("--speed", type=float, default=None, help="播放加速倍数（默认 stub=8.0, gsvi=1.0）")
    parser.add_argument("--timeout-ms", type=int, default=None, help="等按键超时（虚拟毫秒）")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
