"""通话音频落盘（P3a.1）：一句话一个文件，名字可预期，写不下去也不许打断通话。

拿到通话事件的证据端点 `GET /voice/audio/{call_id}/{name}`（契约 §3.9.4）读的是
`<VOICE_EVIDENCE_DIR>/<call_id>/<name>` —— 后端 `voice_evidence_root()` 与本模块用**同一个**环境
变量解析**同一处**目录，所以本模块只管把字节写成确定性的文件名 `play_<NN>.<ext>`：`NN` 从 00 起
按事件流顺序递增，取证的人照着 JSONL 里的 `audio_path` 就能手敲出 URL，不必先 `ls` 一遍猜名字。

四条钉子，每一条都对应一种"证据到手边又没了"的失败：

* **扩展名看魔数，不看 mime**。TTS 的 mime 说 mp3、body 是 wav 时，按 mime 命名会让播放器按 MPEG
  去解一段 RIFF（黑屏/无声）；判不出来就写 `.bin`，并回一个 `ext_guessed=True` 让上层在事件里标
  `audio_path_ext_guessed: true` —— 如实说明比假装知道有用；
* **写盘失败不中断通话**。一通电话的价值是"打完了"，一块音频写不下去只是少一条证据：所有异常都
  收敛成一条 `audio_write_failed` 事件，`play()` 照常进行；
* **先写 .part 再 rename**。写到一半失败时，目录里不许留下一个"看起来完整、其实截断"的
  `play_03.wav` —— 证据链里最坏的形态是假证据；
* **单通总量封顶**（`VOICE_MAX_AUDIO_BYTES`，默认 50MB）。磁盘写满会把同一块盘上的 JSONL 与会话库
  一起拖垮，超限只停写盘（通话继续），并在 `call_end` 里标 `audio_truncated: true`。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

MAGIC_ID3 = b"ID3"
"""带 ID3 标签的 mp3 头（云 TTS 常见）。"""
MAGIC_MP3_SYNC = b"\xff\xfb"
"""MPEG1 Layer3 裸帧同步字（无 ID3 标签的 mp3）。"""
MAGIC_RIFF = b"RIFF"
"""WAV（RIFF 容器）。"""

EXT_MP3 = "mp3"
EXT_WAV = "wav"
EXT_UNKNOWN = "bin"
"""判不出类型时的扩展名：宁可存成 .bin，也不要把未知字节命名成 .mp3 去骗一个播放器。"""

MAX_AUDIO_BYTES_ENV = "VOICE_MAX_AUDIO_BYTES"
DEFAULT_MAX_AUDIO_BYTES = 50 * 1024 * 1024
"""单通电话允许落盘的音频总量上限（默认 50MB，约 8 分钟 mp3 语音）。"""

NAME_TEMPLATE = "play_{index:02d}.{ext}"
"""确定性的文件名：后端 §3.9.4 的白名单是 `[A-Za-z0-9_-]+` 加 `.mp3`/`.wav` 两个后缀。"""

REPO_ROOT = Path(__file__).resolve().parents[3]
"""仓库根：`audio_path` 一律相对它（与 `calls.DEFAULT_EVIDENCE_DIR` 同一套解析）。"""


def max_audio_bytes() -> int:
    """单通总量上限。非法/非正数一律退回默认值（配错不该让整通电话一条音频都不录）。"""
    raw = (os.getenv(MAX_AUDIO_BYTES_ENV) or "").strip()
    if not raw:
        return DEFAULT_MAX_AUDIO_BYTES
    try:
        value = int(float(raw))
    except ValueError:
        return DEFAULT_MAX_AUDIO_BYTES
    return value if value > 0 else DEFAULT_MAX_AUDIO_BYTES


def sniff_extension(audio: bytes) -> tuple[str, bool]:
    """按魔数判扩展名，返回 `(ext, ext_guessed)`。`ext_guessed=True` 表示"这是我猜的"。"""
    head = bytes(audio[:4])
    if head[:3] == MAGIC_ID3 or head[:2] == MAGIC_MP3_SYNC:
        return EXT_MP3, False
    if head == MAGIC_RIFF:
        return EXT_WAV, False
    return EXT_UNKNOWN, True


def as_repo_relative(path: str | Path) -> str:
    """尽量写成"相对仓库根"（如 `.evidence/call/c-1a2b3c4d/play_00.mp3`），跨盘时退回绝对路径。"""
    try:
        return Path(os.path.relpath(Path(path).resolve(), REPO_ROOT)).as_posix()
    except (ValueError, OSError):
        return Path(path).as_posix()


class AudioEvidence:
    """一通电话的音频落盘器：一次 `write()` = 一块 `SpeechChunk`。

    `emit` 是通话层的事件回调（`CallSession._emit`），只用于两条告警（写盘失败/超限），
    本身也被包在 try 里 —— 证据层出问题时，最不该发生的事就是它把通话带崩。
    """

    def __init__(
        self,
        call_id: str,
        root: str | Path,
        *,
        emit: Callable[..., Any] | None = None,
        max_bytes: int | None = None,
    ) -> None:
        self.call_id = call_id
        self.root = Path(root)
        self.emit = emit
        self.max_bytes = max_audio_bytes() if max_bytes is None else max(0, int(max_bytes))
        #: 每块已落盘音频的实话：index / 相对路径 / 属于哪一步 / mime / 字节数 / 扩展名是否猜的。
        self.files: list[dict[str, Any]] = []
        self.written_bytes = 0
        self.truncated = False
        self.failures = 0
        self._index = 0
        self._step: str | None = None

    # ---- 目录/序号 ------------------------------------------------------
    @property
    def directory(self) -> Path:
        """`<evidence>/<call_id>/` —— 后端 `GET /voice/audio/<call_id>/<name>` 找的就是这里。"""
        return self.root / self.call_id

    def begin_step(self, step_id: str) -> None:
        """由通道的 `begin_step` 钩子转发：之后写的文件都算这一步（call_turn 靠它找 audio_path）。"""
        self._step = step_id

    # ---- 落盘 ----------------------------------------------------------
    def write(self, audio: bytes, mime: str) -> str | None:
        """写一块音频，返回相对仓库根的路径；没写成（空/超限/出错）返回 None。**永不抛异常**。"""
        index = self._index
        self._index += 1  # 序号按事件流递增：写失败的那块也占一个位置（缺口本身是信息）
        if not audio:
            return None
        if self.written_bytes + len(audio) > self.max_bytes:
            self._truncate(index, len(audio))
            return None
        ext, guessed = sniff_extension(audio)
        path = self.directory / NAME_TEMPLATE.format(index=index, ext=ext)
        try:
            self._write_file(path, audio)
        except Exception as exc:  # noqa: BLE001 - 写盘链路上的任何异常都不许打断通话
            self.failures += 1
            self._warn(
                "audio_write_failed",
                index=index,
                path=as_repo_relative(path),
                mime=mime,
                bytes=len(audio),
                error=f"{type(exc).__name__}: {exc}"[:300],
            )
            return None
        self.written_bytes += len(audio)
        relative = as_repo_relative(path)
        self.files.append(
            {
                "index": index,
                "path": relative,
                "step_id": self._step,
                "mime": mime,
                "bytes": len(audio),
                "ext": ext,
                "ext_guessed": guessed,
            }
        )
        return relative

    def _write_file(self, path: Path, audio: bytes) -> None:
        """先写 `.part` 再 `os.replace`：失败时目录里不会留下一个"像完整"的截断文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".part")
        try:
            with open(partial, "wb") as handle:
                handle.write(audio)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(partial, path)
        except BaseException:
            try:
                partial.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ---- 查询 ----------------------------------------------------------
    def record_for_step(self, step_id: str) -> dict[str, Any] | None:
        """这一步的**第一块**音频（一句话的开头才是"这一轮到底说了什么"）。没有就返回 None。"""
        for record in self.files:
            if record["step_id"] == step_id:
                return record
        return None

    def describe(self) -> dict[str, Any]:
        """给 call_end 用的一句话事实（文件清单不在这里，它在 JSONL 的 call_turn 里）。"""
        return {
            "audio_dir": as_repo_relative(self.directory),
            "audio_files": len(self.files),
            "audio_bytes": self.written_bytes,
            "audio_truncated": self.truncated,
        }

    # ---- 内部 ----------------------------------------------------------
    def _truncate(self, index: int, size: int) -> None:
        if self.truncated:
            return
        self.truncated = True
        self._warn(
            "audio_truncated",
            limit_bytes=self.max_bytes,
            written_bytes=self.written_bytes,
            dropped_index=index,
            dropped_bytes=size,
        )

    def _warn(self, event: str, **fields: Any) -> None:
        if self.emit is None:
            return
        try:
            self.emit(event, **fields)
        except Exception:  # noqa: BLE001 - 证据层出错不许影响通话
            pass


__all__ = [
    "AudioEvidence",
    "DEFAULT_MAX_AUDIO_BYTES",
    "EXT_MP3",
    "EXT_UNKNOWN",
    "EXT_WAV",
    "MAX_AUDIO_BYTES_ENV",
    "NAME_TEMPLATE",
    "REPO_ROOT",
    "as_repo_relative",
    "max_audio_bytes",
    "sniff_extension",
]
