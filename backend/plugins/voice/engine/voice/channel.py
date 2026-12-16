"""通话通道协议 + 本地模拟通道（本地外呼演练 P1 · 传输层）。

**这一层是可替换点。** 上层（`RehearsalRunner`）只认 CallChannel 三件事：播一段音频并等它播完、
等一个事件（按键/静音/挂机/超时）、挂机。今天由 SimulatedChannel 在本地实现（无电话账号），
Twilio / SIP 到位后写一个 TwilioMediaChannel 实现同一协议即可 —— 话术与编排一行都不改。

CallChannel 每个方法的语义要求（P2 换实现时必须逐条满足，见 docs/sdk-notes.md §21）：

* play(audio, mime)：把这段音频推给对端，**播放结束才返回**；期间收到按键必须立刻抛
  PlaybackInterrupted（barge-in），不能等音频播完才报；
* wait_event(timeout_ms)：等一个事件，最多等 timeout_ms 毫秒，等不到就返回 kind="timeout"
  （不是抛异常，也不是返回 None）；
* hangup()：结束通话，把挂断推给对端；
* subscribe(cb)：可选，事件除了被 wait_event 取走之外还能旁路一份给旁听者（日志/前端）；
* aclose()：释放资源，不改变已结束通话的事实。

模拟器的两处"实话"：时长用 estimate_duration_ms 估算（mp3 按 128kbps、wav 读真实帧数），
播放靠 sleep 真实等待 —— 所以 playback_speed=8.0 时只等 1/8 的时间（演练加速），
脚本事件里的 at_ms 一律是**虚拟媒体时间**，与加速倍数无关。
"""

from __future__ import annotations

import asyncio
import io
import time
import wave
from dataclasses import dataclass
from typing import Callable, Iterable, Protocol, Sequence, runtime_checkable

EVENT_DTMF = "dtmf"
EVENT_SILENCE = "silence"
EVENT_HANGUP = "hangup"
EVENT_TIMEOUT = "timeout"
EVENT_KINDS = (EVENT_DTMF, EVENT_SILENCE, EVENT_HANGUP, EVENT_TIMEOUT)

# 128 kbps = 16000 bytes/s = 16 bytes/ms
MP3_BYTES_PER_MS = 16.0
DEFAULT_PLAYBACK_SPEED = 1.0
_MAGIC_WAV = b"RIFF"
_MP3_FRAME = b"\xff\xfb"


def _looks_wav(audio: bytes, mime: str | None) -> bool:
    if audio[:4] == _MAGIC_WAV:
        return True
    if audio[:2] == _MP3_FRAME:  # mp3 帧头，别被 mime 骗了
        return False
    return "wav" in (mime or "").lower()


def estimate_duration_ms(audio: bytes, mime: str | None = None) -> int:
    """估算音频时长（毫秒）。纯函数，便于测试。

    * WAV：`wave` 读真实帧数 / 采样率，精确到毫秒；
    * 其它（mp3 等）：按 128kbps 估，16 bytes/ms；
    * 空音频：0。WAV 头坏掉时退回按字节估算，绝不抛异常 —— 演练不能因为一帧坏数据整通崩掉。
    """
    if not audio:
        return 0
    if _looks_wav(audio, mime):
        try:
            with wave.open(io.BytesIO(audio), "rb") as handle:
                frames = handle.getnframes()
                rate = handle.getframerate()
            if rate > 0 and frames > 0:
                return int(round(frames * 1000 / rate))
        except (wave.Error, EOFError, OSError):
            pass
    return max(0, int(round(len(audio) / MP3_BYTES_PER_MS)))


@dataclass(frozen=True, slots=True)
class ChannelEvent:
    """通道事件：dtmf(digit) / silence / hangup / timeout。at_ms 是虚拟媒体时间。"""

    kind: str
    digit: str | None = None
    at_ms: int = 0
    note: str | None = None

    @property
    def is_dtmf(self) -> bool:
        return self.kind == EVENT_DTMF

    @property
    def is_terminal(self) -> bool:
        return self.kind == EVENT_HANGUP


class PlaybackInterrupted(Exception):
    """播放被打断。kind 区分 dtmf（barge-in）与 hangup（对端挂了）。

    played_ms 是"说到第几毫秒被打断"（虚拟媒体时间），上层据此记 interrupted_at_ms。
    """

    def __init__(
        self,
        digit: str | None = None,
        *,
        kind: str = EVENT_DTMF,
        at_ms: int = 0,
        played_ms: int = 0,
    ) -> None:
        self.digit = digit
        self.kind = kind
        self.at_ms = at_ms
        self.played_ms = played_ms
        super().__init__(f"播放被打断：{kind} digit={digit!r} at_ms={at_ms} played_ms={played_ms}")


@dataclass(slots=True)
class PlayedAudio:
    """一次 play() 的事实记录（verify 脚本据此把音频落盘）。"""

    audio: bytes
    mime: str
    duration_ms: int
    played_ms: int
    interrupted: ChannelEvent | None = None

    @property
    def complete(self) -> bool:
        return self.interrupted is None


@runtime_checkable
class CallChannel(Protocol):
    """传输层契约。换 Twilio / SIP 只换实现，不改上层。"""

    async def play(self, audio: bytes, mime: str) -> None: ...

    async def wait_event(self, timeout_ms: int) -> ChannelEvent: ...

    async def hangup(self) -> None: ...

    def subscribe(self, callback: Callable[[ChannelEvent], None]) -> None: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ScriptedEvent:
    """预设事件。

    at_ms 是虚拟媒体时间；anchor 决定它从哪儿开始算：

    * "call"（默认）：从通话开始算绝对时间，例如 at_ms=1200 表示第 1.2s 收到按键；
    * "play"：从**当前/下一次 play() 开始**算，`at_ms=100` 就是"播到 100ms 时按键"（打断）；
    * "wait"：从**当前/下一次 wait_event() 开始**算，`at_ms=200` 就是"开始等人后 200ms 按键"；
    * "step:<step_id>"：从**该步骤开始**算，`at_ms=200` 就是"那一步开始 200ms 后按键"。
      注意"wait" 锚点在 runners 里会被**每一步开头就看门狗**的那次 wait_event 抢到，所以场景脚本要
      "对方在某句话术期间按键"时请用 step:<id>，别用 wait。

    at_ms=None 表示"紧跟前一个事件"（同一 anchor 的事件按给定顺序依次到达）。
    """

    kind: str
    digit: str | None = None
    at_ms: int | None = None
    anchor: str = "call"


ANCHOR_CALL = "call"
ANCHOR_PLAY = "play"
ANCHOR_WAIT = "wait"
#: `anchor="step:<step_id>"`：从**那一步开始**算（配合可选的 begin_step() 钩子）。
ANCHOR_STEP_PREFIX = "step:"
ANCHOR_VALUES = (ANCHOR_CALL, ANCHOR_PLAY, ANCHOR_WAIT)


def _coerce_event(item: Sequence | ScriptedEvent) -> ScriptedEvent:
    if isinstance(item, ScriptedEvent):
        event = item
    elif isinstance(item, (tuple, list)):
        if not 2 <= len(item) <= 4:
            raise ValueError(f"预设事件格式错误：{item!r}，应为 (kind, digit, at_ms[, anchor])")
        event = ScriptedEvent(
            kind=item[0],
            digit=item[1],
            at_ms=item[2] if len(item) > 2 else None,
            anchor=(item[3] if len(item) > 3 else ANCHOR_CALL) or ANCHOR_CALL,
        )
    else:
        raise ValueError(f"预设事件格式错误：{item!r}")
    if event.kind not in EVENT_KINDS:
        raise ValueError(f"预设事件 kind={event.kind!r} 非法，只能是 {list(EVENT_KINDS)}")
    if event.anchor not in ANCHOR_VALUES and not event.anchor.startswith(ANCHOR_STEP_PREFIX):
        raise ValueError(
            f"预设事件 anchor={event.anchor!r} 非法，只能是 {list(ANCHOR_VALUES)} 或 step:<step_id>"
        )
    if event.kind == EVENT_DTMF and (not event.digit or len(event.digit) != 1):
        raise ValueError(f"DTMF 事件必须带单个字符 digit，收到 {event.digit!r}")
    return event


@dataclass(slots=True)
class _Armed:
    due_ms: int
    event: ScriptedEvent


class SimulatedChannel:
    """本地模拟通道：按预设脚本产生事件，按音频时长 sleep 模拟播放，播放中可被打断。"""

    def __init__(
        self,
        script: Iterable[Sequence | ScriptedEvent] | None = None,
        *,
        playback_speed: float = DEFAULT_PLAYBACK_SPEED,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        speed = float(playback_speed)
        if speed <= 0:
            raise ValueError(f"playback_speed 必须 > 0，收到 {playback_speed!r}")
        self.playback_speed = speed
        self._clock = clock
        self._t0: float | None = None
        self._pending: list[ScriptedEvent] = [_coerce_event(item) for item in (script or [])]
        self._armed: list[_Armed] = []
        self.delivered: list[ChannelEvent] = []
        self.played: list[PlayedAudio] = []
        self.hangup_called = False
        self.closed = False
        #: 正在播放的次数。>0 时事件由 play() 交付（打断），wait_event 不许抢
        #: —— 否则同一个按键可能被两个消费者分走，barge-in 时刻就变成随机数。
        self._playing = 0
        self._step_id: str | None = None
        self._subscribers: list[Callable[[ChannelEvent], None]] = []

    # ---- 时钟 ---------------------------------------------------------
    def _ensure_started(self) -> None:
        if self._t0 is None:
            self._t0 = self._clock()
            self._arm(ANCHOR_CALL)

    def virtual_now_ms(self) -> int:
        if self._t0 is None:
            return 0
        return int(round((self._clock() - self._t0) * 1000 * self.playback_speed))

    def _virtual_since(self, started: float) -> int:
        return int(round((self._clock() - started) * 1000 * self.playback_speed))

    # ---- 事件排期 ------------------------------------------------------
    def _arm(self, anchor: str) -> None:
        """把带这个 anchor 的待定事件换算成绝对虚拟到期时间。"""
        base = self.virtual_now_ms() if anchor != ANCHOR_CALL else 0
        prev = base
        remaining: list[ScriptedEvent] = []
        for event in self._pending:
            if event.anchor != anchor:
                remaining.append(event)
                continue
            due = None if event.at_ms is None else base + max(0, int(event.at_ms))
            if due is None:
                due = prev
            prev = max(prev, due)
            self._armed.append(_Armed(due_ms=due, event=event))
        self._pending = remaining
        self._armed.sort(key=lambda armed: armed.due_ms)

    def begin_step(self, step_id: str) -> None:
        """可选钩子：把当前步骤 id 告诉模拟通道，用来给 `anchor="step:<id>"` 的事件定位。

        这不是传输层契约的一部分（真网关不需要实现它），runner 用 hasattr 探测后才会调用。
        """
        self._step_id = step_id
        self._ensure_started()
        self._arm(ANCHOR_STEP_PREFIX + step_id)

    def _next_due(self) -> _Armed | None:
        return self._armed[0] if self._armed else None

    def _pop_due(self) -> ChannelEvent:
        armed = self._armed.pop(0)
        event = ChannelEvent(
            kind=armed.event.kind,
            digit=armed.event.digit,
            at_ms=armed.due_ms,
        )
        self.delivered.append(event)
        for callback in list(self._subscribers):
            callback(event)
        return event

    # ---- CallChannel ---------------------------------------------------
    async def play(self, audio: bytes, mime: str) -> None:
        self._ensure_started()
        if self.closed:
            raise RuntimeError("通话已结束（hangup/aclose 之后不能再 play）")
        self._arm(ANCHOR_PLAY)
        duration_ms = estimate_duration_ms(audio, mime)
        real_total = duration_ms / self.playback_speed / 1000
        started = self._clock()
        deadline = started + real_total
        played_ms = 0
        interrupted: ChannelEvent | None = None
        self._playing += 1
        try:
            while True:
                now = self._clock()
                due = self._next_due()
                if due is not None:
                    until_ms = due.due_ms - self.virtual_now_ms()
                    if until_ms <= 0:
                        # 打断优先于"刚好播完"：最后一毫秒按下的键也必须上报，不能被吞掉。
                        event = self._pop_due()
                        played_ms = min(duration_ms, self._virtual_since(started))
                        interrupted = event
                        raise PlaybackInterrupted(
                            event.digit,
                            kind=event.kind,
                            at_ms=event.at_ms,
                            played_ms=played_ms,
                        )
                    if now < deadline:
                        wait = min(deadline - now, until_ms / self.playback_speed / 1000)
                        await asyncio.sleep(max(wait, 0.0005))
                        continue
                if now >= deadline:
                    played_ms = duration_ms
                    return
                await asyncio.sleep(max(deadline - now, 0.0005))
        finally:
            self._playing -= 1
            self.played.append(
                PlayedAudio(
                    audio=audio,
                    mime=mime,
                    duration_ms=duration_ms,
                    played_ms=played_ms,
                    interrupted=interrupted,
                )
            )

    async def wait_event(self, timeout_ms: int) -> ChannelEvent:
        self._ensure_started()
        if self.closed:
            return ChannelEvent(EVENT_HANGUP, at_ms=self.virtual_now_ms(), note="closed")
        self._arm(ANCHOR_WAIT)
        real_total = max(0, int(timeout_ms)) / self.playback_speed / 1000
        deadline = self._clock() + real_total
        while True:
            now = self._clock()
            due = self._next_due()
            if due is not None and self._playing == 0:
                until_ms = due.due_ms - self.virtual_now_ms()
                # 先把"已经到期的事件"取走：sleep 的实际粒度比虚拟时间粗得多，
                # 反过来先判超时会把一条早就该到达的按键丢掉。
                if until_ms <= 0:
                    return self._pop_due()
                if now >= deadline:
                    return self._deliver_timeout()
                wait = min(deadline - now, until_ms / self.playback_speed / 1000)
            elif self._playing > 0:
                # 播放期间由 play() 交付事件（barge-in），这里既不抢也不假超时，只是轮询等播放结束。
                if now >= deadline:
                    return self._deliver_timeout()
                wait = min(deadline - now, 0.005)
            else:
                if now >= deadline:
                    return self._deliver_timeout()
                wait = deadline - now
            await asyncio.sleep(max(wait, 0.0005))

    def _deliver_timeout(self) -> ChannelEvent:
        event = ChannelEvent(EVENT_TIMEOUT, at_ms=self.virtual_now_ms())
        self.delivered.append(event)
        for callback in list(self._subscribers):
            callback(event)
        return event

    async def hangup(self) -> None:
        if not self.closed:
            self.hangup_called = True
        self.closed = True

    def subscribe(self, callback: Callable[[ChannelEvent], None]) -> None:
        self._subscribers.append(callback)

    async def aclose(self) -> None:
        self.closed = True
        self._subscribers.clear()
        self._pending.clear()
        self._armed.clear()


__all__ = [
    "ANCHOR_CALL",
    "ANCHOR_PLAY",
    "ANCHOR_STEP_PREFIX",
    "ANCHOR_VALUES",
    "ANCHOR_WAIT",
    "CallChannel",
    "ChannelEvent",
    "DEFAULT_PLAYBACK_SPEED",
    "EVENT_DTMF",
    "EVENT_HANGUP",
    "EVENT_KINDS",
    "EVENT_SILENCE",
    "EVENT_TIMEOUT",
    "MP3_BYTES_PER_MS",
    "PlaybackInterrupted",
    "PlayedAudio",
    "ScriptedEvent",
    "SimulatedChannel",
    "estimate_duration_ms",
]
