"""语音事件桥 + 音频只读端点 + 令牌会话归属（契约 v1.8.1 §3.9.3 / §3.9.4）。

四组用例，每一组问的都是"错了会怎样"：

1. **事件必须落在自己的会话里**：`POST /internal/call-events` 投递到 `session_id` 的订阅队列，
   另一个会话的队列一个字节都收不到（不允许广播），会话不存在直接 404；
2. **上报通道不是数据泄漏后门**：白名单之外的字段一律 422，而且 422 只报字段名不报字段值
   （往 `text` 这种**合法**字段里塞密钥是允许的——那是转写内容；但不许被任何响应体回显）；
3. **音频端点拒绝穿越而不是"清洗"**：`..`、编码过的 `..`、绝对路径、不合形状的文件名一律
   400/404，**绝不 200**；
4. **令牌带会话归属**：`sid` 往返（签发→校验）、旧令牌（无 `sid`）仍验签但不上报事件。

不联网：ASGI 直连（httpx.ASGITransport），插件上报打到 127.0.0.1 的死端口或注入的假 sender。
"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import mcp_config, voice_approval
from app.config import Settings
from app.main import CALL_EVENT_FIELDS, create_app

from plugins.voice import approval as plugin_approval
from plugins.voice import calls as plugin_calls

# 仓库内私有目录（这个沙箱里 OS 临时目录不可用，和 test_modes / test_voice_mcp 同一招）。
WORK_ROOT = Path(__file__).resolve().parents[1] / ".test-voice-events"
ALLOWED = ("+8613800000000",)
SECRET = "test-approval-secret"
RATE = 16_000
BAD_PORT_URL = "http://127.0.0.1:1/internal/call-events"


# --------------------------------------------------------------------------- 夹具/壳
def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def work_dir() -> Path:
    root = WORK_ROOT / ("w-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture()
def evidence(monkeypatch) -> Path:
    """音频根：`VOICE_EVIDENCE_DIR` 指到本文件的私有目录（后端端点按请求读这个环境变量）。"""
    root = WORK_ROOT / ("ev-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VOICE_EVIDENCE_DIR", str(root))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def make_settings(**overrides) -> Settings:
    base = dict(
        mode="fake",
        provider="fake",
        model="fake-1",
        tools=("read", "ls", "grep", "find", "mcp"),
        fake_step_delay=0.01,
        heartbeat=5.0,
        turn_timeout=30.0,
        session_ttl=1800.0,
        sweep_interval=3600.0,
        session_persist=False,
    )
    base.update(overrides)
    return Settings(**base)


async def open_app(settings: Settings):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


def wav_bytes(ms: int = 120, rate: int = RATE) -> bytes:
    frames = int(rate * ms / 1000)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


class FakePipeline:
    """假 TTS 流水线（一句一块静音 WAV）。与 test_voice_mcp 的同名替身同样的语义，本文件自带一份，
    免得两个测试文件互相 import 出隐式依赖。"""

    def __init__(self) -> None:
        self.spoken: list[str] = []

    async def speak(self, text: str, *, voice: str | None = None, speed: float = 1.0):
        from plugins.voice.engine.tts import SpeechChunk

        self.spoken.append(text)
        yield SpeechChunk(
            index=0, text=text, audio=wav_bytes(), mime="audio/wav", latency_ms=1, is_last=True
        )


async def wait_state(session, wanted: str, timeout: float = 8.0) -> str:
    import time as _time

    deadline = _time.perf_counter() + timeout
    while _time.perf_counter() < deadline:
        if session.state == wanted:
            return session.state
        if session.state in plugin_calls.TERMINAL_STATES:
            return session.state
        await asyncio.sleep(0.01)
    return session.state


def make_manager(root: Path, pipeline=None) -> "plugin_calls.CallManager":
    return plugin_calls.CallManager(
        root=root, pipeline=pipeline or FakePipeline(), speed=8.0, budget_ms=30_000
    )


# --------------------------------------------------------------------------- 1. 投递：只到自己的会话
def _claim(app, session_id: str) -> asyncio.Queue:
    queue: asyncio.Queue = asyncio.Queue()
    app.state.runtime.registry.streams.register(session_id, queue)
    return queue


def test_a_call_turn_is_delivered_to_its_own_session_only(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            mine = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            other = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            mine_queue, other_queue = _claim(app, mine), _claim(app, other)

            response = await client.post(
                "/internal/call-events",
                json={
                    "session_id": mine,
                    "call_id": "c-1a2b3c4d",
                    "event": "call_turn",
                    "role": "assistant",
                    "text": "您好，我是超市客服。",
                    "at_ms": 1200,
                },
            )

            assert response.status_code == 200, response.text
            assert response.json() == {"delivered": True, "subscribers": 1}
            kind, frame = mine_queue.get_nowait()
            assert kind == "sse"
            assert frame.event == "call_turn"
            assert frame.data == {
                "call_id": "c-1a2b3c4d",
                "role": "assistant",
                "text": "您好，我是超市客服。",
                "at_ms": 1200,
            }, "data 只带白名单字段，session_id/event 已经在外层"
            assert other_queue.empty(), "别的会话一个字节都不该收到（禁止广播）"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_an_unknown_session_is_404_and_delivers_nowhere():
    settings = make_settings(session_persist=False)

    async def scenario():
        app, client = await open_app(settings)
        try:
            queue = _claim(app, "s-someone-else")
            response = await client.post(
                "/internal/call-events",
                json={"session_id": "s-ghost", "call_id": "c-1a2b3c4d", "event": "call_start"},
            )
            assert response.status_code == 404
            assert response.json() == {"detail": "session not found"}
            assert queue.empty(), "没有会话的事件不许被广播给任何别的流"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_a_call_start_without_any_live_stream_still_routes(work_dir: Path):
    """delivered 说的是"已投进该会话的管道"，subscribers 说的是"此刻有几个流在看"——两者都如实。"""
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            response = await client.post(
                "/internal/call-events",
                json={"session_id": sid, "call_id": "c-1a2b3c4d", "event": "call_start"},
            )
            assert response.status_code == 200, response.text
            assert response.json() == {"delivered": True, "subscribers": 0}
        finally:
            await shutdown(app, client)

    run(scenario())


# --------------------------------------------------------------------------- 2. 白名单：多一个字段就是 422
@pytest.mark.parametrize(
    "leak",
    [
        {"audio_bytes": "SUQzBAA...0"},
        {"api_key": "sk-live-should-never-echo"},
        {"transcript": "整段转写"},
        {"query": "13900000000"},
        {"extra_session": "s-should-not-be-echoed", "raw": {"secret": "must-not-echo-this"}},
    ],
)
def test_unknown_fields_are_refused_with_field_name_only(work_dir: Path, leak: dict[str, Any]):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            queue = _claim(app, sid)
            response = await client.post(
                "/internal/call-events",
                json={"session_id": sid, "call_id": "c-1a2b3c4d", "event": "call_turn", **leak},
            )
            assert response.status_code == 422, "多一个字段必须 422，不能静默丢掉"
            detail = response.json()["detail"]
            assert isinstance(detail, list) and detail
            for item in detail:
                assert set(item) == {"type", "field", "error"}, "只报 type/field/error"
                assert item["type"] == "extra_forbidden"
            assert {item["field"] for item in detail} == set(leak)
            for field_name, value in leak.items():
                assert field_name in response.text, "被拒的字段名要报出来"
                flat = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                # 只比对够长的值：单字符值会撞上 "extra_forbidden" 这类固定措辞，那不叫回显。
                if len(flat) >= 8:
                    assert flat not in response.text, "422 绝不回显被拒字段的值"
            assert queue.empty(), "被拒的事件不许投递"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_a_secret_inside_a_whitelisted_field_is_accepted_but_never_echoed(work_dir: Path):
    """合法字段里的内容是转写本身，允许存在；不许被回显的是"额外字段"和任何响应体里的值。"""
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)
    secret = "sk-live-inside-the-transcript"

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            queue = _claim(app, sid)
            response = await client.post(
                "/internal/call-events",
                json={
                    "session_id": sid,
                    "call_id": "c-1a2b3c4d",
                    "event": "call_turn",
                    "role": "merchant",
                    "text": f"对方念出了一串字符 {secret}",
                    "at_ms": 900,
                },
            )
            assert response.status_code == 200, response.text
            assert secret not in response.text, "响应体只有 delivered/subscribers，绝不回显载荷"
            assert set(response.json()) == {"delivered", "subscribers"}
            _, frame = queue.get_nowait()
            assert frame.data["text"].endswith(secret), "合法字段的内容原样进事件"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_an_unknown_event_name_is_422(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            for bad in ("call_chunk", "", "call_start ", "CALL_END"):
                response = await client.post(
                    "/internal/call-events",
                    json={"session_id": sid, "call_id": "c-1a2b3c4d", "event": bad},
                )
                assert response.status_code == 422, (bad, response.text)
                assert [item["field"] for item in response.json()["detail"]] == ["event"]
        finally:
            await shutdown(app, client)

    run(scenario())


@pytest.mark.parametrize(
    "body,field",
    [
        ({"call_id": "c-1a2b3c4d", "event": "call_start"}, "session_id"),
        ({"session_id": "  ", "call_id": "c-1a2b3c4d", "event": "call_start"}, "session_id"),
        ({"session_id": "s-x", "event": "call_start"}, "call_id"),
        ({"session_id": "s-x", "call_id": "c-ZZZZZZZZ", "event": "call_start"}, "call_id"),
        ({"session_id": "s-x", "call_id": "c-1a2b3c4d", "event": "call_turn", "role": "system"}, "role"),
        ({"session_id": "s-x", "call_id": "c-1a2b3c4d", "event": "call_turn", "at_ms": True}, "at_ms"),
        ({"session_id": "s-x", "call_id": "c-1a2b3c4d", "event": "call_end", "duration_ms": -1}, "duration_ms"),
        ({"session_id": "s-x", "call_id": "c-1a2b3c4d", "event": "call_end", "outcome": 5}, "outcome"),
    ],
)
def test_field_level_validation_names_the_field_and_never_the_value(body: dict[str, Any], field: str):
    settings = make_settings(session_persist=False)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/internal/call-events", json=body)
            assert response.status_code == 422, response.text
            errors = response.json()["detail"]
            assert [item["field"] for item in errors] == [field], errors
            for item in errors:
                assert set(item) == {"type", "field", "error"}
        finally:
            await shutdown(app, client)

    run(scenario())


def test_a_non_loopback_client_is_403_before_the_body_is_read():
    settings = make_settings(session_persist=False)

    async def scenario():
        app = create_app(settings)
        await app.state.runtime.start()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 50000)),
            base_url="http://test",
        )
        try:
            # body 故意是坏的：外网连"body 合不合法"都不该知道，403 永远先于 422。
            response = await client.post("/internal/call-events", json={"nonsense": True})
            assert response.status_code == 403
            assert response.json() == {"detail": "loopback only"}
        finally:
            await shutdown(app, client)

    run(scenario())


def test_the_whitelist_is_exactly_the_contract_list():
    assert CALL_EVENT_FIELDS == (
        "session_id",
        "call_id",
        "event",
        "role",
        "text",
        "at_ms",
        "audio_path",
        "outcome",
        "duration_ms",
        "transcript_path",
    )


# --------------------------------------------------------------------------- 3. 音频端点：拒绝穿越
CALL_ID = "c-1a2b3c4d"


def get_audio(path: str):
    """打一次音频端点，返回 (status_code, headers, body_bytes)。"""

    async def scenario():
        app, client = await open_app(make_settings(session_persist=False))
        try:
            response = await client.get(path)
            return response.status_code, dict(response.headers), response.content
        finally:
            await shutdown(app, client)

    return run(scenario())


def test_a_legal_wav_is_served_with_the_right_mime(evidence: Path):
    payload = wav_bytes()
    folder = evidence / CALL_ID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "play_00.wav").write_bytes(payload)

    status, headers, body = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")

    assert status == 200, status
    assert headers["content-type"] == "audio/wav"
    assert body == payload, "返回的就是磁盘上那段字节，不重新编码"


def test_a_legal_mp3_is_served_with_audio_mpeg(evidence: Path):
    folder = evidence / CALL_ID
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "play_01.mp3").write_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00")

    status, headers, _ = get_audio(f"/voice/audio/{CALL_ID}/play_01.mp3")

    assert status == 200, status
    assert headers["content-type"] == "audio/mpeg"


@pytest.mark.parametrize(
    "path",
    [
        # ".." 原样 / URL 编码的 ".." / 编码的分隔符 / 绝对路径 / 反斜杠 / 空字节
        f"/voice/audio/{CALL_ID}/..",
        f"/voice/audio/{CALL_ID}/%2e%2e",
        f"/voice/audio/{CALL_ID}/..%2f..%2fsecret.wav",
        f"/voice/audio/{CALL_ID}/%2Fetc%2Fpasswd",
        f"/voice/audio/{CALL_ID}/C%3A%5Cwindows%5Cwin.ini",
        f"/voice/audio/{CALL_ID}/play%5C00.wav",
        f"/voice/audio/{CALL_ID}/play_00.wav%00.txt",
        f"/voice/audio/..%2f..%2fetc/play_00.wav",
        f"/voice/audio/{CALL_ID}/../../etc/passwd",
    ],
)
def test_path_traversal_is_never_a_200(evidence: Path, path: str):
    # 先在证据根之外放一个真实文件：万一穿越成功，这个用例就必须失败。
    outside = evidence.parent / "secret.wav"
    outside.write_bytes(b"TOP-SECRET")
    try:
        status, _, body = get_audio(path)
        assert status in (400, 404), (path, status)
        assert b"TOP-SECRET" not in body
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "call_id,name",
    [
        ("c-ZZZZZZZZ", "play_00.wav"),
        ("c-1a2b", "play_00.wav"),  # 位数不足（白名单允许 6..16 位，4 位不行）
        ("call-1a2b3c4d", "play_00.wav"),
        (CALL_ID, "play_00.txt"),
        (CALL_ID, "play 00.wav"),
        (CALL_ID, "play_00.WAV"),  # 大写扩展名不在白名单里（扩展名本身就是契约的一部分）
        (CALL_ID, ".wav"),
    ],
)
def test_a_name_outside_the_whitelist_is_400(evidence: Path, call_id: str, name: str):
    status, _, _ = get_audio(f"/voice/audio/{call_id}/{name}")
    assert status == 400, (call_id, name, status)


def test_a_missing_file_is_404(evidence: Path):
    status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_09.wav")
    assert status == 404


def test_a_directory_is_not_a_file(evidence: Path):
    (evidence / CALL_ID / "play_00.wav").mkdir(parents=True)
    status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")
    assert status == 404, "同名目录不是录音文件"


def test_a_file_outside_the_evidence_root_is_unreachable_even_if_it_exists(evidence: Path):
    """根目录外的同名文件不许被读到：白名单 + resolve 二次校验都过了才能 200。"""
    (evidence.parent / "play_00.wav").write_bytes(wav_bytes())
    try:
        status, _, _ = get_audio(f"/voice/audio/{CALL_ID}/play_00.wav")
        assert status == 404, "证据根下没有 CALL_ID/play_00.wav，就是 404"
    finally:
        (evidence.parent / "play_00.wav").unlink(missing_ok=True)


# --------------------------------------------------------------------------- 4. 令牌：sid 往返
def test_sid_survives_the_trip_and_both_implementations_read_it():
    issuer = voice_approval.VoiceApprover(SECRET, allowed_numbers=ALLOWED)
    issued = issuer.issue("s-round-trip", ALLOWED[0], {"goal": "确认订单"})

    mine = issuer.verify(issued["token"], to=ALLOWED[0])
    assert mine["sid"] == "s-round-trip"

    theirs = plugin_approval.verify_token(issued["token"], to=ALLOWED[0], secret=SECRET)
    assert theirs.sid == "s-round-trip", "插件侧必须能读出会话归属，否则它无处上报"
    assert theirs.to == ALLOWED[0] and theirs.brief_hash == issued["brief_hash"]


def test_the_plugin_can_also_mint_a_sid_backend_verifies():
    token = plugin_approval.make_token(SECRET, to=ALLOWED[0], brief={"goal": "x"}, sid="s-from-plugin")
    approver = voice_approval.VoiceApprover(SECRET)
    assert approver.verify(token, to=ALLOWED[0], brief={"goal": "x"})["sid"] == "s-from-plugin"


def test_a_legacy_token_without_sid_still_verifies_on_both_sides():
    legacy = plugin_approval.make_token(SECRET, to=ALLOWED[0], brief={"goal": "旧令牌"})

    grant = plugin_approval.verify_token(legacy, to=ALLOWED[0], secret=SECRET)
    assert grant.sid is None, "旧令牌没有 sid：返回 None，不许猜一个会话出来"

    backend = voice_approval.VoiceApprover(SECRET)
    assert backend.verify(legacy, to=ALLOWED[0], brief={"goal": "旧令牌"})["sid"] is None


def test_a_token_without_sid_warns_on_the_plugin_side(caplog):
    legacy = plugin_approval.make_token(SECRET, to=ALLOWED[0])
    with caplog.at_level("WARNING", logger=plugin_approval.__name__):
        plugin_approval.verify_token(legacy, to=ALLOWED[0], secret=SECRET)
    assert any("sid" in record.getMessage() for record in caplog.records), "缺 sid 必须留一条 warning"


def test_issuing_without_a_session_is_refused():
    with pytest.raises(voice_approval.VoiceApprovalError) as caught:
        voice_approval.VoiceApprover(SECRET).issue("   ", ALLOWED[0], {})
    assert caught.value.code == voice_approval.ERROR_MALFORMED


def test_the_http_endpoint_writes_the_calling_session_into_the_token(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = (await app.state.runtime.registry.get_or_create(None, mode="outbound"))[0].session_id
            response = await client.post(
                f"/agent/{sid}/voice/approval", json={"to": ALLOWED[0], "brief": {"goal": "x"}}
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"token", "expires_at", "to", "brief_hash"}, "契约响应形状不变"
            assert body["token"].startswith("v1.")
            # sid 在令牌里，不在响应体里：前端不需要知道它，插件必须知道。
            grant = plugin_approval.verify_token(body["token"], to=ALLOWED[0], secret=SECRET)
            assert grant.sid == sid
        finally:
            await shutdown(app, client)

    run(scenario())


# --------------------------------------------------------------------------- 5. 插件上报：尽力而为
class RecordingSender:
    """假 sender：只记账，不发网络。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, payload: dict[str, Any], *, timeout: float = 0.0) -> bool:
        self.calls.append({"url": url, "payload": dict(payload), "timeout": timeout})
        return True


def test_the_reporter_sends_only_whitelisted_fields():
    sender = RecordingSender()
    reporter = plugin_calls.CallEventReporter(
        "s-owner", "c-1a2b3c4d", url="http://127.0.0.1:9/never", sender=sender
    )
    assert reporter.emit("call_start", to="+8613800000000", brief_hash="sha256:x", mode="outbound")
    assert reporter.emit(
        "call_turn", role="assistant", text="你好", at_ms=10, digits=["1"], steps_done=3
    )
    assert reporter.emit(
        "call_end",
        outcome="completed",
        duration_ms=100,
        transcript_path=".evidence/call/c-1a2b3c4d.jsonl",
        error=None,
    )
    reporter.drain()

    allowed = {"session_id", "event", "call_id"} | set(plugin_calls.REPORT_FIELDS)
    assert len(sender.calls) == 3
    for call in sender.calls:
        assert set(call["payload"]) <= allowed, call["payload"]
        assert call["payload"]["session_id"] == "s-owner"
        assert call["payload"]["call_id"] == "c-1a2b3c4d"
        assert call["timeout"] == plugin_calls.REPORT_TIMEOUT_SECONDS
    assert sender.calls[0]["payload"] == {
        "session_id": "s-owner",
        "call_id": "c-1a2b3c4d",
        "event": "call_start",
    }, "to/brief_hash/mode 不在白名单里：一个都不许发（多一个就整条 422）"
    assert sender.calls[1]["payload"]["text"] == "你好"
    assert sender.calls[1]["payload"]["at_ms"] == 10
    assert sender.calls[1]["payload"]["role"] == "assistant"
    assert "steps_done" not in sender.calls[1]["payload"]
    assert sender.calls[2]["payload"]["transcript_path"].endswith(".jsonl")
    assert "error" not in sender.calls[2]["payload"], "error 不是白名单字段（发出去就是 422）"


def test_no_sid_means_no_reporting_at_all():
    sender = RecordingSender()
    reporter = plugin_calls.CallEventReporter(
        None, "c-1a2b3c4d", url="http://127.0.0.1:9/never", sender=sender
    )
    assert reporter.missing_sid and not reporter.enabled

    assert reporter.emit("call_start") is None
    assert reporter.emit("call_turn", role="assistant", text="x", at_ms=1) is None
    reporter.drain()

    assert sender.calls == [], "没有 sid 就一条都不发：归属不明的通话事件比不上报更糟"
    assert reporter.sent == [] and reporter.skipped == 2


def test_a_dead_backend_is_silent_and_never_raises():
    payload = {"session_id": "s-1", "call_id": "c-1a2b3c4d", "event": "call_start"}
    # 连接被拒是立刻返回的：这里证明它既不抛异常，也不是在等 1.5s 超时。
    assert plugin_calls.post_call_event(BAD_PORT_URL, payload) is False

    sender_reporter = plugin_calls.CallEventReporter("s-1", "c-1a2b3c4d", url=BAD_PORT_URL)
    assert sender_reporter.emit("call_start") is not None
    sender_reporter.drain()
    assert sender_reporter.sent, "尽力过一次（发出去与否不影响通话）"


def test_a_real_call_reports_start_every_turn_and_end(evidence: Path, monkeypatch):
    seen: list[dict[str, Any]] = []

    def fake_post(url: str, payload: dict[str, Any], *, timeout: float = 0.0) -> bool:
        seen.append(dict(payload))
        return True

    monkeypatch.setattr(plugin_calls, "post_call_event", fake_post)

    async def scenario():
        manager = make_manager(evidence)
        try:
            payload = await manager.initiate(
                "+86 138-0000-0000", {"goal": "确认明天的上门时间"}, session_id="s-owner"
            )
            assert "events_not_reported" not in payload, "有 sid 就不该出现这个标记"
            session = manager.session(payload["call_id"])
            await wait_state(session, plugin_calls.STATE_AWAITING)
            await manager.continue_call(payload["call_id"], "好的，下午三点方便吗？")
            ended = await manager.end(payload["call_id"])
            assert "events_not_reported" not in ended
            session.events.drain()
            return payload["call_id"], ended, session
        finally:
            await manager.aclose()

    call_id, ended, _session = run(scenario())

    events = [item["event"] for item in seen]
    assert events[0] == "call_start"
    assert events[-1] == "call_end"
    assert events.count("call_turn") >= 2, f"开场白与插入的那句都算一轮：{events}"
    assistant_turns = [
        item for item in seen if item["event"] == "call_turn" and item["role"] == "assistant"
    ]
    assert assistant_turns, "话术段里我方说的每一句都要上报，否则前端只看到对方半边"
    assert any("确认明天的上门时间" in item["text"] for item in assistant_turns), assistant_turns
    assert all(item["call_id"] == call_id for item in seen)
    assert all(item["session_id"] == "s-owner" for item in seen), "会话归属必须每一条都带"
    assert seen[-1]["outcome"] == ended["outcome"]
    assert seen[-1]["duration_ms"] >= 0
    assert seen[-1]["transcript_path"].endswith(".jsonl")


def test_without_a_sid_the_call_still_runs_but_reports_nothing(evidence: Path, monkeypatch):
    sent: list[Any] = []
    monkeypatch.setattr(
        plugin_calls, "post_call_event", lambda *args, **kwargs: sent.append(args) or True
    )

    async def scenario():
        manager = make_manager(evidence)
        try:
            payload = await manager.initiate("+86 138-0000-0000", {"goal": "x"})
            assert payload.get("events_not_reported") == plugin_calls.NOT_REPORTED_NO_SID
            session = manager.session(payload["call_id"])
            await wait_state(session, plugin_calls.STATE_AWAITING)
            ended = await manager.end(payload["call_id"])
            assert ended.get("events_not_reported") == plugin_calls.NOT_REPORTED_NO_SID
            session.events.drain()
            assert session.events.sent == []
            return payload["call_id"]
        finally:
            await manager.aclose()

    call_id = run(scenario())

    assert sent == [], "缺 sid 一次上报都不许发"
    lines = [
        json.loads(line)
        for line in (evidence / f"{call_id}.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    start = [item for item in lines if item["event"] == "call_start"][-1]
    # 整通只有一条 call_end（段结束另记 segment_end），所以这里不需要"取最后一条"这种 workaround。
    ends = [item for item in lines if item["event"] == "call_end"]
    assert len(ends) == 1, [item["event"] for item in lines]
    end = ends[0]
    assert lines[-1]["event"] == "call_end"
    assert end["transcript_path"].endswith(f"{call_id}.jsonl")
    assert start["events_not_reported"] == plugin_calls.NOT_REPORTED_NO_SID
    assert end["events_not_reported"] == plugin_calls.NOT_REPORTED_NO_SID
    assert start["call_id"] == call_id
