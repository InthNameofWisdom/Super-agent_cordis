"""通话真的落盘音频 + 整通只有一条 call_end（P3a.1）。

四组用例，每一组问的都是"错了会怎样"：

1. **每块音频都落一个可预期的文件**：`play_<NN>.<ext>`，扩展名按**魔数**（不按 mime），
   `call_turn.audio_path` 指到的文件必须真实存在 —— 事件里有路径，磁盘上就得有字节；
2. **写盘失败不中断通话**：只多一条 `audio_write_failed`，三句话照常播完、通话照常 completed，
   而这种时候 `call_turn` **不许**带 `audio_path`（一个字段都不许指向不存在的文件）；
3. **单通总量封顶**：超限只停写盘（`audio_truncated` 事件 + `call_end.audio_truncated=true`），
   通话继续到 completed；
4. **段结束 ≠ 通话结束**：一次通话的 JSONL 里 `call_end` 恰好 1 条且在最后，`segment_end`
   恰好等于段数（这里是 1 段），不再需要"取最后一条 call_end"那种 workaround。

不联网：TTS 用 `qwen-stub`（离线静音 WAV，无 DashScope key），通道是 `SimulatedChannel`（8× 加速），
证据落在 `tests/` 旁边的私有目录里（沙箱里 OS 临时目录不可用），每个用例结束整个删掉。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
import uuid
from pathlib import Path

import pytest

from plugins.voice import audio_evidence, calls
from plugins.voice.engine.tts import SpeechChunk
from plugins.voice.engine.tts.qwen import SAMPLE_RATE, SAMPLE_WIDTH, SECONDS
from plugins.voice.engine.voice import END_STEP, CallStep, build_script

WORK_ROOT = Path(__file__).resolve().parents[1] / ".test-voice-audio"
SEGMENT_SCRIPT_ID = "plain-three"
#: 一块 qwen-stub 音频的字节数（0.5s 16kHz 16bit + 44 字节 WAV 头）：超限用例按它算预算。
STUB_CHUNK_BYTES = 44 + int(SAMPLE_RATE * SECONDS) * SAMPLE_WIDTH


# --------------------------------------------------------------------------- 夹具/壳
def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def offline_tts(monkeypatch):
    """硬证明：本模块的 TTS 是本机桩，一个字节都不出网。"""
    monkeypatch.setenv("TTS_PROVIDER", "qwen-stub")
    monkeypatch.delenv("TTS_QWEN_STUB_FORBIDDEN", raising=False)
    monkeypatch.delenv(audio_evidence.MAX_AUDIO_BYTES_ENV, raising=False)


@pytest.fixture()
def work_dir() -> Path:
    root = WORK_ROOT / ("w-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def three_step_script():
    """3 段话术：文本里**没有**句末标点，所以一段 = 一块音频（segmenter 不会拆成两句）。"""
    return build_script(
        "plain-three",
        "one",
        [
            CallStep(id="one", text="您好这里是外呼测试一号", next="two"),
            CallStep(id="two", text="请按一二号键里的一个", next="three"),
            CallStep(id="three", text="好的已经记录感谢接听", next=END_STEP),
        ],
    )


@pytest.fixture()
def plain_script(monkeypatch):
    """把三段话术挂进内置清单，走 manager.initiate 的真实路径（不绕过任何编排）。"""
    builtin = calls.BuiltinScript(
        id=SEGMENT_SCRIPT_ID, title="三段话术（无句末标点）", script=three_step_script(), events=()
    )
    monkeypatch.setitem(calls.BUILTIN_SCRIPTS, SEGMENT_SCRIPT_ID, builtin)
    return builtin


def make_manager(root: Path, **kwargs) -> calls.CallManager:
    return calls.CallManager(root=root, speed=8.0, budget_ms=8000, **kwargs)


async def wait_state(session, state: str, timeout: float = 10.0) -> str:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if session.state == state or session.state in calls.TERMINAL_STATES:
            return session.state
        await asyncio.sleep(0.01)
    return session.state


async def drive_call(
    manager: calls.CallManager, *, brief=None, script_id=SEGMENT_SCRIPT_ID, turns=()
):
    """拨一通、跑完话术段（可选再插几句）、挂机；返回 (call_id, session, ended)。"""
    payload = await manager.initiate(
        "+8613800000000", brief or {}, script_id=script_id, session_id="s-owner"
    )
    session = manager.session(payload["call_id"])
    await wait_state(session, calls.STATE_AWAITING)
    for line in turns:
        await manager.continue_call(payload["call_id"], line)
    ended = await manager.end(payload["call_id"])
    session.events.drain()  # 上报线程只记账不发网（本模块没有真后端），等它们落地再断言
    return payload["call_id"], session, ended


def read_events(path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text("utf-8").splitlines() if line.strip()]


def resolve(audio_path: str) -> Path:
    """`audio_path` 相对仓库根；万一跨盘被写成绝对路径也认。"""
    path = Path(audio_path)
    return path if path.is_absolute() else audio_evidence.REPO_ROOT / path


# --------------------------------------------------------------------------- 1. 落盘
def test_every_chunk_lands_on_disk_with_a_predictable_name(work_dir, plain_script):
    async def scenario():
        manager = make_manager(work_dir)
        try:
            return await drive_call(manager)
        finally:
            await manager.aclose()

    call_id, session, ended = run(scenario())

    assert ended["outcome"] == "completed"
    directory = work_dir / call_id
    names = sorted(path.name for path in directory.iterdir())
    assert names == ["play_00.wav", "play_01.wav", "play_02.wav"], names
    for name in names:
        assert (directory / name).read_bytes()[:4] == b"RIFF", "扩展名跟魔数必须一致"
    assert session.audio.written_bytes == sum(
        (directory / name).stat().st_size for name in names
    )

    events = read_events(ended["transcript_path"])
    turns = [item for item in events if item["event"] == "call_turn" and "audio_path" in item]
    assert [Path(item["audio_path"]).name for item in turns] == names, turns
    for item in turns:
        assert not Path(item["audio_path"]).is_absolute(), "audio_path 必须相对仓库根"
        target = resolve(item["audio_path"])
        assert target.is_file(), f"事件里的 audio_path 指不到文件：{item['audio_path']}"
        assert target.stat().st_size > 44, "只写了个 WAV 头不算写成功"

    end = events[-1]
    assert end["event"] == "call_end"
    assert end["audio_files"] == 3 and end["audio_bytes"] > 0
    assert end["audio_truncated"] is False
    assert "audio_write_failed" not in [item["event"] for item in events]


def test_extension_comes_from_the_magic_number_not_the_mime(work_dir):
    spool = audio_evidence.AudioEvidence("c-1a2b3c4d", work_dir)
    id3 = spool.write(b"ID3\x03\x00\x00\x00", "audio/wav")
    frame = spool.write(b"\xff\xfb\x90\x00payload", "audio/wav")
    riff = spool.write(b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio/mpeg")
    unknown = spool.write(b"\x00\x01\x02\x03\x04", "audio/wav")

    assert Path(id3).name == "play_00.mp3", "ID3 头 → mp3，别看 mime 写着 wav"
    assert Path(frame).name == "play_01.mp3"
    assert Path(riff).name == "play_02.wav", "RIFF 头 → wav，别看 mime 写着 mp3"
    assert Path(unknown).name == "play_03.bin"
    assert [item["ext_guessed"] for item in spool.files] == [False, False, False, True]
    for path in (id3, frame, riff, unknown):
        assert resolve(path).is_file()


def test_an_unknown_audio_format_is_flagged_in_the_event(work_dir):
    """魔数判不出来 → 存 .bin，并在 call_turn 里如实标 audio_path_ext_guessed。"""

    class WeirdPipeline:
        async def speak(self, text, *, voice=None, speed=1.0):
            yield SpeechChunk(
                index=0,
                text=text,
                audio=b"\x00\x01\x02\x03\x04\x05\x06\x07",
                mime="audio/wav",
                latency_ms=1,
                is_last=True,
            )

    async def scenario():
        manager = make_manager(work_dir, pipeline=WeirdPipeline())
        try:
            return await drive_call(
                manager, brief={"goal": "x", "auto_script": False}, script_id=None
            )
        finally:
            await manager.aclose()

    call_id, _session, ended = run(scenario())

    directory = work_dir / call_id
    assert [path.name for path in directory.iterdir()] == ["play_00.bin"]
    events = read_events(ended["transcript_path"])
    turn = next(item for item in events if item["event"] == "call_turn")
    assert Path(turn["audio_path"]).name == "play_00.bin"
    assert turn["audio_path_ext_guessed"] is True


# --------------------------------------------------------------------------- 2. 写盘失败
def test_a_failed_write_never_breaks_the_call(work_dir, plain_script, monkeypatch):
    def explode(self, path: Path, audio: bytes) -> None:
        raise OSError("disk on fire")

    monkeypatch.setattr(audio_evidence.AudioEvidence, "_write_file", explode)

    async def scenario():
        manager = make_manager(work_dir)
        try:
            call_id, session, ended = await drive_call(manager)
            return call_id, session, ended, list(session.channel.inner.played)
        finally:
            await manager.aclose()

    call_id, session, ended, played = run(scenario())

    assert ended["outcome"] == "completed", "写盘失败绝不许改变通话结局"
    assert session.state == calls.STATE_ENDED
    assert not (work_dir / call_id).exists(), "一条都没写成，目录都不该出现"
    assert len(played) == 3, "三句话必须照常播出去（写盘失败只少一条证据）"
    assert session.steps_done == 3, "话术段照样跑完三步"

    events = read_events(ended["transcript_path"])
    failures = [item for item in events if item["event"] == "audio_write_failed"]
    assert len(failures) == 3, [item["event"] for item in events]
    assert all("disk on fire" in item["error"] for item in failures)
    assert all(Path(item["path"]).name.startswith("play_0") for item in failures)

    turns = [item for item in events if item["event"] == "call_turn"]
    assert turns, "转写照样要有"
    assert all("audio_path" not in item for item in turns), "不许指向一个不存在的文件"
    end = events[-1]
    assert end["event"] == "call_end"
    assert end["audio_files"] == 0 and end["audio_truncated"] is False


# --------------------------------------------------------------------------- 3. 磁盘保护
def test_the_audio_budget_stops_writing_but_not_the_call(work_dir, plain_script, monkeypatch):
    # 预算 = 一块 + 一点余量：第二块就超，于是只写成 play_00。
    monkeypatch.setenv(audio_evidence.MAX_AUDIO_BYTES_ENV, str(STUB_CHUNK_BYTES + 100))

    async def scenario():
        manager = make_manager(work_dir)
        try:
            return await drive_call(manager)
        finally:
            await manager.aclose()

    call_id, session, ended = run(scenario())

    assert ended["outcome"] == "completed", "超限只停写盘，不许把通话打短"
    directory = work_dir / call_id
    names = sorted(path.name for path in directory.iterdir())
    assert names == ["play_00.wav"], names
    assert session.audio.written_bytes <= STUB_CHUNK_BYTES + 100

    events = read_events(ended["transcript_path"])
    truncated = [item for item in events if item["event"] == "audio_truncated"]
    assert len(truncated) == 1, "超限只报一次，不是每块都报"
    assert truncated[0]["limit_bytes"] == STUB_CHUNK_BYTES + 100
    turns = [item for item in events if item["event"] == "call_turn"]
    assert [item.get("audio_path") for item in turns].count(None) == 2, turns
    end = events[-1]
    assert end["event"] == "call_end"
    assert end["audio_truncated"] is True
    assert end["outcome"] == "completed"


# --------------------------------------------------------------------------- 4. 唯一 call_end
def test_a_call_has_one_call_end_and_one_segment_end_per_segment(work_dir, plain_script):
    async def scenario():
        manager = make_manager(work_dir)
        try:
            return await drive_call(manager, turns=["我再补一句",])
        finally:
            await manager.aclose()

    call_id, _session, ended = run(scenario())

    events = read_events(ended["transcript_path"])
    names = [item["event"] for item in events]
    assert names.count("call_end") == 1, names
    assert names[-1] == "call_end", "整通结束必须是最后一条"
    # 段 = 一次话术段 run；模型驱动的那几句走 logger=None，不进 JSONL，所以这里恰好 1 条。
    segments = [item for item in events if item["event"] == "segment_end"]
    assert len(segments) == 1, names
    assert segments[0]["steps"] == ["one", "two", "three"]
    assert "transcript_path" not in segments[0], "段结束不许冒充整通结束"
    end = events[-1]
    assert end["transcript_path"].endswith(f"{call_id}.jsonl")
    assert end["duration_ms"] >= 0
    # 模型插播的那一句也落了盘：它是 play_03（证据里既然有它，就说明模型那一路没被落下）。
    assert (work_dir / call_id / "play_03.wav").is_file()
