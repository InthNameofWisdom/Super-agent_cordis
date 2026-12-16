"""外呼演练编排：话术 + 通道 + TTS 拼成一次"像真的"通话（本地外呼演练 P1）。

    CallScript ──► RehearsalRunner ──► CallChannel (SimulatedChannel 今天 / TwilioMediaChannel 以后)
                        │
                        └──► TtsPipeline.speak()   边合成边播放

四条硬约定：

1. **边播边合成**。每步拿到第一个 SpeechChunk 就交给 channel.play()，不等整段合成完；
   "首音频延迟"因此是"第一句合成完"的时间，而不是"整段合成完"的时间。
2. **合成期间也必须在线（看门狗）**。每步一开始就 `create_task(channel.wait_event(timeout_ms))`，
   与"取下一块音频"用 `asyncio.wait(FIRST_COMPLETED)` 抢：事件先到就立刻采纳。
   这条不是优化而是【功能】：真机实测过对方第 100 ms 挂机、我们第 9220 ms 才知道 —— 那 9 秒里
   我们既白烧算力，又给对方听了 9 秒哑音。合成期收到的按键/挂机，事件流里 `during="synthesis"`，
   并额外记 `detected_ms`（我们发现的时刻）与 `at_ms`（对方动作发生的时刻）。
   注意：合成/播放期的 `timeout` **不消耗重试预算**（那段时间根本没有"等"，否则一句 9 秒播报配
   1.5 秒超时会被立刻判成"没人按键"而重放）；真正的等按键窗口是"播完之后"那一次 `wait_event`。
3. **barge-in 必须取消在飞合成**。play() 抛 PlaybackInterrupted 时立刻 `await stream.aclose()`
   （TtsPipeline 的 finally 会 cancel 掉已预取的句子任务），并记 interrupted_digit / interrupted_at_ms。
   不取消的话，用户已经跳到下一句了，GPU 还在为没人听的那句排队。
4. **一切异常收敛成 outcome="error"**，CancelledError 除外。真实外呼里"编排层崩了"比"这次没打通"
   更糟：通话进程必须活着并把原因写进 CallResult / 事件流。
   步骤结束时，在飞的 chunk/事件任务一律 cancel + await（`gather(return_exceptions=True)`），
   一个都不许漏 —— 泄漏的任务会在下一通电话里变成幽灵事件。

分支规则（显式优于隐式，逐条钉住）：

* 一步说完（`wait_for="none"`）→ 按 steps 里的**声明顺序**走下一步；已经是最后一步 → outcome=completed；
* `wait_for="dtmf"` → 合成/播放期间就在听，播完之后再听满一个 `timeout_ms`：
  - 命中 `on_dtmf[digit]` → 跳到该 step（合成期就命中就立刻停，不再往下合成）；
  - 收到 dtmf 但没匹配上 / `silence` / `timeout` → 重放本步，最多 `retry` 次；
  - 重试耗尽 → `on_retry_exhausted`（未配置时退 `on_timeout`）；两者都没配 → 挂机，outcome=timeout；
* 播放中收到 dtmf（barge-in）或合成期收到 dtmf：本步声明了 `wait_for="dtmf"` 且命中 `on_dtmf`
  就立即跳分支；`wait_for="none"` 的步骤只把 digit 记进 digits 并继续（合成期继续播完、播放期本句
  到此为止），不吞掉按键，也不假装它匹配上了；
* 任何时刻收到 `hangup`（合成中/播放中/等待中）→ 立即 aclose 掉 pipeline 并收尾，
  outcome="hung_up"，后面的步骤一步都不执行。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .channel import (
    EVENT_DTMF,
    EVENT_HANGUP,
    EVENT_SILENCE,
    CallChannel,
    ChannelEvent,
    PlaybackInterrupted,
    estimate_duration_ms,
)
from .log import (
    EVENT_DTMF as LOG_EVENT_DTMF,
    EVENT_ERROR,
    EVENT_HANGUP as LOG_EVENT_HANGUP,
    EVENT_SILENCE as LOG_EVENT_SILENCE,
    EVENT_STEP_AUDIO_FIRST,
    EVENT_STEP_END,
    EVENT_SEGMENT_END,
    EVENT_STEP_START,
    EVENT_TIMEOUT as LOG_EVENT_TIMEOUT,
    CallLogger,
)
from .script import END_STEP, CallScript, CallScriptError, CallStep, WAIT_FOR_DTMF

OUTCOME_COMPLETED = "completed"
OUTCOME_HUNG_UP = "hung_up"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_ERROR = "error"
OUTCOMES = (OUTCOME_COMPLETED, OUTCOME_HUNG_UP, OUTCOME_TIMEOUT, OUTCOME_ERROR)

DEFAULT_MAX_STEPS = 200


@dataclass(slots=True)
class CallStepResult:
    """一步的事实记录。playback_ms 是**媒体时长**（与 playback_speed 无关），可直接拿去对账。"""

    step_id: str
    text: str
    first_audio_ms: int | None = None
    playback_ms: int = 0
    interrupted_digit: str | None = None
    interrupted_at_ms: int | None = None
    digits_collected: list[str] = field(default_factory=list)
    matched_next: str | None = None
    attempts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "text": self.text,
            "first_audio_ms": self.first_audio_ms,
            "playback_ms": self.playback_ms,
            "interrupted_digit": self.interrupted_digit,
            "interrupted_at_ms": self.interrupted_at_ms,
            "digits_collected": list(self.digits_collected),
            "matched_next": self.matched_next,
            "attempts": self.attempts,
        }


@dataclass(slots=True)
class CallResult:
    """一次演练的结果。outcome 只能取 OUTCOMES 之一。"""

    call_id: str
    script_id: str
    started_at: str
    ended_at: str
    duration_ms: int
    steps: list[CallStepResult]
    digits: list[str]
    outcome: str = OUTCOME_COMPLETED
    error: str | None = None
    first_audio_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "script_id": self.script_id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "first_audio_ms": self.first_audio_ms,
            "steps": [step.to_dict() for step in self.steps],
            "digits": list(self.digits),
            "outcome": self.outcome,
            "error": self.error,
        }

    def branch_path(self) -> list[str]:
        """实际走过的 step id 序列（verify 脚本打印"分支走向"用）。"""
        return [step.step_id for step in self.steps]


# 一次"说+听"尝试的结论
ATTEMPT_PLAYED = "played"
ATTEMPT_DTMF = "dtmf"
ATTEMPT_HANGUP = "hangup"
ATTEMPT_NO_INPUT = "no_input"

_STREAM_END = object()


@dataclass(slots=True)
class _Attempt:
    """某个步骤的一次尝试（说 + 听）的结论。during 说明事件是在哪个阶段被发现的。"""

    kind: str
    digit: str | None = None
    during: str = "synthesis"
    at_ms: int | None = None
    detected_ms: int | None = None


async def _next_chunk(iterator: Any) -> Any:
    """把 StopAsyncIteration 变成哨兵值，好和"事件先到"放进同一个 asyncio.wait 里抢。"""
    try:
        return await iterator.__anext__()
    except StopAsyncIteration:
        return _STREAM_END


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _iso_from_ms(started_at: str, duration_ms: int) -> str:
    try:
        start = datetime.fromisoformat(started_at)
    except ValueError:
        return _now_iso()
    return (start + timedelta(milliseconds=duration_ms)).isoformat(timespec="milliseconds")


class RehearsalRunner:
    """跑一份 CallScript。pipeline/channel 都是鸭子类型：有 speak() / play()+wait_event() 就行。"""

    def __init__(
        self,
        pipeline: Any,
        channel: CallChannel,
        *,
        logger: CallLogger | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        clock: Any = time.perf_counter,
    ) -> None:
        self.pipeline = pipeline
        self.channel = channel
        self.logger = logger
        self.max_steps = int(max_steps)
        self._clock = clock

    # ---- 对外 ----------------------------------------------------------
    async def run(
        self,
        script: CallScript,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        call_id: str | None = None,
    ) -> CallResult:
        script.validate()
        resolved_id = call_id or _make_call_id(script.id)
        if self.logger is not None:
            self.logger.start(resolved_id)

        perf0 = self._clock()
        result = CallResult(
            call_id=resolved_id,
            script_id=script.id,
            started_at=_now_iso(),
            ended_at="",
            duration_ms=0,
            steps=[],
            digits=[],
        )

        current: str | None = script.start_id
        visited = 0
        try:
            while current is not None:
                visited += 1
                if visited > self.max_steps:
                    raise CallScriptError(
                        f"话术 {script.id!r} 连续执行超过 {self.max_steps} 步（疑似跳转成环，"
                        f"停在 {current!r}）"
                    )
                step = script.step(current)
                step_result = CallStepResult(step_id=step.id, text=step.text)
                result.steps.append(step_result)
                next_id, terminal = await self._run_step(
                    script, step, step_result, result.digits, voice=voice, speed=speed
                )
                self._emit(
                    EVENT_STEP_END,
                    step_id=step.id,
                    playback_ms=step_result.playback_ms,
                    first_audio_ms=step_result.first_audio_ms,
                    attempts=step_result.attempts,
                    digits_collected=list(step_result.digits_collected),
                    interrupted_digit=step_result.interrupted_digit,
                    interrupted_at_ms=step_result.interrupted_at_ms,
                    matched_next=step_result.matched_next,
                    terminal=terminal,
                )
                if terminal is not None:
                    result.outcome = terminal
                    current = None
                else:
                    current = next_id
        except Exception as exc:  # noqa: BLE001 - 通话编排层不许因为一个异常把进程带走
            result.outcome = OUTCOME_ERROR
            result.error = f"{type(exc).__name__}: {exc}"
            self._emit(EVENT_ERROR, error=result.error)

        duration_ms = self._elapsed_ms(perf0)
        result.duration_ms = duration_ms
        result.ended_at = _iso_from_ms(result.started_at, duration_ms)
        result.first_audio_ms = next(
            (step.first_audio_ms for step in result.steps if step.first_audio_ms is not None),
            None,
        )
        await self._safe_hangup()
        # 一次 run 只是**一段**（话术段 / 模型驱动的一句话），不是整通电话：
        # 整通那条唯一的 call_end 由调用方（calls.CallSession._finish）发。
        self._emit(
            EVENT_SEGMENT_END,
            outcome=result.outcome,
            duration_ms=duration_ms,
            digits=list(result.digits),
            steps=result.branch_path(),
            first_audio_ms=result.first_audio_ms,
            error=result.error,
        )
        if self.logger is not None:
            self.logger.close()
        return result

    # ---- 单步 ----------------------------------------------------------
    async def _run_step(
        self,
        script: CallScript,
        step: CallStep,
        step_result: CallStepResult,
        digits: list[str],
        *,
        voice: str | None,
        speed: float,
    ) -> tuple[str | None, str | None]:
        attempts = max(0, int(step.retry)) + 1
        step_started = self._clock()
        for attempt in range(attempts):
            step_result.attempts = attempt + 1
            self._emit(
                EVENT_STEP_START,
                step_id=step.id,
                attempt=attempt + 1,
                max_attempts=attempts,
                wait_for=step.wait_for,
                timeout_ms=step.timeout_ms,
                retry=step.retry,
                text=step.text,
            )
            self._mark_step(step.id)
            outcome = await self._speak_and_play(
                step,
                step_result,
                digits,
                step_started,
                voice=voice,
                speed=speed,
                attempt=attempt,
                attempts=attempts,
            )

            if outcome.kind == ATTEMPT_HANGUP:
                return None, OUTCOME_HUNG_UP

            if outcome.kind == ATTEMPT_DTMF:
                matched = step.on_dtmf.get(outcome.digit or "")
                step_result.matched_next = matched
                if matched is not None:
                    return (None, OUTCOME_COMPLETED) if matched == END_STEP else (matched, None)
                if attempt + 1 < attempts:
                    continue
                return await self._exhaust(step, step_result)

            if outcome.kind == ATTEMPT_NO_INPUT:
                if attempt + 1 < attempts:
                    continue
                return await self._exhaust(step, step_result)

            # ATTEMPT_PLAYED：本步音频播完了（期间收到的不匹配按键已记账）
            if step.wait_for != WAIT_FOR_DTMF:
                return self._successor(script, step), None

            # 播报结束之后才是真正的"等按键"窗口：完整 timeout_ms
            event = await self.channel.wait_event(step.timeout_ms)
            detected_ms = self._elapsed_ms(step_started)

            if event.kind == EVENT_DTMF:
                digit = event.digit or ""
                matched = step.on_dtmf.get(digit)
                self._record_dtmf(
                    step,
                    step_result,
                    digits,
                    digit,
                    interrupted=False,
                    during="listen",
                    at_ms=event.at_ms,
                    detected_ms=detected_ms,
                    matched=matched,
                    attempt=attempt,
                    attempts=attempts,
                )
                if matched is not None:
                    step_result.matched_next = matched
                    return (None, OUTCOME_COMPLETED) if matched == END_STEP else (matched, None)
                if attempt + 1 < attempts:
                    continue
                return await self._exhaust(step, step_result)

            if event.kind == EVENT_HANGUP:
                self._emit(
                    LOG_EVENT_HANGUP,
                    step_id=step.id,
                    during="listen",
                    at_ms=event.at_ms,
                    detected_ms=detected_ms,
                )
                return None, OUTCOME_HUNG_UP

            # silence / timeout / 任何其它"没人说话"的事件
            self._emit(
                LOG_EVENT_TIMEOUT if event.kind == LOG_EVENT_TIMEOUT else LOG_EVENT_SILENCE,
                step_id=step.id,
                kind=event.kind,
                during="listen",
                waited_ms=event.at_ms,
                detected_ms=detected_ms,
                attempt=attempt + 1,
                will_retry=attempt + 1 < attempts,
            )
            if attempt + 1 < attempts:
                continue
            return await self._exhaust(step, step_result)

        # 理论到不了这里（每次循环都 return 或 continue）
        return self._successor(script, step), None

    async def _speak_and_play(
        self,
        step: CallStep,
        step_result: CallStepResult,
        digits: list[str],
        step_started: float,
        *,
        voice: str | None,
        speed: float,
        attempt: int,
        attempts: int,
    ) -> "_Attempt":
        """边合成边播，**全程开着看门狗**：合成/播放期间也要能立刻收到按键与挂机。

        旧实现只有 channel.play() 里那一条 barge-in 通道，于是"合成的那几秒"完全是聋的
        （真机实测：对方第 100 ms 就挂机了，我们第 9220 ms 才知道 —— 那 9 秒白烧算力，
        而且对方听到的是 9 秒哑音）。现在 chunk 生产与 wait_event 用 asyncio.wait(FIRST_COMPLETED)
        抢：谁先到先处理，事件先到就立刻采纳。步骤结束时两个在飞任务都必须 cancel + await，
        一个都不许漏。
        """
        stream = self.pipeline.speak(step.text, voice=voice, speed=speed)
        iterator = stream.__aiter__()
        chunk_task: asyncio.Task[Any] | None = None
        event_task: asyncio.Task[ChannelEvent] | None = None
        try:
            while True:
                # 1) 事件优先：已经到达的按键/挂机立刻采纳（合成期间也一样）
                if event_task is not None and event_task.done():
                    verdict = self._handle_early_event(
                        event_task, step, step_result, digits, step_started, attempt, attempts
                    )
                    event_task = None
                    if verdict is not None:
                        return verdict
                # 2) 已经拿到块就播；play() 期间由通道负责用 PlaybackInterrupted 交付打断
                if chunk_task is not None and chunk_task.done():
                    chunk = chunk_task.result()
                    chunk_task = None
                    if chunk is _STREAM_END:
                        return _Attempt(ATTEMPT_PLAYED, detected_ms=self._elapsed_ms(step_started))
                    if step_result.first_audio_ms is None:
                        step_result.first_audio_ms = self._elapsed_ms(step_started)
                        self._emit(
                            EVENT_STEP_AUDIO_FIRST,
                            step_id=step.id,
                            first_audio_ms=step_result.first_audio_ms,
                            tts_latency_ms=chunk.latency_ms,
                            index=chunk.index,
                            bytes=len(chunk.audio),
                            mime=chunk.mime,
                            cached=getattr(chunk, "cached", False),
                        )
                    duration_ms = estimate_duration_ms(chunk.audio, chunk.mime)
                    try:
                        await self.channel.play(chunk.audio, chunk.mime)
                    except PlaybackInterrupted as exc:
                        step_result.playback_ms += exc.played_ms or duration_ms
                        verdict = self._handle_interruption(
                            exc, step, step_result, digits, step_started, attempt, attempts
                        )
                        if verdict is not None:
                            return verdict
                        # 不需要分支的打断（none 步骤收到按键 / 静音打断播放）：这一句剩下的
                        # 音频拿不回来，就当本句播完，继续往下（与既有语义一致）。
                        return _Attempt(ATTEMPT_PLAYED, detected_ms=self._elapsed_ms(step_started))
                    step_result.playback_ms += duration_ms
                    continue
                # 都没结果：各留一个在飞任务，等先完成的那个
                if chunk_task is None:
                    chunk_task = asyncio.create_task(_next_chunk(iterator))
                if event_task is None:
                    event_task = asyncio.create_task(self.channel.wait_event(step.timeout_ms))
                await asyncio.wait({chunk_task, event_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # 不许泄漏任务：在飞的 chunk / 事件任务都要 cancel 并 await 落地
            pending = [task for task in (chunk_task, event_task) if task is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            # barge-in / 失败 / 正常结束都关：pipeline 的 finally 会 cancel 在飞合成任务。
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - 关闭出错不许掩盖真正的失败原因
                    pass

    # ---- 事件处理 ------------------------------------------------------
    def _handle_early_event(
        self,
        event_task: "asyncio.Task[ChannelEvent]",
        step: CallStep,
        step_result: CallStepResult,
        digits: list[str],
        step_started: float,
        attempt: int,
        attempts: int,
    ) -> "_Attempt | None":
        """处理"合成/播放期间先到"的事件。返回 None = 忽略它，继续合成/播放。"""
        if event_task.cancelled():
            return None
        error = event_task.exception()
        if error is not None:
            raise error
        event: ChannelEvent = event_task.result()
        detected_ms = self._elapsed_ms(step_started)

        if event.kind == EVENT_HANGUP:
            step_result.interrupted_at_ms = detected_ms
            self._emit(
                LOG_EVENT_HANGUP,
                step_id=step.id,
                during="synthesis",
                at_ms=event.at_ms,
                detected_ms=detected_ms,
                played_ms=step_result.playback_ms,
            )
            return _Attempt(
                ATTEMPT_HANGUP, during="synthesis", at_ms=event.at_ms, detected_ms=detected_ms
            )

        if event.kind == EVENT_DTMF:
            digit = event.digit or ""
            matched = step.on_dtmf.get(digit) if step.wait_for == WAIT_FOR_DTMF else None
            self._record_dtmf(
                step,
                step_result,
                digits,
                digit,
                interrupted=step.wait_for == WAIT_FOR_DTMF,
                during="synthesis",
                at_ms=event.at_ms,
                detected_ms=detected_ms,
                matched=matched,
                attempt=attempt,
                attempts=attempts,
            )
            if step.wait_for != WAIT_FOR_DTMF:
                # 不等按键的步骤：记账后继续播完 —— 不吞掉按键，也不截断这句话
                return None
            return _Attempt(
                ATTEMPT_DTMF, digit=digit, during="synthesis", at_ms=event.at_ms, detected_ms=detected_ms
            )

        if event.kind == EVENT_SILENCE:
            if step.wait_for != WAIT_FOR_DTMF:
                return None
            self._emit(
                LOG_EVENT_SILENCE,
                step_id=step.id,
                kind=event.kind,
                during="synthesis",
                waited_ms=event.at_ms,
                detected_ms=detected_ms,
                attempt=attempt + 1,
                will_retry=attempt + 1 < attempts,
            )
            return _Attempt(
                ATTEMPT_NO_INPUT, during="synthesis", at_ms=event.at_ms, detected_ms=detected_ms
            )

        # timeout：合成/播放期间根本没有"等"这回事，到点只说明还没人说话 —— 重启看门狗，
        # **不消耗重试预算**。否则一句 9 秒的播报配 1.5 秒超时会被立刻判"没人按键"而重放。
        return None

    def _handle_interruption(
        self,
        exc: PlaybackInterrupted,
        step: CallStep,
        step_result: CallStepResult,
        digits: list[str],
        step_started: float,
        attempt: int,
        attempts: int,
    ) -> "_Attempt | None":
        """处理 play() 的打断。返回 None = 不算终止事件（本句到此为止，继续往下）。"""
        detected_ms = self._elapsed_ms(step_started)

        if exc.kind == EVENT_HANGUP:
            step_result.interrupted_at_ms = exc.played_ms or detected_ms
            self._emit(
                LOG_EVENT_HANGUP,
                step_id=step.id,
                during="playback",
                at_ms=exc.at_ms,
                detected_ms=detected_ms,
                played_ms=exc.played_ms,
            )
            return _Attempt(
                ATTEMPT_HANGUP, during="playback", at_ms=exc.at_ms, detected_ms=detected_ms
            )

        if exc.kind == EVENT_DTMF:
            digit = exc.digit or ""
            matched = step.on_dtmf.get(digit) if step.wait_for == WAIT_FOR_DTMF else None
            self._record_dtmf(
                step,
                step_result,
                digits,
                digit,
                # 播放期收到按键 = 这段音频确实被截断了，与"这一步接不接按键"无关
                interrupted=True,
                during="playback",
                at_ms=exc.played_ms,
                detected_ms=detected_ms,
                matched=matched,
                attempt=attempt,
                attempts=attempts,
            )
            if step.wait_for != WAIT_FOR_DTMF:
                return None
            return _Attempt(
                ATTEMPT_DTMF, digit=digit, during="playback", at_ms=exc.played_ms, detected_ms=detected_ms
            )

        # silence / timeout 打断播放
        self._emit(
            LOG_EVENT_TIMEOUT if exc.kind == LOG_EVENT_TIMEOUT else LOG_EVENT_SILENCE,
            step_id=step.id,
            kind=exc.kind,
            during="playback",
            waited_ms=exc.played_ms,
            detected_ms=detected_ms,
            attempt=attempt + 1,
            will_retry=attempt + 1 < attempts,
        )
        if step.wait_for != WAIT_FOR_DTMF:
            return None
        return _Attempt(
            ATTEMPT_NO_INPUT, during="playback", at_ms=exc.played_ms, detected_ms=detected_ms
        )

    def _record_dtmf(
        self,
        step: CallStep,
        step_result: CallStepResult,
        digits: list[str],
        digit: str,
        *,
        interrupted: bool,
        during: str,
        at_ms: int | None,
        detected_ms: int,
        matched: str | None,
        attempt: int,
        attempts: int,
    ) -> None:
        """按键只在这里记账/落日志，避免"合成期/播放期/等待期"三条路径各写一份走样。"""
        step_result.digits_collected.append(digit)
        digits.append(digit)
        if interrupted:
            step_result.interrupted_digit = digit
            # 合成期还没有"说到第几毫秒"这回事，就记我们发现的真实时刻
            step_result.interrupted_at_ms = detected_ms if during == "synthesis" else at_ms
        self._emit(
            LOG_EVENT_DTMF,
            step_id=step.id,
            digit=digit,
            interrupted=interrupted,
            during=during,
            at_ms=at_ms,
            detected_ms=detected_ms,
            attempt=attempt + 1,
            max_attempts=attempts,
            matched=matched,
        )

    def _mark_step(self, step_id: str) -> None:
        """可选钩子：告诉模拟通道"这一步开始了"，好让 anchor="step:<id>" 的事件定位。

        真网关不需要实现 begin_step —— 探测不到就跳过，传输层契约不变。
        """
        hook = getattr(self.channel, "begin_step", None)
        if hook is None:
            return
        try:
            hook(step_id)
        except Exception:  # noqa: BLE001 - 钩子出错不该影响通话
            pass

    async def _exhaust(
        self, step: CallStep, step_result: CallStepResult
    ) -> tuple[str | None, str | None]:
        next_id = step.on_retry_exhausted or step.on_timeout
        step_result.matched_next = next_id
        if next_id == END_STEP:
            return None, OUTCOME_COMPLETED
        if next_id is not None:
            return next_id, None
        await self._safe_hangup()
        return None, OUTCOME_TIMEOUT

    def _successor(self, script: CallScript, step: CallStep) -> str | None:
        """下一步：显式 next 优先，否则按声明顺序；END_STEP 与最后一步都返回 None（结束）。"""
        if step.next is not None:
            return None if step.next == END_STEP else step.next
        for index, candidate in enumerate(script.steps):
            if candidate.id == step.id:
                following = script.steps[index + 1 :]
                return following[0].id if following else None
        return None

    async def _safe_hangup(self) -> None:
        try:
            await self.channel.hangup()
        except Exception:  # noqa: BLE001 - 挂机失败不该改变已经发生的事实
            pass

    # ---- 小工具 --------------------------------------------------------
    def _elapsed_ms(self, started: float) -> int:
        return int(round((self._clock() - started) * 1000))

    def _emit(self, event: str, **fields: Any) -> None:
        if self.logger is not None:
            self.logger.emit(event, **fields)


def _make_call_id(script_id: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{script_id}-{stamp}-{uuid.uuid4().hex[:6]}"


__all__ = [
    "CallResult",
    "CallStepResult",
    "DEFAULT_MAX_STEPS",
    "OUTCOMES",
    "OUTCOME_COMPLETED",
    "OUTCOME_ERROR",
    "OUTCOME_HUNG_UP",
    "OUTCOME_TIMEOUT",
    "RehearsalRunner",
]
