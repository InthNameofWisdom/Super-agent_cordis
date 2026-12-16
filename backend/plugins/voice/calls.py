"""通话会话管理器：进程内字典 + 每通电话一个后台 asyncio.Task（MCP 插件的执行层）。

一通电话 = 一个 CallSession = 一个后台任务，跑在 `RehearsalRunner` 上，通道是 `SimulatedChannel`
（本地模拟播放/按键/挂机），没有电话账号也能把整条链路跑通。事件逐行写
`.evidence/call/<call_id>.jsonl`（契约 §3.9 `call_end.transcript_path` 指向它）。

## 一通电话的两段

1. **话术段**：内置话术（`BUILTIN_SCRIPTS`）交给 `RehearsalRunner` 从头跑到尾 —— 开场白、等按键、
   分支、重试、挂机全在这一段里，和 `scripts/verify_call_rehearsal.py` 跑的是同一条路径。
   `brief["auto_script"] = false` 时跳过这一段，只念开场白，把整通电话交给模型驱动。
2. **回合段**：模型用 `continue_call(call_id, text)` 一句一句往下说。每句是一次"单步话术"跑
   `RehearsalRunner`，播完才返回，所以是**半双工**：说的时候不听、听的时候不说。

## 为什么需要一个 `_DeferredHangupChannel`

`RehearsalRunner.run()` 收尾时一定调 `channel.hangup()`（它认为一次 run 就是一次通话），而
`SimulatedChannel.hangup()` 之后 `play()` 直接抛"通话已结束"。本模块一次 run 只是**一段**，
所以这层包装把 hangup/aclose 记成"本段结束"，真正的挂机由 `_finish()` 调 `real_hangup()`。
这是本模块唯一一处对传输层语义的"推迟"，别的地方一行都没改。

## 步进条件（它决定了时间语义）

通话只在**事件循环被驱动时**推进；本插件把循环放在独立线程里（见 `server.py`），所以墙钟时间照走。

硬约束：

* 同时最多 `MAX_CONCURRENT_CALLS = 3` 通，第 4 通返回结构化错误 `too_many_calls`，**不排队**；
* `call_id` 形如 `c-<8hex>`；
* 一切异常收敛成 `outcome="error"` + `error` 字段，后台任务绝不把异常抛回 stdio 循环；
* 通话事件（`call_start` / 每轮 `call_turn` / `call_end`）**尽力**上报到后端
  `POST /internal/call-events`（契约 v1.8.1），只发白名单字段、只发给本会话，
  失败静默且永不阻塞音频。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .approval import brief_hash, normalize_number
from .audio_evidence import AudioEvidence
from .engine.tts import LruTtsCache, TtsPipeline, get_tts_provider
from .engine.voice import (
    END_STEP,
    OUTCOME_COMPLETED,
    OUTCOME_ERROR,
    OUTCOME_HUNG_UP,
    OUTCOME_TIMEOUT,
    CallLogger,
    CallScript,
    CallStep,
    RehearsalRunner,
    SimulatedChannel,
    build_script,
    call_log_path,
)

MAX_CONCURRENT_CALLS = 3
"""契约之外的产品口径：单进程最多 3 通并发。超出直接拒绝，不排队 —— 排队会让模型以为拨出去了。"""

KEEP_TERMINAL_SESSIONS = 16
"""已结束的通话保留多少条（给 call_status/end_call 事后查询），超出的按创建时间淘汰。"""

CALL_ID_RE = re.compile(r"^c-[0-9a-f]{8}$")
TRANSCRIPT_TAIL = 6

STATE_DIALING = "dialing"
STATE_SPEAKING = "speaking"
STATE_AWAITING = "awaiting"
STATE_ENDED = "ended"
STATE_ERROR = "error"
TERMINAL_STATES = (STATE_ENDED, STATE_ERROR)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EVIDENCE_DIR = REPO_ROOT / ".evidence" / "call"

EVIDENCE_ENV = "VOICE_EVIDENCE_DIR"
PLAYBACK_SPEED_ENV = "VOICE_PLAYBACK_SPEED"
MAX_CALL_SECONDS_ENV = "VOICE_MAX_CALL_SECONDS"
TURN_WAIT_SECONDS_ENV = "VOICE_TURN_WAIT_SECONDS"

DEFAULT_PLAYBACK_SPEED = 8.0
DEFAULT_MAX_CALL_SECONDS = 600.0
DEFAULT_TURN_WAIT_SECONDS = 30.0
DEFAULT_STEP_TIMEOUT_MS = 1500
DEFAULT_SCRIPT_ID = "confirm-appointment"


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def evidence_dir(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root)
    raw = (os.getenv(EVIDENCE_ENV) or "").strip()
    return Path(raw) if raw else DEFAULT_EVIDENCE_DIR


def playback_speed() -> float:
    value = _env_float(PLAYBACK_SPEED_ENV, DEFAULT_PLAYBACK_SPEED)
    return value if value > 0 else DEFAULT_PLAYBACK_SPEED


def max_call_ms() -> int:
    return max(1, int(_env_float(MAX_CALL_SECONDS_ENV, DEFAULT_MAX_CALL_SECONDS) * 1000))


def turn_wait_seconds() -> float:
    return max(1.0, _env_float(TURN_WAIT_SECONDS_ENV, DEFAULT_TURN_WAIT_SECONDS))


def new_call_id() -> str:
    return "c-" + uuid.uuid4().hex[:8]


# ---------------------------------------------------------------- 事件上报（契约 v1.8.1）
CALL_EVENTS_ENV = "CALL_EVENTS_URL"
DEFAULT_CALL_EVENTS_URL = "http://127.0.0.1:8000/internal/call-events"
REPORT_TIMEOUT_SECONDS = 1.5
#: 后端 `POST /internal/call-events` 的白名单（多一个字段就是整条 422），本模块在**发出前**先按它
#: 过滤：`_emit` 里的 script_id / digits / brief_hash 之类一个都不许出现在上报体里。
REPORT_FIELDS = (
    "call_id",
    "role",
    "text",
    "at_ms",
    "audio_path",
    "outcome",
    "duration_ms",
    "transcript_path",
)
#: 令牌没有 `sid`（v1.8.1 之前签发的旧令牌）时的标注值：不上报，只在 JSONL 与返回值里如实说明。
NOT_REPORTED_NO_SID = "missing_sid"


def call_events_url() -> str:
    raw = (os.getenv(CALL_EVENTS_ENV) or "").strip()
    return raw or DEFAULT_CALL_EVENTS_URL


def post_call_event(
    url: str, payload: Mapping[str, Any], *, timeout: float = REPORT_TIMEOUT_SECONDS
) -> bool:
    """一次同步 POST，返回"送出去了没有"。**任何**异常都吞掉并返回 False。

    为什么是 urllib 而不是 httpx：这里只需要"把 200 字节推给本机 127.0.0.1"，多一个客户端库就多
    一层超时/连接池语义要维护；而 urllib 的失败面小到可以整段 try 掉。
    """
    try:
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url, data=body, method="POST", headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 本机固定 URL
            response.read()
        return True
    except Exception:
        return False


class CallEventReporter:
    """把一通电话的 `call_start` / `call_turn` / `call_end` 送回后端（契约 §3.9.3 v1.8.1）。

    三条硬约束，每一条都对应一个会毁掉通话的失败模式：

    * **不阻塞**：POST 走 daemon 线程 —— 通话是半双工实时音频，一次 1.5s 的上报超时正好能把
      "实时"变成"卡顿"；
    * **不冒泡**：线程里任何异常都吞掉（死端口、后端没起、DNS 挂），后端离线不许让电话打不出去；
    * **不写 stdout**：MCP 的协议通道就是 stdout，一个字节多写都可能让客户端解析崩掉。

    没有 `sid` 就**一条都不发**（`enabled` 为 False）：会话归属不明的通话事件只能落在一个随机的
    SSE 流里，那比不上报更糟 —— 会把 A 的通话播给 B 看。
    """

    def __init__(
        self,
        session_id: str | None,
        call_id: str,
        *,
        url: str | None = None,
        timeout: float = REPORT_TIMEOUT_SECONDS,
        sender: Callable[..., bool] | None = None,
    ) -> None:
        self.call_id = call_id
        clean = session_id.strip() if isinstance(session_id, str) else ""
        self.session_id: str | None = clean or None
        self.url = url if url is not None else call_events_url()
        self.timeout = timeout
        self._send = sender or post_call_event
        #: 真正发出去的白名单载荷（全部是白名单字段，不含密钥），验收与测试据此断言。
        self.sent: list[dict[str, Any]] = []
        self.skipped = 0
        self._threads: list[threading.Thread] = []

    @property
    def enabled(self) -> bool:
        return bool(self.session_id and self.url)

    @property
    def missing_sid(self) -> bool:
        return self.session_id is None

    def build(self, event: str, **fields: Any) -> dict[str, Any] | None:
        """按白名单拼一个上报体；没有 `sid` 时返回 None（不上报）。"""
        if not self.enabled:
            return None
        body: dict[str, Any] = {
            "session_id": self.session_id,
            "call_id": self.call_id,
            "event": event,
        }
        for name, value in fields.items():
            if name in REPORT_FIELDS and name not in body and value is not None:
                body[name] = value
        return body

    def emit(self, event: str, **fields: Any) -> dict[str, Any] | None:
        """尽力上报一条；永远不抛、永远不阻塞调用方。"""
        body = self.build(event, **fields)
        if body is None:
            self.skipped += 1
            return None
        self.sent.append(body)
        try:
            thread = threading.Thread(
                target=self._worker,
                args=(body,),
                name=f"call-event-{self.call_id}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
            if len(self._threads) > 64:  # 一通长电话会攒很多短命线程，定期把已经结束的扔掉
                self._threads = [item for item in self._threads if item.is_alive()]
        except Exception:
            # 线程都起不来（极端资源耗尽）也算"尽力过"：通话继续。
            pass
        return body

    def _worker(self, body: dict[str, Any]) -> None:
        try:
            self._send(self.url, body, timeout=self.timeout)
        except Exception:
            pass

    def drain(self, timeout: float = 5.0) -> None:
        """等手上的上报发完。只给验收/测试用，通话路径永不调用它。"""
        for thread in list(self._threads):
            try:
                thread.join(timeout)
            except Exception:
                pass
        self._threads = [item for item in self._threads if item.is_alive()]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------- 错误
class CallError(Exception):
    """通话层的结构化错误。code 进 MCP 的 error.code，message 给人看。"""

    code = "call_error"

    def __init__(self, message: str, *, code: str | None = None, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.extra: dict[str, Any] = extra

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message, **self.extra}}


class CallLimitError(CallError):
    code = "too_many_calls"


class UnknownCallError(CallError):
    code = "unknown_call"


class CallEndedError(CallError):
    code = "call_ended"


class UnknownScriptError(CallError):
    code = "unknown_script"


class BadArgumentError(CallError):
    code = "bad_argument"


# --------------------------------------------------------------------------- 内置话术
class _Soft(dict):
    """渲染话术模板：缺的占位符留空，绝不让一句缺字段把整通电话打崩。"""

    def __missing__(self, key: str) -> str:
        return ""


@dataclass(frozen=True, slots=True)
class BuiltinScript:
    """一套内置话术 + 它的模拟对端事件（演练用的"对方"）。"""

    id: str
    title: str
    script: CallScript
    events: tuple[tuple[Any, ...], ...] = ()

    @property
    def steps(self) -> int:
        return len(self.script.steps)

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "steps": self.steps,
            "start_id": self.script.start_id,
            "step_ids": [step.id for step in self.script.steps],
            "waits_for_dtmf": [step.id for step in self.script.steps if step.wait_for == "dtmf"],
            "opening": self.script.steps[0].text,
        }


def _script_confirm_appointment() -> CallScript:
    return build_script(
        "confirm-appointment",
        "greet",
        [
            CallStep(id="greet", text="您好，这里是智能外呼中心。{goal}"),
            CallStep(
                id="menu",
                text="按 1 确认{when}上门，按 2 改为其他时间。",
                wait_for="dtmf",
                timeout_ms=DEFAULT_STEP_TIMEOUT_MS,
                retry=1,
                on_dtmf={"1": "confirm", "2": "reschedule"},
                on_retry_exhausted="wrapup",
            ),
            CallStep(id="confirm", text="好的，已为您确认{when}上门，稍后会发短信给您。", next=END_STEP),
            CallStep(id="reschedule", text="好的，稍后会有同事与您联系改期。", next=END_STEP),
            CallStep(id="wrapup", text="没有听到您的按键，我先结束这通电话，稍后同事会再联系您。", next=END_STEP),
        ],
    )


def _script_delivery_notice() -> CallScript:
    return build_script(
        "delivery-notice",
        "notice",
        [
            CallStep(id="notice", text="您好，这里是配送中心。{goal}{items_note}"),
            CallStep(
                id="ack",
                text="如果{when}方便收货，请按 1 确认。",
                wait_for="dtmf",
                timeout_ms=DEFAULT_STEP_TIMEOUT_MS,
                retry=0,
                on_dtmf={"1": "thanks"},
                on_retry_exhausted="thanks",
            ),
            CallStep(id="thanks", text="好的，已记录，感谢接听。", next=END_STEP),
        ],
    )


def _script_followup_check() -> CallScript:
    return build_script(
        "followup-check",
        "greet",
        [
            CallStep(id="greet", text="您好，我是售后回访助手。{goal}"),
            CallStep(
                id="score",
                text="按 1 表示满意，按 2 表示不满意。",
                wait_for="dtmf",
                timeout_ms=DEFAULT_STEP_TIMEOUT_MS,
                retry=1,
                on_dtmf={"1": "happy", "2": "unhappy"},
                on_retry_exhausted="wrapup",
            ),
            CallStep(id="happy", text="谢谢您的肯定，我们会继续努力。", next=END_STEP),
            CallStep(id="unhappy", text="很抱歉给您带来不便，稍后会有专员与您联系。", next=END_STEP),
            CallStep(id="wrapup", text="没有听到您的按键，打扰了，再见。", next=END_STEP),
        ],
    )


BUILTIN_SCRIPTS: dict[str, BuiltinScript] = {
    "confirm-appointment": BuiltinScript(
        id="confirm-appointment",
        title="预约确认（等按键 → 确认 / 改期 / 无人按键收尾）",
        script=_script_confirm_appointment(),
        events=(("dtmf", "1", 200, "step:menu"),),
    ),
    "delivery-notice": BuiltinScript(
        id="delivery-notice",
        title="投递通知（播报 → 按键确认收货时间）",
        script=_script_delivery_notice(),
        events=(("dtmf", "1", 200, "step:ack"),),
    ),
    "followup-check": BuiltinScript(
        id="followup-check",
        title="售后回访（满意度按键 1/2 分支）",
        script=_script_followup_check(),
        events=(("dtmf", "2", 200, "step:score"),),
    ),
}


def list_scripts() -> list[dict[str, Any]]:
    """内置话术清单（`list_scripts` 工具直接返回它）。"""
    return [BUILTIN_SCRIPTS[key].describe() for key in BUILTIN_SCRIPTS]


def describe_script(script_id: str | None) -> BuiltinScript:
    resolved = (script_id or DEFAULT_SCRIPT_ID).strip() or DEFAULT_SCRIPT_ID
    found = BUILTIN_SCRIPTS.get(resolved)
    if found is None:
        raise UnknownScriptError(
            f"没有内置话术 {resolved!r}（可用：{sorted(BUILTIN_SCRIPTS)}）",
            available=sorted(BUILTIN_SCRIPTS),
        )
    return found


def render_template(text: str, brief: Any, to: str) -> str:
    """把 `{goal}/{items}/{when}/{to}` 填进话术文本。brief 缺字段就留空，不抛异常。"""
    payload = brief if isinstance(brief, dict) else {}
    items = payload.get("items")
    if isinstance(items, (list, tuple)):
        joined = "、".join(str(item) for item in items if str(item).strip())
    else:
        joined = str(items or "").strip()
    context = _Soft(
        {
            "goal": str(payload.get("goal") or "").strip(),
            "items": joined,
            "items_note": f"（件数：{joined}）" if joined else "",
            "when": str(payload.get("when") or "").strip() or "您预约的时间",
            "to": to,
        }
    )
    try:
        return text.format_map(context).strip()
    except (KeyError, IndexError, ValueError):
        # 模板里写了 {x!r} 之类的怪东西：原样返回，别让格式串把一通电话打崩
        return text


def opening_text_for(builtin: BuiltinScript, brief: Any, to: str) -> str:
    return render_template(builtin.script.steps[0].text, brief, to)


# --------------------------------------------------------------------------- 通道包装
class _DeferredHangupChannel:
    """把 `SimulatedChannel` 的"一次 run = 一次通话"改成"一段 = 一段通话"（见模块头）。

    顺便在这里接上音频落盘：`play()` 是**唯一**一处"这一块音频要出去了"的必经之路，runner 与
    模型逐句播报都从它过，所以在它前面写盘不需要给编排层加任何参数，也不会漏掉任何一块。
    """

    def __init__(self, inner: SimulatedChannel, audio: AudioEvidence | None = None) -> None:
        self.inner = inner
        self.audio = audio
        self.hangups = 0
        self.acloses = 0

    async def play(self, audio: bytes, mime: str) -> None:
        if self.audio is not None:
            # 先落盘再播：写盘失败在 AudioEvidence 内部收敛成一条 warning，绝不打断这一句。
            self.audio.write(audio, mime)
        await self.inner.play(audio, mime)

    async def wait_event(self, timeout_ms: int) -> Any:
        return await self.inner.wait_event(timeout_ms)

    async def hangup(self) -> None:
        self.hangups += 1

    def subscribe(self, callback: Callable[..., Any]) -> None:
        self.inner.subscribe(callback)

    async def aclose(self) -> None:
        self.acloses += 1

    def begin_step(self, step_id: str) -> None:
        if self.audio is not None:
            self.audio.begin_step(step_id)
        hook = getattr(self.inner, "begin_step", None)
        if hook is not None:
            hook(step_id)

    async def real_hangup(self) -> None:
        try:
            await self.inner.hangup()
        except Exception:
            # 挂机失败不该改变"这通电话已经结束"的事实
            pass

    @property
    def closed(self) -> bool:
        return bool(self.inner.closed)


class _SharedLogger:
    """把 `CallLogger.start()` 的"重开文件"压成"沿用"：一段 run 不该把前一段的证据清掉。

    `CallLogger.start()` 会 `open(..., "w")` 并重置相对时钟（一次 run 一份证据的设计）；本模块
    一通电话只有**一个** JSONL、逐段追加，所以这里的 start/close 都是空操作，只有 emit 落地。
    """

    def __init__(self, inner: CallLogger) -> None:
        self.inner = inner

    @property
    def path(self) -> Path | None:
        return self.inner.path

    def start(self, call_id: str) -> Path | None:
        return self.inner.path

    def close(self) -> None:
        return None

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.inner.emit(event, **fields)


# --------------------------------------------------------------------------- 会话
@dataclass(slots=True)
class Turn:
    """转写里的一行。role=assistant 是我方说的，merchant 是模拟对端（按键/挂机）。"""

    role: str
    text: str
    at_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {"role": self.role, "text": self.text, "at_ms": self.at_ms}


@dataclass(slots=True)
class _Item:
    """注入队列里的一项：speak（说一句）或 end（收尾，可带最后一句告别）。"""

    kind: str
    text: str | None = None
    future: "asyncio.Future[bool] | None" = None


class CallSession:
    """一通电话。所有公开协程都由 `CallManager` 在同一个事件循环里驱动。"""

    def __init__(
        self,
        *,
        call_id: str,
        to: str,
        brief: Any,
        builtin: BuiltinScript,
        opening_text: str,
        pipeline: Any,
        evidence: Path,
        speed: float,
        budget_ms: int,
        auto_script: bool,
        session_id: str | None = None,
        reporter: CallEventReporter | None = None,
    ) -> None:
        self.call_id = call_id
        self.session_id = (session_id or "").strip() or None
        # 契约 v1.8.1：通话事件落到"发起这次外呼的会话"。没有 sid 就没有归属，于是这个 reporter
        # 一条都不发（见 CallEventReporter.enabled）。
        self.events = reporter or CallEventReporter(self.session_id, call_id)
        self.to = to
        self.brief = brief if isinstance(brief, dict) else {}
        self.builtin = builtin
        # 每一句都过一遍模板渲染：只渲染开场白的话，后面几步会照着念出字面的 "{when}"。
        self.script = CallScript(
            id=builtin.script.id,
            steps=tuple(
                replace(
                    step,
                    text=opening_text if index == 0 else render_template(step.text, brief, to),
                )
                for index, step in enumerate(builtin.script.steps)
            ),
            start_id=builtin.script.start_id,
        )
        self.opening_text = opening_text
        self.pipeline = pipeline
        self.speed = speed
        self.budget_ms = budget_ms
        self.auto_script = auto_script
        self.brief_hash = brief_hash(self.brief)

        self.state = STATE_DIALING
        self.outcome: str | None = None
        self.error: str | None = None
        self.digits: list[str] = []
        self.steps_done = 0
        self.transcript: list[Turn] = []
        self.turns_played = 0
        self.duration_ms = 0
        self.created_epoch = time.time()
        self.last_event_at = _now_iso()

        self.evidence = Path(evidence)
        self.transcript_path = call_log_path(call_id, self.evidence)
        self.logger = CallLogger(log_dir=self.evidence)
        # 音频落在 <evidence>/<call_id>/ —— 后端 GET /voice/audio 读的正是这一处（同一个环境变量）。
        self.audio = AudioEvidence(call_id, self.evidence, emit=self._emit)
        self.channel = _DeferredHangupChannel(
            SimulatedChannel(builtin.events, playback_speed=speed), audio=self.audio
        )
        self._queue: "asyncio.Queue[_Item]" = asyncio.Queue()
        self._done = asyncio.Event()
        self._started = time.perf_counter()
        self.task: "asyncio.Task[None] | None" = None

    # ---- 只读视图 ------------------------------------------------------
    @property
    def active(self) -> bool:
        return self.state not in TERMINAL_STATES

    def elapsed_ms(self) -> int:
        return int(round((time.perf_counter() - self._started) * 1000))

    def status(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "state": self.state,
            "to": self.to,
            "script_id": self.builtin.id,
            "script_title": self.builtin.title,
            "steps_done": self.steps_done,
            "digits": list(self.digits),
            "last_event_at": self.last_event_at,
            "outcome": self.outcome,
            "duration_ms": self.elapsed_ms() if self.active else self.duration_ms,
            "transcript_path": str(self.transcript_path),
        }

    def turn_payload(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "status": self.state,
            "state": self.state,
            "awaiting": self.state == STATE_AWAITING,
            "transcript_tail": [turn.as_dict() for turn in self.transcript[-TRANSCRIPT_TAIL:]],
            "steps_done": self.steps_done,
            "digits": list(self.digits),
            "last_event_at": self.last_event_at,
            "outcome": self.outcome,
            "transcript_path": str(self.transcript_path),
        }

    # ---- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        self.logger.start(self.call_id)
        self._emit(
            "call_start",
            to=self.to,
            script_id=self.builtin.id,
            brief_hash=self.brief_hash,
            mode="outbound",
            auto_script=self.auto_script,
            opening_text=self.opening_text,
            playback_speed=self.speed,
        )
        # 白名单里没有 to/brief_hash/mode，所以 call_start 只上报 call_id（契约 §3.9.3 的字段清单）。
        self.events.emit("call_start")
        self.task = asyncio.get_running_loop().create_task(self._run(), name=f"voice-call-{self.call_id}")

    # ---- 注入 ----------------------------------------------------------
    async def continue_turn(self, text: str | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """说一句（可选）并回读状态。半双工：本句播完才返回。"""
        if text:
            if not self.active:
                raise CallEndedError(f"通话 {self.call_id} 已结束（state={self.state}），不能再说话。")
            future: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()
            self._queue.put_nowait(_Item(kind="speak", text=text, future=future))
            self._emit("turn_queued", role="assistant", text=text, queue_depth=self._queue.qsize())
            try:
                await asyncio.wait_for(future, timeout if timeout is not None else turn_wait_seconds())
            except (asyncio.TimeoutError, TimeoutError):
                self._emit("turn_wait_timeout", text=text, state=self.state)
        return self.turn_payload()

    async def speak(self, text: str) -> dict[str, Any]:
        """插入一句，不等它播完（fire-and-forget）。"""
        if not self.active:
            raise CallEndedError(f"通话 {self.call_id} 已结束（state={self.state}），不能再说话。")
        self._queue.put_nowait(_Item(kind="speak", text=text))
        self._emit("turn_queued", role="assistant", text=text, queue_depth=self._queue.qsize(), wait=False)
        return {"ok": True, "call_id": self.call_id, "queued": self._queue.qsize(), "state": self.state}

    async def end(self, farewell: str | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        limit = timeout if timeout is not None else (self.budget_ms / 1000.0) + 5.0
        if self.active:
            self._queue.put_nowait(_Item(kind="end", text=farewell))
            try:
                await asyncio.wait_for(self._done.wait(), limit)
            except (asyncio.TimeoutError, TimeoutError):
                self._emit("end_forced", reason="end_call 超时，强制收尾")
                self.outcome = self.outcome or OUTCOME_COMPLETED
                task = self.task
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        return {
            "call_id": self.call_id,
            "outcome": self.outcome or OUTCOME_COMPLETED,
            "duration_ms": self.duration_ms or self.elapsed_ms(),
            "transcript_path": str(self.transcript_path),
            "steps_done": self.steps_done,
            "digits": list(self.digits),
            "state": self.state,
            "error": self.error,
        }

    # ---- 后台任务 ------------------------------------------------------
    async def _run(self) -> None:
        try:
            if self.auto_script:
                self.state = STATE_SPEAKING
                result = await self._run_segment(self.script)
                self.steps_done += len(result.steps)
                self.digits.extend(result.digits)
                # 话术段里我方说的每一句也要作为 call_turn 上报：只报按键的话，前端听到的对话就
                # 只有"对方"半边。at_ms 用"说完的时刻 - 媒体时长"反推开口时刻。
                for step in result.steps:
                    self._emit_turn(
                        "assistant",
                        step.text,
                        max(0, self.elapsed_ms() - step.playback_ms),
                        self.audio.record_for_step(step.step_id),
                    )
                for digit in result.digits:
                    self._record_turn("merchant", f"[按键 {digit}]")
                # 段结束由 runner 自己发 segment_end（RehearsalRunner.run）。这里**不再**重复发一条：
                # 一次 run 只是"一段"，唯一那条 call_end 归 _finish() 发。
                if result.outcome != OUTCOME_COMPLETED:
                    self.outcome = result.outcome
                    if result.outcome == OUTCOME_ERROR:
                        self.state = STATE_ERROR
                        self.error = result.error or "话术段失败"
                    return
            else:
                self.state = STATE_SPEAKING
                await self._play_line(self.opening_text)
                if self.outcome is not None:
                    return

            self.state = STATE_AWAITING
            self._emit("awaiting", steps_done=self.steps_done, transcript_tail=len(self.transcript))
            deadline = time.perf_counter() + self.budget_ms / 1000.0
            while True:
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    self.outcome = OUTCOME_TIMEOUT
                    self.error = f"超过单通最长时长（{self.budget_ms}ms），自动收尾"
                    self._emit("budget_exhausted", budget_ms=self.budget_ms)
                    return
                try:
                    item = await asyncio.wait_for(self._queue.get(), remaining)
                except (asyncio.TimeoutError, TimeoutError):
                    self.outcome = OUTCOME_TIMEOUT
                    self.error = f"超过单通最长时长（{self.budget_ms}ms），自动收尾"
                    self._emit("budget_exhausted", budget_ms=self.budget_ms)
                    return

                if item.kind == "end":
                    if item.text:
                        self.state = STATE_SPEAKING
                        await self._play_line(item.text)
                    self.outcome = self.outcome or OUTCOME_COMPLETED
                    return

                self.state = STATE_SPEAKING
                try:
                    await self._play_line(item.text or "")
                except Exception as exc:
                    if item.future is not None and not item.future.done():
                        item.future.set_exception(exc)
                    raise
                if item.future is not None and not item.future.done():
                    item.future.set_result(True)
                if self.outcome is not None:
                    # 这一句里对方挂机了：不再回到 awaiting
                    return
                self.state = STATE_AWAITING
        except asyncio.CancelledError:
            self.outcome = self.outcome or OUTCOME_COMPLETED
            raise
        except Exception as exc:
            # 后台任务不许把异常抛回 stdio 循环
            self.state = STATE_ERROR
            self.outcome = OUTCOME_ERROR
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit("error", error=self.error)
        finally:
            await self._finish()

    async def _finish(self) -> None:
        await self.channel.real_hangup()
        self.duration_ms = self.elapsed_ms()
        if self.state != STATE_ERROR:
            self.state = STATE_ENDED
        if self.outcome is None:
            self.outcome = OUTCOME_ERROR if self.state == STATE_ERROR else OUTCOME_COMPLETED
        self._emit(
            "call_end",
            outcome=self.outcome,
            duration_ms=self.duration_ms,
            digits=list(self.digits),
            steps_done=self.steps_done,
            transcript_path=str(self.transcript_path),
            error=self.error,
            # 音频落盘的事实一并写在这里：目录、块数、字节数、有没有因为超限停写。
            **self.audio.describe(),
        )
        self.events.emit(
            "call_end",
            outcome=self.outcome,
            duration_ms=self.duration_ms,
            transcript_path=str(self.transcript_path),
        )
        self.logger.close()
        while not self._queue.empty():
            leftover = self._queue.get_nowait()
            if leftover.future is not None and not leftover.future.done():
                leftover.future.set_result(False)
        self._done.set()

    async def _run_segment(self, script: CallScript) -> Any:
        runner = RehearsalRunner(self.pipeline, self.channel, logger=_SharedLogger(self.logger))
        return await runner.run(script, call_id=self.call_id)

    async def _play_line(self, text: str) -> None:
        """把一句话说出去（走一次单步 run，播完才返回）。"""
        if not text.strip():
            return
        self.turns_played += 1
        step_id = f"turn{self.turns_played:02d}"
        script = build_script(
            f"line-{self.turns_played}",
            step_id,
            [CallStep(id=step_id, text=text, next=END_STEP)],
        )
        runner = RehearsalRunner(self.pipeline, self.channel, logger=None)
        result = await runner.run(script, call_id=self.call_id)
        playback_ms = sum(step.playback_ms for step in result.steps)
        self.steps_done += 1
        self._record_turn("assistant", text, self.audio.record_for_step(step_id))
        self._emit(
            "turn_end",
            role="assistant",
            text=text,
            step_id=step_id,
            outcome=result.outcome,
            playback_ms=playback_ms,
            digits=list(result.digits),
            error=result.error,
        )
        if result.digits:
            self.digits.extend(result.digits)
        if result.outcome == OUTCOME_ERROR:
            raise CallError(result.error or "这一句播报失败", code="tts_error")
        if result.outcome == OUTCOME_HUNG_UP:
            self.outcome = OUTCOME_HUNG_UP
            self._record_turn("merchant", "[对方挂机]")

    def _record_turn(self, role: str, text: str, audio: dict[str, Any] | None = None) -> None:
        """转写里的一行 = 一次 `call_turn`。`role`/`text`/`at_ms` 正好是白名单里的三项。"""
        turn = Turn(role, text, self.elapsed_ms())
        self.transcript.append(turn)
        self._emit_turn(turn.role, turn.text, turn.at_ms, audio)

    def _emit_turn(
        self, role: str, text: str, at_ms: int, audio: dict[str, Any] | None = None
    ) -> None:
        """一条 `call_turn` 同时进 JSONL 与上报。

        `audio_path` 只在**真的写着文件**时才出现（相对仓库根），所以"事件里有路径"就等价于
        "磁盘上有那个文件"；扩展名靠猜时额外标 `audio_path_ext_guessed`（只进 JSONL，
        上报白名单里没有它，多一个字段整条 422）。
        """
        fields: dict[str, Any] = {"role": role, "text": text, "at_ms": at_ms}
        if audio is not None:
            fields["audio_path"] = audio["path"]
            if audio.get("ext_guessed"):
                fields["audio_path_ext_guessed"] = True
        self._emit("call_turn", **fields)
        self.events.emit("call_turn", **fields)

    def _emit(self, event: str, **fields: Any) -> None:
        self.last_event_at = _now_iso()
        if event in ("call_start", "call_end") and self.events.missing_sid:
            # 只在两头如实标注：整通电话一条事件都没上报，读 JSONL 的人必须能一眼看出为什么。
            fields.setdefault("events_not_reported", NOT_REPORTED_NO_SID)
        try:
            self.logger.emit(event, **fields)
        except Exception:
            # 证据落盘失败不该中断通话
            pass


# --------------------------------------------------------------------------- 管理器
class CallManager:
    """进程内通话字典 + 并发上限。一个 MCP server 进程一个实例。"""

    def __init__(
        self,
        *,
        root: str | Path | None = None,
        max_concurrent: int = MAX_CONCURRENT_CALLS,
        pipeline: Any = None,
        pipeline_factory: Callable[[], Any] | None = None,
        speed: float | None = None,
        budget_ms: int | None = None,
        keep_terminal: int = KEEP_TERMINAL_SESSIONS,
    ) -> None:
        self.root = evidence_dir(root)
        self.max_concurrent = max(1, int(max_concurrent))
        self.keep_terminal = max(1, int(keep_terminal))
        self._pipeline = pipeline
        self._pipeline_factory = pipeline_factory or _default_pipeline
        self._speed = speed
        self._budget_ms = budget_ms
        self._sessions: dict[str, CallSession] = {}

    # ---- 内省 ----------------------------------------------------------
    def active_sessions(self) -> list[CallSession]:
        return [session for session in self._sessions.values() if session.active]

    def known_ids(self) -> list[str]:
        return sorted(self._sessions)

    def session(self, call_id: Any) -> CallSession:
        key = call_id.strip() if isinstance(call_id, str) else ""
        if not key:
            raise BadArgumentError("call_id 不能为空（形如 c-1a2b3c4d）。")
        found = self._sessions.get(key)
        if found is None:
            raise UnknownCallError(
                f"没有通话 {key}（当前在册：{self.known_ids() or '（空）'}）",
                known=self.known_ids(),
            )
        return found

    def pipeline(self) -> Any:
        if self._pipeline is None:
            self._pipeline = self._pipeline_factory()
        return self._pipeline

    # ---- 工具实现 ------------------------------------------------------
    async def initiate(
        self,
        to: str,
        brief: Any = None,
        opening_text: str | None = None,
        *,
        script_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        number = normalize_number(to)
        if len(number) < 5:
            raise BadArgumentError(f"号码不合法：{to!r}（去掉空格/横线后至少 5 位数字）。")

        running = self.active_sessions()
        if len(running) >= self.max_concurrent:
            raise CallLimitError(
                f"同时最多 {self.max_concurrent} 通通话，当前 {len(running)} 通在跑"
                f"（{', '.join(session.call_id for session in running)}）。请先 end_call 再拨。",
                limit=self.max_concurrent,
                running=len(running),
                call_ids=[session.call_id for session in running],
            )

        payload = brief if isinstance(brief, dict) else {}
        builtin = describe_script(script_id or payload.get("script_id"))
        opening = (opening_text or "").strip() or opening_text_for(builtin, payload, number)
        auto_script = bool(payload.get("auto_script", True))

        call_id = new_call_id()
        while call_id in self._sessions:
            call_id = new_call_id()

        session = CallSession(
            call_id=call_id,
            to=number,
            brief=payload,
            builtin=builtin,
            opening_text=opening,
            pipeline=self.pipeline(),
            evidence=self.root,
            speed=self._speed if self._speed is not None else playback_speed(),
            budget_ms=self._budget_ms if self._budget_ms is not None else max_call_ms(),
            auto_script=auto_script,
            session_id=session_id,
        )
        self._sessions[call_id] = session
        self._reap()
        session.start()
        payload_out = {
            "ok": True,
            "call_id": call_id,
            "to": number,
            "script_id": builtin.id,
            "script_title": builtin.title,
            "steps": builtin.steps,
            "auto_script": auto_script,
            "opening_text": opening,
            "state": session.state,
            "max_concurrent": self.max_concurrent,
            "transcript_path": str(session.transcript_path),
        }
        # 缺 sid = 这通电话的事件一条都不会上报；返回值必须自己说出来，不能让人以为 SSE 里有。
        if session.events.missing_sid:
            payload_out["events_not_reported"] = NOT_REPORTED_NO_SID
        return payload_out

    def status(self, call_id: Any) -> dict[str, Any]:
        return {"ok": True, **self.session(call_id).status()}

    async def continue_call(self, call_id: Any, text: str | None = None) -> dict[str, Any]:
        session = self.session(call_id)
        payload = await session.continue_turn(text)
        return {"ok": True, **payload}

    async def speak(self, call_id: Any, text: str) -> dict[str, Any]:
        session = self.session(call_id)
        if not isinstance(text, str) or not text.strip():
            raise BadArgumentError("speak_to_user 需要非空的 text。")
        return await session.speak(text.strip())

    async def end(self, call_id: Any, farewell: str | None = None) -> dict[str, Any]:
        session = self.session(call_id)
        cleaned = farewell.strip() if isinstance(farewell, str) and farewell.strip() else None
        payload = await session.end(cleaned)
        if session.events.missing_sid:
            payload["events_not_reported"] = NOT_REPORTED_NO_SID
        return {"ok": True, **payload}

    async def aclose(self) -> None:
        for session in list(self._sessions.values()):
            if session.active:
                try:
                    await session.end()
                except Exception:
                    pass
        self._sessions.clear()

    def _reap(self) -> None:
        finished = [session for session in self._sessions.values() if not session.active]
        overflow = len(finished) - self.keep_terminal
        if overflow <= 0:
            return
        finished.sort(key=lambda session: session.created_epoch)
        for session in finished[:overflow]:
            self._sessions.pop(session.call_id, None)


def _default_pipeline() -> Any:
    """真 TTS 流水线：GSVI 默认，`TTS_PROVIDER=qwen-stub` 时是离线静音桩。"""
    return TtsPipeline(get_tts_provider(), cache=LruTtsCache())


__all__ = [
    "BUILTIN_SCRIPTS",
    "BadArgumentError",
    "BuiltinScript",
    "CALL_EVENTS_ENV",
    "CALL_ID_RE",
    "CallEventReporter",
    "CallEndedError",
    "CallError",
    "CallLimitError",
    "CallManager",
    "CallSession",
    "DEFAULT_CALL_EVENTS_URL",
    "DEFAULT_EVIDENCE_DIR",
    "DEFAULT_SCRIPT_ID",
    "NOT_REPORTED_NO_SID",
    "REPORT_FIELDS",
    "REPORT_TIMEOUT_SECONDS",
    "KEEP_TERMINAL_SESSIONS",
    "MAX_CONCURRENT_CALLS",
    "STATE_AWAITING",
    "STATE_DIALING",
    "STATE_ENDED",
    "STATE_ERROR",
    "STATE_SPEAKING",
    "TERMINAL_STATES",
    "Turn",
    "UnknownCallError",
    "call_events_url",
    "post_call_event",
    "UnknownScriptError",
    "describe_script",
    "evidence_dir",
    "list_scripts",
    "max_call_ms",
    "new_call_id",
    "opening_text_for",
    "playback_speed",
    "render_template",
    "turn_wait_seconds",
]
