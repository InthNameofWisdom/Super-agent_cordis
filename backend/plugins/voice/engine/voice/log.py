"""把一次外呼演练写成 JSONL 事件流（本地外呼演练 P1 · 观测层）。

一次通话 = 一个 `.evidence/call/<call_id>.jsonl` 文件，每行一个事件、字段固定、ts_ms 单调不减。
为什么是事件流而不是一句总结：出问题时要看的是"第 2 步播到第几毫秒被打断、之后走了哪个分支、
谁等了多久"，一句 `outcome=completed` 什么都证明不了。

事件名固定为：`step_start / step_audio_first / step_end / dtmf / silence / hangup / error / call_turn /
segment_end / audio_write_failed / audio_truncated / call_end`。
每行必带 `ts_ms`（相对通话开始的毫秒，单调不减）、`event`、`call_id`；其余字段按事件类型出现。

`segment_end` 与 `call_end` 不是一回事，别混：一次 `RehearsalRunner.run()` 只有**一段**（话术段或
模型驱动的一句话）—— 段结束记 `segment_end`；整通电话只有**一条** `call_end`，由
`calls.CallSession._finish()` 发，带 `outcome / duration_ms / transcript_path`。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable, Iterable

DEFAULT_EVIDENCE_DIR = Path(".evidence") / "call"

EVENT_STEP_START = "step_start"
EVENT_STEP_AUDIO_FIRST = "step_audio_first"
EVENT_STEP_END = "step_end"
EVENT_DTMF = "dtmf"
EVENT_SILENCE = "silence"
EVENT_TIMEOUT = "timeout"
EVENT_HANGUP = "hangup"
EVENT_ERROR = "error"
EVENT_SEGMENT_END = "segment_end"
"""一段（`RehearsalRunner.run()` 的一次）结束。**不是**通话结束 —— 见 `EVENT_CALL_END`。"""
EVENT_AUDIO_WRITE_FAILED = "audio_write_failed"
"""一块音频没写成（磁盘满/目录不可写）。通话继续，这块音频就少了。"""
EVENT_AUDIO_TRUNCATED = "audio_truncated"
"""单通音频总量触顶（`VOICE_MAX_AUDIO_BYTES`）：从此不再写盘，通话继续。"""
EVENT_CALL_END = "call_end"
"""整通电话结束，一通只有一条（由通话层发，不是 runner）。"""

EVENT_NAMES = (
    EVENT_STEP_START,
    EVENT_STEP_AUDIO_FIRST,
    EVENT_STEP_END,
    EVENT_DTMF,
    EVENT_SILENCE,
    EVENT_TIMEOUT,
    EVENT_HANGUP,
    EVENT_ERROR,
    EVENT_SEGMENT_END,
    EVENT_AUDIO_WRITE_FAILED,
    EVENT_AUDIO_TRUNCATED,
    EVENT_CALL_END,
)


def call_log_path(call_id: str, root: str | Path | None = None) -> Path:
    base = Path(root) if root is not None else DEFAULT_EVIDENCE_DIR
    return base / f"{call_id}.jsonl"


class CallLogger:
    """收集事件到内存，同时（可选）逐行 flush 到 JSONL 文件。

    逐行 flush 是刻意的：演练中途进程被杀，已经发生的事件必须还在磁盘上。
    """

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        log_dir: str | Path | None = None,
        call_id: str | None = None,
        clock: Callable[[], float] = time.perf_counter,
        echo: bool = False,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.log_dir = Path(log_dir) if log_dir is not None else None
        self.call_id = call_id
        self.clock = clock
        self.echo = echo
        self.events: list[dict[str, Any]] = []
        self._t0 = self.clock()
        self._last_ts = 0
        self._handle = None

    # ---- 生命周期 ------------------------------------------------------
    def start(self, call_id: str) -> Path | None:
        """绑定 call_id 并重置相对时钟；给了 path / log_dir 就打开文件（覆盖同名旧证据）。"""
        self.call_id = call_id
        self.events.clear()
        self._t0 = self.clock()
        self._last_ts = 0
        if self.path is None and self.log_dir is not None:
            self.path = call_log_path(call_id, self.log_dir)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = open(self.path, "w", encoding="utf-8", newline="\n")
        return self.path

    def close(self) -> None:
        if self._handle is not None:
            self._handle.flush()
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "CallLogger":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---- 写事件 --------------------------------------------------------
    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        ts = int(round((self.clock() - self._t0) * 1000))
        # 单调不减：同一毫秒内多个事件也不许回退，否则按时间排序就是错的。
        ts = max(ts, self._last_ts)
        self._last_ts = ts
        record: dict[str, Any] = {"ts_ms": ts, "event": event}
        if self.call_id is not None:
            record["call_id"] = self.call_id
        record.update(_jsonable(fields))
        self.events.append(record)
        if self._handle is not None:
            self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._handle.flush()
        if self.echo:
            print(json.dumps(record, ensure_ascii=False))
        return record

    @property
    def last_ts_ms(self) -> int:
        return self._last_ts


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def load_events(path: str | Path) -> list[dict[str, Any]]:
    """读回 JSONL（测试/验收用）。每一行都必须是一个 JSON 对象。"""
    records: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            record = json.loads(text)
            if not isinstance(record, dict):
                raise ValueError(f"{path}:{line_no} 不是 JSON 对象")
            records.append(record)
    return records


__all__ = [
    "CallLogger",
    "DEFAULT_EVIDENCE_DIR",
    "EVENT_AUDIO_TRUNCATED",
    "EVENT_AUDIO_WRITE_FAILED",
    "EVENT_CALL_END",
    "EVENT_DTMF",
    "EVENT_ERROR",
    "EVENT_HANGUP",
    "EVENT_NAMES",
    "EVENT_SEGMENT_END",
    "EVENT_SILENCE",
    "EVENT_STEP_AUDIO_FIRST",
    "EVENT_STEP_END",
    "EVENT_STEP_START",
    "EVENT_TIMEOUT",
    "call_log_path",
    "load_events",
]
