"""本地外呼演练（Call Rehearsal）：不需要电话账号就能把外呼编排跑通。

    CallScript ──► RehearsalRunner ──► CallChannel
                                          ├─ SimulatedChannel（本期：本地模拟 DTMF / 静音 / 挂机 / 播放）
                                          └─ TwilioMediaChannel（P2：同一协议，只换实现）
                      └──► TtsPipeline.speak()（边播边合成，barge-in 取消在飞合成）

四个模块各司其职：

* `script`     —— 声明式话术 + 校验（错误带位置：第几步、哪个字段、指向哪个不存在的 id）；
* `channel`    —— CallChannel 协议 + SimulatedChannel（可打断、可按 playback_speed 加速）；
* `rehearsal`  —— RehearsalRunner：跑话术、处理分支/重试/barge-in/挂机，产出 CallResult；
* `log`        —— CallResult 的 JSONL 事件流（`.evidence/call/<call_id>.jsonl`，ts_ms 单调不减）。

换传输层的唯一要求：新 channel 满足 CallChannel 的五条语义（play 等播完且可被打断 / wait_event
超时返回 timeout 而不是抛异常 / hangup / subscribe / aclose），语义细节见 `channel.py` 头部
与 docs/sdk-notes.md §21。
"""

from __future__ import annotations

from .channel import (
    ANCHOR_CALL,
    ANCHOR_PLAY,
    ANCHOR_WAIT,
    EVENT_DTMF,
    EVENT_HANGUP,
    EVENT_SILENCE,
    EVENT_TIMEOUT,
    CallChannel,
    ChannelEvent,
    PlaybackInterrupted,
    PlayedAudio,
    ScriptedEvent,
    SimulatedChannel,
    estimate_duration_ms,
)
from .log import CallLogger, call_log_path, load_events
from .rehearsal import (
    OUTCOMES,
    OUTCOME_COMPLETED,
    OUTCOME_ERROR,
    OUTCOME_HUNG_UP,
    OUTCOME_TIMEOUT,
    CallResult,
    CallStepResult,
    RehearsalRunner,
)
from .script import (
    END_STEP,
    WAIT_FOR_DTMF,
    WAIT_FOR_NONE,
    CallScript,
    CallScriptError,
    CallStep,
    build_script,
)

__all__ = [
    "ANCHOR_CALL",
    "ANCHOR_PLAY",
    "ANCHOR_WAIT",
    "CallChannel",
    "CallLogger",
    "CallResult",
    "CallScript",
    "CallScriptError",
    "CallStep",
    "CallStepResult",
    "ChannelEvent",
    "EVENT_DTMF",
    "EVENT_HANGUP",
    "EVENT_SILENCE",
    "END_STEP",
    "EVENT_TIMEOUT",
    "OUTCOMES",
    "OUTCOME_COMPLETED",
    "OUTCOME_ERROR",
    "OUTCOME_HUNG_UP",
    "OUTCOME_TIMEOUT",
    "PlaybackInterrupted",
    "PlayedAudio",
    "RehearsalRunner",
    "ScriptedEvent",
    "SimulatedChannel",
    "WAIT_FOR_DTMF",
    "WAIT_FOR_NONE",
    "build_script",
    "call_log_path",
    "estimate_duration_ms",
    "load_events",
]
