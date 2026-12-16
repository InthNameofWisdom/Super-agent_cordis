"""本地外呼演练（P1）测试：话术校验、时长估算、分支/重试/超时/挂机、barge-in 取消、事件流。

不联网：httpx.AsyncClient 没有注入 httpx.MockTransport 就直接 AssertionError（与 tests/test_tts*.py
同一条守卫）；TTS 一律用可控延迟的假 provider / 假 pipeline，通道用 SimulatedChannel（加速播放），
所以整份文件没有一处真等好几秒。
"""

from __future__ import annotations

import asyncio
import io
import time
import wave
from pathlib import Path

import httpx
import pytest

from plugins.voice.engine.tts import LruTtsCache, SpeechChunk, TtsError, TtsPipeline, TtsProvider, TtsResult
from plugins.voice.engine.voice import (
    CallLogger,
    CallScript,
    CallScriptError,
    CallStep,
    END_STEP,
    PlaybackInterrupted,
    RehearsalRunner,
    SimulatedChannel,
    build_script,
    estimate_duration_ms,
    load_events,
)

RATE = 16_000


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def no_real_client(monkeypatch):
    """硬证明：本模块不访问网络。"""
    original = httpx.AsyncClient.__init__

    def guarded(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            raise AssertionError("测试不得访问网络：必须注入 httpx.MockTransport")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", guarded)


@pytest.fixture()
def log_dir():
    """JSONL 落在 tests/ 下（沙箱里 mkdtemp 建的目录写不进去），测试结束把这些临时文件删掉。

    pytest 的 tmp_path 在这里也用不了：AppData/Local/Temp 下的目录不允许列举。
    """
    base = Path(__file__).resolve().parent
    before = set(base.glob("_call-*.jsonl"))
    yield base
    for path in set(base.glob("_call-*.jsonl")) - before:
        path.unlink(missing_ok=True)


def wav_bytes(ms: int, rate: int = RATE) -> bytes:
    frames = int(rate * ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00" * (frames * 2))
    return buffer.getvalue()


class FakeProvider(TtsProvider):
    """按需延迟/失败的假 provider（可以在合成中途被 cancel，用来证明 barge-in 真的取消了在飞任务）。"""

    name = "fake-rehearsal"

    def __init__(self, *, delay: float = 0.0, tail_delay: float | None = None, ms: int = 20, fail_for=None) -> None:
        self.delay = delay
        #: 第一句之后每句都更慢 —— 用来保证"被打断时后面几句确实还在飞"（否则同延时的任务会一起完成）
        self.tail_delay = tail_delay
        self.audio = wav_bytes(ms)
        self.fail_for = fail_for
        self.voice = "fake-voice"
        self.calls: list[str] = []
        self.cancelled = 0

    async def synthesize(self, text, *, voice=None, speed=1.0, fmt="mp3", timeout=120):
        index = len(self.calls)
        self.calls.append(text)
        delay = self.delay if (index == 0 or self.tail_delay is None) else self.tail_delay
        try:
            if delay:
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.fail_for is not None and self.fail_for(text):
            raise TtsError("假 provider 故意失败：" + text[:6])
        return TtsResult(
            audio=self.audio,
            mime="audio/wav",
            provider=self.name,
            voice=voice or self.voice,
            latency_ms=1,
        )

    async def health(self):
        return {"ok": True, "stub": True, "provider": self.name}

    def describe(self):
        return {"provider": self.name, "stub": True}


class StubPipeline:
    """确定性假 pipeline：立刻吐出 n 块，可选在吐块中途抛错。记录 aclose 次数。"""

    def __init__(self, *, chunks: int = 1, ms: int = 20, delay: float = 0.0, fail_after=None):
        self.chunks = chunks
        self.audio = wav_bytes(ms)
        self.delay = delay
        self.fail_after = fail_after
        self.texts: list[str] = []
        self.closed = 0
        self.opened = 0

    async def speak(self, text, *, voice=None, speed=1.0):
        self.texts.append(text)
        self.opened += 1
        try:
            for index in range(self.chunks):
                if self.delay:
                    await asyncio.sleep(self.delay)
                if self.fail_after is not None and index == self.fail_after:
                    raise TtsError(f"第 {index + 1} 句合成失败（假）")
                yield SpeechChunk(
                    index=index,
                    text=f"{text}#{index}",
                    audio=self.audio,
                    mime="audio/wav",
                    latency_ms=0,
                    is_last=index == self.chunks - 1,
                )
        finally:
            self.closed += 1


class ProbePipeline(TtsPipeline):
    """真 pipeline + 计数：用来证明 barge-in 时 aclose 真的被调用（并连带取消在飞任务）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.closed = 0

    async def speak(self, text, **kwargs):
        inner = TtsPipeline.speak(self, text, **kwargs)
        try:
            async for chunk in inner:
                yield chunk
        finally:
            self.closed += 1
            await inner.aclose()


def three_step_script(*, retry: int = 1, timeout_ms: int = 40) -> "CallScript":
    return build_script(
        "rehearsal-demo",
        "greet",
        [
            CallStep(id="greet", text="您好，这里是智能外呼中心。"),
            CallStep(
                id="menu",
                text="按一确认上门，按二改期。",
                wait_for="dtmf",
                timeout_ms=timeout_ms,
                retry=retry,
                on_dtmf={"1": "confirm", "2": "reschedule"},
                on_retry_exhausted="fallback",
            ),
            CallStep(id="confirm", text="好的，已为您确认。", next=END_STEP),
            CallStep(id="reschedule", text="好的，为您改期。", next=END_STEP),
            CallStep(id="fallback", text="没有听到您的按键，再见。", next=END_STEP),
        ],
    )


def menu_first_script(*, retry: int = 1, timeout_ms: int = 40) -> "CallScript":
    """从"等按键"那一步开始的话术。

    为什么要这个：runner 每步开头就挂看门狗（合成期间也要在线），所以"wait" 锚点的预设事件会被
    **第一个**步骤的看门狗抢走。想测某一步的事件，就让那一步当入口。
    """
    return build_script(
        "rehearsal-menu",
        "menu",
        [
            CallStep(
                id="menu",
                text="按一确认上门，按二改期。",
                wait_for="dtmf",
                timeout_ms=timeout_ms,
                retry=retry,
                on_dtmf={"1": "confirm", "2": "reschedule"},
                on_retry_exhausted="fallback",
            ),
            CallStep(id="confirm", text="好的，已为您确认。", next=END_STEP),
            CallStep(id="reschedule", text="好的，为您改期。", next=END_STEP),
            CallStep(id="fallback", text="没有听到您的按键，再见。", next=END_STEP),
        ],
    )


def long_intro_script() -> "CallScript":
    """一句"要合成很久"的开场 + 一个等按键的菜单：用来测合成期间的事件。"""
    return build_script(
        "rehearsal-slow-intro",
        "intro",
        [
            CallStep(
                id="intro",
                text="您好，这里是智能外呼中心。我们注意到您提交了售后工单。",
            ),
            CallStep(
                id="menu",
                text="按一确认时间。",
                wait_for="dtmf",
                timeout_ms=40,
                retry=1,
                on_dtmf={"1": "confirm"},
                on_retry_exhausted="fallback",
            ),
            CallStep(id="confirm", text="好的，已确认。", next=END_STEP),
            CallStep(id="fallback", text="没有听到您的按键。", next=END_STEP),
        ],
    )


# ---------------------------------------------------------------- 话术校验
def test_validate_accepts_good_script():
    script = three_step_script()
    assert script.validate() is script
    assert sorted(script.by_id()) == ["confirm", "fallback", "greet", "menu", "reschedule"]
    assert script.describe()["start_id"] == "greet"


def test_validate_rejects_unknown_start_id():
    with pytest.raises(CallScriptError) as excinfo:
        build_script("s", "nope", [CallStep(id="a", text="你好。")])
    message = str(excinfo.value)
    assert "start_id='nope'" in message
    assert "不存在于 steps" in message


def test_validate_rejects_dangling_dtmf_target_with_position():
    with pytest.raises(CallScriptError) as excinfo:
        build_script(
            "s",
            "menu",
            [
                CallStep(id="menu", text="按一确认。", wait_for="dtmf", on_dtmf={"1": "ghost"}),
            ],
        )
    error = excinfo.value
    assert error.step_id == "menu"
    assert error.field == "on_dtmf"
    assert error.target == "ghost"
    assert "steps[0](id='menu').on_dtmf['1'] -> 'ghost'" in str(error)


def test_validate_rejects_multi_char_dtmf_key():
    with pytest.raises(CallScriptError) as excinfo:
        build_script(
            "s",
            "menu",
            [CallStep(id="menu", text="按十二。", wait_for="dtmf", on_dtmf={"12": "menu"})],
        )
    assert "必须是单个字符" in str(excinfo.value)


@pytest.mark.parametrize("field_name", ["on_timeout", "on_retry_exhausted"])
def test_validate_rejects_dangling_branch(field_name):
    step = CallStep(
        id="menu",
        text="按一确认。",
        wait_for="dtmf",
        on_dtmf={"1": "menu"},
        **{field_name: "ghost"},
    )
    with pytest.raises(CallScriptError) as excinfo:
        build_script("s", "menu", [step])
    assert field_name in str(excinfo.value)
    assert getattr(excinfo.value, "field") == field_name


def test_validate_rejects_duplicate_step_id():
    with pytest.raises(CallScriptError) as excinfo:
        build_script("s", "a", [CallStep(id="a", text="一。"), CallStep(id="a", text="二。")])
    assert "重复" in str(excinfo.value)


@pytest.mark.parametrize(
    "step, fragment",
    [
        (CallStep(id="a", text="你好。", timeout_ms=0), "timeout_ms"),
        (CallStep(id="a", text="你好。", timeout_ms=-5), "timeout_ms"),
        (CallStep(id="a", text="你好。", retry=-1), "retry"),
        (CallStep(id="a", text="   "), "text"),
        (CallStep(id="a", text="你好。", wait_for="voice"), "wait_for"),
    ],
)
def test_validate_rejects_bad_step_fields(step, fragment):
    with pytest.raises(CallScriptError) as excinfo:
        build_script("s", "a", [step])
    assert fragment in str(excinfo.value)


def test_validate_rejects_empty_script():
    with pytest.raises(CallScriptError) as excinfo:
        build_script("s", "a", [])
    assert "没有任何 step" in str(excinfo.value)


def test_from_dict_builds_and_validates():
    script = CallScript.from_dict(
        {
            "id": "d",
            "start_id": "a",
            "steps": [
                {"id": "a", "text": "你好。"},
                {"id": "b", "text": "按一。", "wait_for": "dtmf", "on_dtmf": {"1": "a"}},
            ],
        }
    )
    assert script.by_id()["b"].on_dtmf == {"1": "a"}


# ------------------------------------------------------------ 时长估算
def test_estimate_mp3_uses_128kbps():
    audio = b"\xff\xfb" + b"\x00" * 3198  # 3200 bytes @ 16 bytes/ms
    assert estimate_duration_ms(audio, "audio/mpeg") == 200


def test_estimate_wav_reads_real_frames():
    assert estimate_duration_ms(wav_bytes(250), "audio/wav") == 250
    assert estimate_duration_ms(wav_bytes(1000), "audio/wav") == 1000


def test_estimate_wav_detected_by_magic_even_with_mp3_mime():
    assert estimate_duration_ms(wav_bytes(50), "audio/mpeg") == 50


def test_estimate_empty_and_broken():
    assert estimate_duration_ms(b"", "audio/mpeg") == 0
    assert estimate_duration_ms(b"RIFF" + b"\x00" * 128, "audio/wav") == 8  # 头部坏掉→按字节兜底


def test_estimate_unknown_mime_falls_back_to_bytes():
    assert estimate_duration_ms(b"x" * 1600, "application/octet-stream") == 100


# ---------------------------------------------------------------- 通道
def test_play_waits_for_scaled_duration():
    channel = SimulatedChannel(playback_speed=50.0)
    started = time.perf_counter()
    run(channel.play(wav_bytes(500), "audio/wav"))
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert elapsed_ms >= 8, elapsed_ms
    assert elapsed_ms < 200, elapsed_ms
    assert channel.played[0].duration_ms == 500
    assert channel.played[0].complete


def test_play_is_interrupted_by_play_anchored_dtmf():
    channel = SimulatedChannel([("dtmf", "1", 50, "play")], playback_speed=4.0)
    started = time.perf_counter()
    with pytest.raises(PlaybackInterrupted) as excinfo:
        run(channel.play(wav_bytes(400), "audio/wav"))
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert excinfo.value.digit == "1"
    assert excinfo.value.kind == "dtmf"
    assert 5 <= excinfo.value.played_ms <= 150
    assert elapsed_ms < 300, elapsed_ms
    assert channel.played[-1].complete is False


def test_wait_event_returns_scripted_dtmf_then_timeout():
    async def main():
        channel = SimulatedChannel([("dtmf", "7", 20)], playback_speed=50.0)
        first = await channel.wait_event(500)
        second = await channel.wait_event(30)
        return first, second

    first, second = run(main())
    assert first.kind == "dtmf"
    assert first.digit == "7"
    assert second.kind == "timeout"


def test_wait_event_returns_hangup_and_silence():
    async def main():
        channel = SimulatedChannel(
            [("silence", None, None), ("hangup", None, 5)], playback_speed=50.0
        )
        silence = await channel.wait_event(200)
        hangup = await channel.wait_event(200)
        return silence, hangup

    silence, hangup = run(main())
    assert silence.kind == "silence"
    assert hangup.kind == "hangup"


def test_subscribe_sees_delivered_events():
    events = []
    async def main():
        channel = SimulatedChannel([("dtmf", "3", None)], playback_speed=50.0)
        channel.subscribe(events.append)
        await channel.wait_event(100)
    run(main())
    assert [event.digit for event in events] == ["3"]


def test_channel_rejects_bad_speed_and_bad_script():
    with pytest.raises(ValueError):
        SimulatedChannel(playback_speed=0)
    with pytest.raises(ValueError):
        SimulatedChannel([("dtmf", "12", 10)])
    with pytest.raises(ValueError):
        SimulatedChannel([("nonsense", None, 10)])


# ---------------------------------------------------------------- 编排
def test_normal_branch_uses_listen_window():
    """经典路径：播完之后才等到按键（不是打断）。"""

    async def main():
        pipeline = StubPipeline(ms=20)
        # 音频 20ms @1.0 倍速 → 播放结束 ~20ms；按键 60ms 才来 → 落在播完后的等待窗口里
        channel = SimulatedChannel([("dtmf", "1", 60, "wait")], playback_speed=1.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(menu_first_script())
        return result, logger

    result, logger = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "confirm"]
    assert result.digits == ["1"]
    menu = result.steps[0]
    assert menu.digits_collected == ["1"]
    assert menu.matched_next == "confirm"
    assert menu.attempts == 1
    assert menu.first_audio_ms is not None
    assert menu.playback_ms == 20
    assert menu.interrupted_digit is None, "播完之后等到的按键不算 barge-in"
    dtmf_events = [e for e in logger.events if e["event"] == "dtmf"]
    assert dtmf_events[0]["during"] == "listen"
    assert dtmf_events[0]["matched"] == "confirm"
    assert result.error is None


def test_three_step_chain_still_follows_declaration_order():
    async def main():
        pipeline = StubPipeline()
        channel = SimulatedChannel([], playback_speed=200.0)
        return await RehearsalRunner(pipeline, channel).run(
            build_script(
                "chain",
                "greet",
                [
                    CallStep(id="greet", text="您好。"),
                    CallStep(id="menu", text="按一确认。"),  # wait_for=none → 顺序往下
                    CallStep(id="bye", text="再见。", next=END_STEP),
                ],
            )
        )

    result = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["greet", "menu", "bye"]


def test_unmatched_digit_replays_then_matches():
    async def main():
        pipeline = StubPipeline()
        channel = SimulatedChannel(
            [("dtmf", "9", None), ("dtmf", "1", None)], playback_speed=200.0
        )
        return await RehearsalRunner(pipeline, channel).run(menu_first_script(retry=1))

    result = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "confirm"]
    menu = result.steps[0]
    assert menu.attempts == 2
    assert menu.digits_collected == ["9", "1"]
    assert result.digits == ["9", "1"]


def test_retry_exhausted_jumps_to_branch():
    async def main():
        pipeline = StubPipeline()
        channel = SimulatedChannel([("dtmf", "9", None)], playback_speed=200.0)
        return await RehearsalRunner(pipeline, channel).run(menu_first_script(retry=1))

    result = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "fallback"]
    menu = result.steps[0]
    assert menu.attempts == 2
    assert menu.matched_next == "fallback"
    assert result.steps[1].step_id == "fallback"


def test_timeout_without_branch_hangs_up():
    state = {}

    async def main():
        pipeline = StubPipeline()
        channel = SimulatedChannel([], playback_speed=200.0)
        state["channel"] = channel
        script = build_script(
            "no-branch",
            "menu",
            [CallStep(id="menu", text="按一确认。", wait_for="dtmf", timeout_ms=20)],
        )
        return await RehearsalRunner(pipeline, channel).run(script)

    result = run(main())
    assert result.outcome == "timeout"
    assert result.branch_path() == ["menu"]
    assert result.steps[0].matched_next is None
    assert state["channel"].hangup_called is True


def test_silence_event_replays_and_matches_after_retry():
    async def main():
        pipeline = StubPipeline()
        channel = SimulatedChannel(
            [("silence", None, None), ("dtmf", "1", None)], playback_speed=200.0
        )
        return await RehearsalRunner(pipeline, channel).run(menu_first_script(retry=1))

    result = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "confirm"]
    assert result.steps[0].attempts == 2


def test_hangup_during_playback_stops_everything():
    async def main():
        pipeline = StubPipeline(ms=400)
        channel = SimulatedChannel([("hangup", None, 50, "play")], playback_speed=4.0)
        return await RehearsalRunner(pipeline, channel).run(three_step_script())

    result = run(main())
    assert result.outcome == "hung_up"
    assert result.branch_path() == ["greet"]
    assert result.steps[0].interrupted_at_ms is not None


def test_hangup_while_listening_stops_everything():
    """挂机发生在"播完之后的等待窗口"里（不是合成期，也不是播放期）。"""

    async def main():
        pipeline = StubPipeline(ms=20)
        channel = SimulatedChannel([("hangup", None, 60, "wait")], playback_speed=1.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(menu_first_script())
        return result, logger

    result, logger = run(main())
    assert result.outcome == "hung_up"
    assert result.branch_path() == ["menu"]
    hangup = [e for e in logger.events if e["event"] == "hangup"][0]
    assert hangup["during"] == "listen"
    assert hangup["detected_ms"] >= 20


def test_barge_in_cancels_pipeline_and_leaves_no_tasks():
    async def main():
        provider = FakeProvider(delay=0.02, tail_delay=0.5, ms=400)
        pipeline = ProbePipeline(
            provider, cache=LruTtsCache(max_entries=0), prefetch=2, min_chars=1, max_chars=200
        )
        channel = SimulatedChannel([("dtmf", "1", 50, "play")], playback_speed=4.0)
        script = build_script(
            "barge-in",
            "long",
            [
                CallStep(
                    id="long",
                    text="第一句话。第二句话。第三句话。第四句话。",
                    wait_for="dtmf",
                    timeout_ms=200,
                    on_dtmf={"1": "bye"},
                ),
                CallStep(id="bye", text="好的，再见。"),
            ],
        )
        result = await RehearsalRunner(pipeline, channel).run(script)
        await asyncio.sleep(0)  # 让取消彻底落地
        alive = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        return result, pipeline, provider, alive

    result, pipeline, provider, alive = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["long", "bye"]
    assert result.steps[0].interrupted_digit == "1"
    assert result.steps[0].interrupted_at_ms is not None
    assert result.steps[0].matched_next == "bye"
    assert pipeline.closed >= 1, "barge-in 之后必须 aclose 掉 pipeline 生成器"
    assert alive == [], f"barge-in 之后仍有 {len(alive)} 个后台任务"
    # 预取的第 2/3 句确实被取消了（否则会白烧 GPU）
    assert provider.cancelled >= 1, provider.calls


def test_pipeline_error_becomes_outcome_error():
    async def main():
        pipeline = StubPipeline(chunks=3, fail_after=1)
        channel = SimulatedChannel([], playback_speed=200.0)
        result = await RehearsalRunner(pipeline, channel).run(three_step_script())
        return result, pipeline

    result, pipeline = run(main())
    assert result.outcome == "error"
    assert "TtsError" in result.error
    assert result.branch_path() == ["greet"]
    assert pipeline.closed >= 1


def test_script_cycle_is_bounded():
    async def main():
        script = build_script(
            "loop",
            "a",
            [CallStep(id="a", text="循环。", wait_for="dtmf", timeout_ms=1, on_dtmf={"1": "a"})],
        )
        pipeline = StubPipeline()
        channel = SimulatedChannel([("dtmf", "1", 0, "wait")] * 40, playback_speed=200.0)
        return await RehearsalRunner(pipeline, channel, max_steps=3).run(script)

    result = run(main())
    assert result.outcome == "error"
    assert "超过 3 步" in result.error


# ---------------------------------------------- 合成期间的看门狗（本次修复的缺陷）
def test_hangup_during_synthesis_ends_call_fast():
    """对方在第 100ms 挂机，而我们第一块音频要 300ms 之后才有 —— 必须当场发现，不能等合成完。"""
    async def main():
        pipeline = StubPipeline(chunks=2, delay=0.3, ms=20)  # 每块合成 300ms
        channel = SimulatedChannel([("hangup", None, 10)], playback_speed=8.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(long_intro_script())
        return result, channel, logger, pipeline

    result, channel, logger, pipeline = run(main())
    assert result.outcome == "hung_up"
    assert result.branch_path() == ["intro"], "挂机之后不许再执行后续步骤"
    assert result.duration_ms < 200, f"合成还要 300ms，说明没有在合成期发现（{result.duration_ms}ms）"
    assert channel.played == [], "还没拿到音频就挂机了，不该有任何播放"
    assert pipeline.closed >= 1
    names = [event["event"] for event in logger.events]
    assert "step_audio_first" not in names, "首音频都还没到"
    hangup = [event for event in logger.events if event["event"] == "hangup"][0]
    assert hangup["during"] == "synthesis"
    assert hangup["at_ms"] == 10, "对方动作发生的时刻要保留"
    assert hangup["detected_ms"] is not None and hangup["detected_ms"] < 200


def test_matched_dtmf_during_synthesis_branches_immediately():
    """合成期就按了 1：立刻停掉合成、按 on_dtmf 走分支，不必等那段音频合成完。"""
    async def main():
        pipeline = StubPipeline(chunks=2, delay=0.2, ms=20)
        channel = SimulatedChannel([("dtmf", "1", 10)], playback_speed=8.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(menu_first_script())
        return result, channel, logger, pipeline

    result, channel, logger, pipeline = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "confirm"]
    assert result.steps[0].interrupted_digit == "1"
    assert result.steps[0].interrupted_at_ms is not None
    assert result.steps[0].attempts == 1
    assert result.steps[0].playback_ms == 0
    menu_events = [event for event in logger.events if event.get("step_id") == "menu"]
    assert not any(event["event"] == "step_audio_first" for event in menu_events), "根本没等到音频"
    menu_end = [event for event in menu_events if event["event"] == "step_end"][0]
    assert menu_end["ts_ms"] < 150, f"合成一块要 200ms，不可能在 {menu_end['ts_ms']}ms 就收尾"
    # 菜单那一步一块都没播（2 条播放记录全部来自 confirm 步骤的 2 块）
    assert len(channel.played) == 2, f"播放了 {len(channel.played)} 块，菜单的音频不该被播"
    assert pipeline.closed >= 1
    dtmf = [event for event in logger.events if event["event"] == "dtmf"][0]
    assert dtmf["during"] == "synthesis"
    assert dtmf["matched"] == "confirm"


def test_unmatched_dtmf_during_synthesis_is_recorded_then_plays_on():
    """wait_for="none" 的步骤收到按键：记账 + 继续播完（不吞掉按键，也不截断这句话）。"""
    async def main():
        script = build_script("none-step", "greet", [CallStep(id="greet", text="您好，这里是外呼中心。")])
        pipeline = StubPipeline(chunks=2, delay=0.05, ms=20)
        channel = SimulatedChannel([("dtmf", "9", 10)], playback_speed=8.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(script)
        return result, logger

    result, logger = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["greet"]
    assert result.digits == ["9"]
    assert result.steps[0].digits_collected == ["9"]
    assert result.steps[0].playback_ms == 40, "两块都要播完"
    assert result.steps[0].interrupted_digit is None
    names = [event["event"] for event in logger.events]
    assert "step_audio_first" in names, "记账之后仍然要播"
    dtmf = [event for event in logger.events if event["event"] == "dtmf"][0]
    assert dtmf["during"] == "synthesis"
    assert dtmf["matched"] is None


def test_no_task_leak_when_hangup_arrives_during_synthesis():
    async def main():
        pipeline = StubPipeline(chunks=3, delay=0.3, ms=20)
        channel = SimulatedChannel([("hangup", None, 10)], playback_speed=8.0)
        result = await RehearsalRunner(pipeline, channel).run(long_intro_script())
        await asyncio.sleep(0)
        alive = [
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task() and not task.done()
        ]
        return result, pipeline, alive

    result, pipeline, alive = run(main())
    assert result.outcome == "hung_up"
    assert pipeline.closed >= 1, "在飞合成必须被 aclose 掉"
    assert alive == [], f"合成期收尾之后仍有 {len(alive)} 个后台任务"


def test_timeout_during_synthesis_does_not_burn_retries():
    """合成期间的 timeout 只说明"还没人说话"，不许消耗重试预算（否则长播报会被反复重放）。"""
    async def main():
        pipeline = StubPipeline(chunks=2, delay=0.2, ms=20)  # 每块 200ms >> 20ms 超时
        channel = SimulatedChannel([], playback_speed=1.0)
        logger = CallLogger()
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(
            menu_first_script(retry=1, timeout_ms=20)
        )
        return result, logger

    result, logger = run(main())
    assert result.outcome == "completed"
    assert result.branch_path() == ["menu", "fallback"]
    assert result.steps[0].attempts == 2, "每次尝试只该因为播完之后的等待窗口超时"
    timeouts = [event for event in logger.events if event["event"] == "timeout"]
    assert [event["attempt"] for event in timeouts] == [1, 2]
    assert all(event["during"] == "listen" for event in timeouts)


# ---------------------------------------------------------------- 事件流
def test_event_stream_order_and_fields(log_dir):
    async def main():
        logger = CallLogger(log_dir=log_dir)
        pipeline = StubPipeline()
        # 60ms 才按键：greet(20ms) + menu(20ms) 都播完了，按键落在 menu 的等待窗口里
        channel = SimulatedChannel([("dtmf", "1", 60, "wait")], playback_speed=1.0)
        result = await RehearsalRunner(pipeline, channel, logger=logger).run(
            three_step_script(), call_id="_call-log-test"
        )
        return result, logger

    result, logger = run(main())
    path = log_dir / "_call-log-test.jsonl"
    assert path.exists()
    events = load_events(path)
    assert events == logger.events
    names = [event["event"] for event in events]

    assert names[0] == "step_start"
    # 一次 run 只是一段：段结束记 segment_end，call_end 只属于整通电话（由调用方发）。
    assert names.count("segment_end") == 1
    assert names[-1] == "segment_end"
    assert "call_end" not in names
    assert "step_audio_first" in names
    assert "step_end" in names
    assert "dtmf" in names
    assert "error" not in names

    for event in events:
        assert isinstance(event["ts_ms"], int)
        assert event["call_id"] == "_call-log-test"
        assert isinstance(event["event"], str)
    stamps = [event["ts_ms"] for event in events]
    assert stamps == sorted(stamps), "ts_ms 必须单调不减"

    audio_first = [event for event in events if event["event"] == "step_audio_first"]
    assert [event["step_id"] for event in audio_first] == ["greet", "menu", "confirm"]
    assert all(event["mime"] == "audio/wav" for event in audio_first)

    dtmf_events = [event for event in events if event["event"] == "dtmf"]
    assert dtmf_events[0]["digit"] == "1"
    assert dtmf_events[0]["matched"] == "confirm"

    end = events[-1]
    assert end["outcome"] == "completed"
    assert end["digits"] == ["1"]
    assert end["steps"] == ["greet", "menu", "confirm"]
    assert end["duration_ms"] >= 0
    assert result.duration_ms == end["duration_ms"]


def test_event_stream_records_hangup_and_error(log_dir):
    async def hang_up():
        logger = CallLogger(log_dir=log_dir)
        pipeline = StubPipeline(ms=400)
        channel = SimulatedChannel([("hangup", None, 30, "play")], playback_speed=4.0)
        return await RehearsalRunner(pipeline, channel, logger=logger).run(
            three_step_script(), call_id="_call-hangup"
        )

    run(hang_up())
    events = load_events(log_dir / "_call-hangup.jsonl")
    names = [event["event"] for event in events]
    assert "hangup" in names
    assert names[-1] == "segment_end"
    assert events[-1]["outcome"] == "hung_up"

    async def broken():
        logger = CallLogger(log_dir=log_dir)
        pipeline = StubPipeline(chunks=2, fail_after=0)
        channel = SimulatedChannel([], playback_speed=200.0)
        return await RehearsalRunner(pipeline, channel, logger=logger).run(
            three_step_script(), call_id="_call-error"
        )

    run(broken())
    events = load_events(log_dir / "_call-error.jsonl")
    names = [event["event"] for event in events]
    assert "error" in names
    assert names[-1] == "segment_end"
    assert events[-1]["outcome"] == "error"
    assert "TtsError" in events[-1]["error"]


def test_timed_out_retry_is_logged_as_timeout_event(log_dir):
    async def main():
        logger = CallLogger(log_dir=log_dir)
        pipeline = StubPipeline()
        channel = SimulatedChannel([], playback_speed=200.0)
        return await RehearsalRunner(pipeline, channel, logger=logger).run(
            three_step_script(retry=1), call_id="_call-timeout"
        )

    run(main())
    events = load_events(log_dir / "_call-timeout.jsonl")
    timeouts = [event for event in events if event["event"] == "timeout"]
    assert [event["attempt"] for event in timeouts] == [1, 2]
    assert timeouts[0]["will_retry"] is True
    assert timeouts[1]["will_retry"] is False
