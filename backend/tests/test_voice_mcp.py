"""语音 MCP 插件（P1）单测：授权令牌 / 通话会话管理器 / MCP 协议外壳。

不联网、不起子进程（真起 stdio server 的验收在 `scripts/verify_voice_mcp.py` 里）：

* 与 `tests/test_voice_rehearsal.py` 同一条网络守卫 —— `httpx.AsyncClient` 没注入 MockTransport
  就直接 AssertionError，所以"测试偷偷打了 GSVI"这件事无法发生；
* TTS 用 `FakePipeline`（假 provider，每句 120ms 静音 WAV），通道用 `SimulatedChannel` 且加速 8×，
  所以每个用例都是毫秒级，没有一处真等好几秒；
* 证据文件落在 `tests/` 自己身上（沙箱里 `TEMP` 目录不允许列举，`tmp_path` 用不了），
  用例结束删掉。

覆盖的重点是**分支**，不是成功路径：过期/签名不对/号码不一致/重放/没密钥/没令牌/超并发/
通话已结束/未知 call_id —— 每一条都必须返回结构化错误且不产生副作用。
"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import time
import wave
from pathlib import Path

import httpx
import pytest

from plugins.voice import approval, calls, server
from plugins.voice.engine.tts import SpeechChunk, TtsError

RATE = 16_000
SECRET = "test-approval-secret"


# --------------------------------------------------------------------------- 守卫/夹具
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
def here():
    """证据目录 = tests/ 自己（其余临时目录在沙箱里不可用），用例结束清掉本次产生的文件。

    通话会写两种证据：`c-*.jsonl`（事件流）与 `c-*/`（音频目录），两种都要清。
    """
    base = Path(__file__).resolve().parent
    before = set(base.glob("c-*.jsonl"))
    before_dirs = set(path for path in base.glob("c-*") if path.is_dir())
    yield base
    for path in set(base.glob("c-*.jsonl")) - before:
        path.unlink(missing_ok=True)
    for directory in set(path for path in base.glob("c-*") if path.is_dir()) - before_dirs:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(autouse=True)
def clean_secret(monkeypatch):
    monkeypatch.delenv(approval.SECRET_ENV, raising=False)
    monkeypatch.setenv(approval.SECRET_ENV, SECRET)
    yield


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
    """假 TTS 流水线：一句一块静音 WAV。fail_on 命中的文本抛 TtsError（验证 error 收敛）。"""

    def __init__(self, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.spoken: list[str] = []

    async def speak(self, text: str, *, voice: str | None = None, speed: float = 1.0):
        if self.fail_on and self.fail_on in text:
            raise TtsError(f"假流水线故意失败：{text[:20]}")
        self.spoken.append(text)
        yield SpeechChunk(
            index=0, text=text, audio=wav_bytes(), mime="audio/wav", latency_ms=1, is_last=True
        )


def make_manager(here: Path, pipeline=None, **kwargs) -> calls.CallManager:
    return calls.CallManager(
        root=here,
        pipeline=pipeline or FakePipeline(),
        speed=8.0,
        budget_ms=kwargs.pop("budget_ms", 30_000),
        **kwargs,
    )


async def wait_state(session, wanted, timeout: float = 8.0) -> str:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if session.state == wanted:
            return session.state
        if session.state in calls.TERMINAL_STATES:
            return session.state
        await asyncio.sleep(0.01)
    return session.state


# --------------------------------------------------------------------------- 令牌：编码
def test_token_roundtrip_yields_grant():
    token = approval.make_token(SECRET, to="+8613800000000", brief={"goal": "确认预约"})
    grant = approval.verify_token(token, to="+8613800000000", secret=SECRET)
    assert grant.to == "+8613800000000"
    assert grant.brief_hash == approval.brief_hash({"goal": "确认预约"})
    assert grant.exp > int(time.time())
    assert grant.nonce and len(grant.nonce) >= 8


def test_token_shape_is_v1_payload_sig():
    token = approval.make_token(SECRET, to="+8613800000000", exp=int(time.time()) + 60)
    parts = token.split(".")
    assert len(parts) == 3 and parts[0] == "v1"
    assert "=" not in parts[1] and "=" not in parts[2]  # 两段都不带 padding


def test_brief_hash_is_stable_and_order_insensitive():
    assert approval.brief_hash({"a": 1, "b": 2}) == approval.brief_hash({"b": 2, "a": 1})
    assert approval.brief_hash({"a": 1}) != approval.brief_hash({"a": 2})
    assert approval.brief_hash(None).startswith("sha256:")


def test_normalize_number_keeps_leading_plus():
    assert approval.normalize_number("+86 138-0000-0000") == "+8613800000000"
    assert approval.normalize_number("(86) 138 0000 0000") == "8613800000000"
    assert approval.normalize_number(None) == ""
    assert approval.normalize_number("   ") == ""


# --------------------------------------------------------------------------- 令牌：拒绝
def test_missing_secret_fails_closed():
    token = approval.make_token(SECRET, to="+8613800000000")
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, secret=None)
    assert caught.value.code == approval.CODE_SECRET_MISSING
    with pytest.raises(approval.ApprovalError) as blank:
        approval.verify_token(token, secret="   ")
    assert blank.value.code == approval.CODE_SECRET_MISSING


def test_missing_token():
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(None, secret=SECRET)
    assert caught.value.code == approval.CODE_TOKEN_MISSING
    with pytest.raises(approval.ApprovalError):
        approval.verify_token("   ", secret=SECRET)


@pytest.mark.parametrize(
    "token",
    [
        "v2.abc.def",  # 版本不对
        "v1.abc",  # 段数不够
        "v1..def",  # payload 空
        "v1.abc.",  # 签名空
        "not-a-token",
    ],
)
def test_malformed_tokens(token):
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, secret=SECRET)
    assert caught.value.code in (approval.CODE_TOKEN_MALFORMED, approval.CODE_SIGNATURE_INVALID)


def test_signature_from_another_secret_is_rejected():
    forged = approval.make_token("other-secret", to="+8613800000000")
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(forged, secret=SECRET)
    assert caught.value.code == approval.CODE_SIGNATURE_INVALID


def test_tampered_payload_is_rejected():
    token = approval.make_token(SECRET, to="+8613800000000")
    version, payload_b64, sig = token.split(".")
    payload = json.loads(approval._b64d(payload_b64))
    payload["to"] = "+8613900000000"
    rebuilt = approval._b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(f"{version}.{rebuilt}.{sig}", secret=SECRET)
    assert caught.value.code == approval.CODE_SIGNATURE_INVALID


def test_expired_token():
    token = approval.make_token(SECRET, to="+8613800000000", exp=int(time.time()) - 1)
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, secret=SECRET)
    assert caught.value.code == approval.CODE_EXPIRED


def test_exp_equal_to_now_is_expired():
    now = time.time()
    token = approval.make_token(SECRET, to="+8613800000000", exp=int(now))
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, secret=SECRET, now=now)
    assert caught.value.code == approval.CODE_EXPIRED


def test_to_mismatch_and_format_tolerance():
    token = approval.make_token(SECRET, to="+8613800000000")
    # 同一个号，写法不同：必须通过
    assert approval.verify_token(token, to="+86 138-0000-0000", secret=SECRET).to == "+8613800000000"
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, to="+8613900000000", secret=SECRET)
    assert caught.value.code == approval.CODE_TO_MISMATCH


def test_payload_without_nonce_is_invalid():
    secret = SECRET
    payload_b64 = approval._b64e(
        json.dumps({"to": "+8613800000000", "brief_hash": "sha256:x", "exp": int(time.time()) + 60}).encode()
    )
    token = f"v1.{payload_b64}.{approval.sign(secret, payload_b64)}"
    with pytest.raises(approval.ApprovalError) as caught:
        approval.verify_token(token, secret=secret)
    assert caught.value.code == approval.CODE_PAYLOAD_INVALID


# --------------------------------------------------------------------------- nonce
def test_nonce_is_one_shot():
    nonces = approval.NonceStore()
    token = approval.make_token(SECRET, to="+8613800000000")
    approval.approve(token, to="+8613800000000", secret=SECRET, nonces=nonces)
    with pytest.raises(approval.ApprovalError) as caught:
        approval.approve(token, to="+8613800000000", secret=SECRET, nonces=nonces)
    assert caught.value.code == approval.CODE_NONCE_REUSED
    assert len(nonces) == 1


def test_nonce_not_consumed_when_a_later_check_fails():
    """号码不一致的失败不许烧掉令牌：改对了号码还得能用。"""
    nonces = approval.NonceStore()
    token = approval.make_token(SECRET, to="+8613800000000")
    with pytest.raises(approval.ApprovalError):
        approval.approve(token, to="+8613900000000", secret=SECRET, nonces=nonces)
    assert len(nonces) == 0
    assert approval.approve(token, to="+8613800000000", secret=SECRET, nonces=nonces).to


def test_nonce_lru_evicts_oldest():
    nonces = approval.NonceStore(capacity=2)
    assert nonces.use("a") and nonces.use("b")
    assert nonces.use("c")  # 挤掉 a
    assert len(nonces) == 2
    assert nonces.use("a") is True  # a 已被遗忘，重新算"新鲜"


def test_secret_from_env():
    assert approval.secret_from_env({approval.SECRET_ENV: "  x  "}) == "x"
    assert approval.secret_from_env({approval.SECRET_ENV: "   "}) is None
    assert approval.secret_from_env({}) is None


# --------------------------------------------------------------------------- 话术清单
def test_list_scripts_shape():
    scripts = calls.list_scripts()
    assert len(scripts) == 3
    ids = [item["id"] for item in scripts]
    assert len(set(ids)) == 3
    for item in scripts:
        assert item["id"] and item["title"]
        assert item["steps"] >= 2
        assert item["opening"]
        assert item["start_id"] in item["step_ids"]


def test_describe_script_unknown_lists_available():
    with pytest.raises(calls.UnknownScriptError) as caught:
        calls.describe_script("nope")
    assert caught.value.code == "unknown_script"
    assert "available" in caught.value.extra


def test_render_template_fills_and_tolerates_missing():
    brief = {"goal": "确认预约", "items": ["牛奶", "面包"], "when": "明天上午"}
    text = calls.render_template("您好。{goal}；{items}；{when}；{nope}", brief, "+8613800000000")
    assert "确认预约" in text and "牛奶、面包" in text and "明天上午" in text
    assert "{" not in text and "}" not in text  # {nope} 被替换成空串，不留占位符
    # 带转换符的占位符也走 __missing__（空串再 !r），总之不抛、不留 { }
    assert calls.render_template("原样 {bad!r}", {}, "+86") == "原样 ''"
    # 非法格式串直接原样返回，不让一通电话因为一个花括号崩掉
    assert calls.render_template("余额 {", {}, "+86") == "余额 {"


def test_call_id_shape():
    call_id = calls.new_call_id()
    assert calls.CALL_ID_RE.match(call_id), call_id
    assert len({calls.new_call_id() for _ in range(50)}) == 50


# --------------------------------------------------------------------------- 会话
def test_initiate_runs_script_and_writes_evidence(here):
    async def scenario():
        manager = make_manager(here)
        payload = await manager.initiate("+86 138-0000-0000", {"goal": "确认明天的上门时间", "when": "明天上午"})
        assert payload["call_id"].startswith("c-")
        assert payload["to"] == "+8613800000000"
        assert payload["script_id"] == calls.DEFAULT_SCRIPT_ID
        assert "确认明天的上门时间" in payload["opening_text"]

        session = manager.session(payload["call_id"])
        # 每一句都渲染过：话术段里不许出现字面的 {when}/{goal}
        assert all("{" not in step.text for step in session.script.steps), session.script.steps
        assert "明天上午" in session.script.step("menu").text
        state = await wait_state(session, calls.STATE_AWAITING)
        assert state == calls.STATE_AWAITING, f"话术段没有跑完：{state} {session.error}"
        # 走到 dtmf 分支：greet -> menu（按键 1 命中）-> confirm，一共 3 步（不是整份 5 步）
        assert session.steps_done == 3
        assert session.digits == ["1"]  # step:menu 锚点的按键
        assert [turn.role for turn in session.transcript].count("merchant") == 1

        ended = await manager.end(payload["call_id"])
        assert ended["outcome"] == "completed"
        assert ended["duration_ms"] >= 0
        path = Path(ended["transcript_path"])
        assert path.exists()
        events = [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
        assert events[0]["event"] == "call_start"
        assert events[0]["brief_hash"].startswith("sha256:")
        assert events[-1]["event"] == "call_end"
        assert events[-1]["outcome"] == "completed"
        stamps = [record["ts_ms"] for record in events]
        assert stamps == sorted(stamps), "ts_ms 必须单调不减"
        assert any(record["event"] == "dtmf" for record in events)
        segment = next(record for record in events if record["event"] == "segment_end")
        assert segment["steps"] == ["greet", "menu", "confirm"]
        return events

    events = asyncio.run(scenario())
    assert len(events) >= 6


def test_continue_call_speaks_and_returns_tail(here):
    async def scenario():
        manager = make_manager(here)
        payload = await manager.initiate("+8613800000000", {"goal": "回访", "auto_script": False})
        session = manager.session(payload["call_id"])
        await wait_state(session, calls.STATE_AWAITING)

        first = await manager.continue_call(payload["call_id"], "您好，这里是售后回访。")
        assert first["status"] == calls.STATE_AWAITING
        assert first["awaiting"] is True
        assert first["steps_done"] == 2
        assert first["transcript_tail"][-1]["text"] == "您好，这里是售后回访。"

        # 不传 text = 纯回读，不产生新的一轮
        second = await manager.continue_call(payload["call_id"])
        assert second["steps_done"] == 2
        assert second["transcript_tail"] == first["transcript_tail"]

        ended = await manager.end(payload["call_id"])
        assert ended["outcome"] == "completed"
        return ended

    ended = asyncio.run(scenario())
    assert Path(ended["transcript_path"]).exists()


def test_speak_to_user_is_fire_and_forget(here):
    async def scenario():
        manager = make_manager(here)
        payload = await manager.initiate("+8613800000000", {"goal": "通知", "auto_script": False})
        session = manager.session(payload["call_id"])
        await wait_state(session, calls.STATE_AWAITING)
        result = await manager.speak(payload["call_id"], "插播：您的快递已到门口。")
        assert result["ok"] is True and result["queued"] >= 1
        ended = await manager.end(payload["call_id"])
        texts = [turn.text for turn in session.transcript]
        assert "插播：您的快递已到门口。" in texts
        return ended

    asyncio.run(scenario())


def test_continue_after_end_is_refused(here):
    async def scenario():
        manager = make_manager(here)
        payload = await manager.initiate("+8613800000000", {"goal": "x", "auto_script": False})
        session = manager.session(payload["call_id"])
        await wait_state(session, calls.STATE_AWAITING)
        await manager.end(payload["call_id"])
        with pytest.raises(calls.CallEndedError) as caught:
            await manager.continue_call(payload["call_id"], "还在吗")
        assert caught.value.code == "call_ended"
        with pytest.raises(calls.CallEndedError):
            await manager.speak(payload["call_id"], "还在吗")
        # 只回读仍然可以
        assert (await manager.continue_call(payload["call_id"]))["awaiting"] is False

    asyncio.run(scenario())


def test_concurrency_limit_is_three(here):
    async def scenario():
        manager = make_manager(here)
        started = [
            await manager.initiate(f"+86138000000{index}", {"goal": "并发", "auto_script": False})
            for index in range(3)
        ]
        assert len(manager.active_sessions()) == 3
        with pytest.raises(calls.CallLimitError) as caught:
            await manager.initiate("+8613800000099", {"goal": "第四通", "auto_script": False})
        error = caught.value
        assert error.code == "too_many_calls"
        assert error.extra["limit"] == 3
        assert error.extra["running"] == 3
        assert len(error.extra["call_ids"]) == 3
        for payload in started:
            await manager.end(payload["call_id"])
        assert manager.active_sessions() == []
        # 释放之后还能再拨
        again = await manager.initiate("+8613800000098", {"goal": "再来一通", "auto_script": False})
        await manager.end(again["call_id"])
        return True

    assert asyncio.run(scenario())


def test_unknown_call_and_bad_arguments(here):
    async def scenario():
        manager = make_manager(here)
        with pytest.raises(calls.UnknownCallError) as caught:
            manager.status("c-deadbeef")
        assert caught.value.code == "unknown_call"
        with pytest.raises(calls.BadArgumentError):
            manager.status("  ")
        with pytest.raises(calls.BadArgumentError) as number:
            await manager.initiate("abc", {})
        assert number.value.code == "bad_argument"
        with pytest.raises(calls.UnknownScriptError):
            await manager.initiate("+8613800000000", {"script_id": "nope"})
        return True

    assert asyncio.run(scenario())


def test_tts_failure_converges_to_error_outcome(here):
    async def scenario():
        pipeline = FakePipeline(fail_on="确认")
        manager = make_manager(here, pipeline=pipeline)
        payload = await manager.initiate(
            "+8613800000000", {"goal": "确认预约", "auto_script": False}
        )
        session = manager.session(payload["call_id"])
        await wait_state(session, calls.STATE_ERROR, timeout=10.0)
        assert session.state == calls.STATE_ERROR
        assert session.outcome == "error"
        assert session.error
        ended = await manager.end(payload["call_id"])
        assert ended["outcome"] == "error"
        events = [
            json.loads(line)
            for line in Path(ended["transcript_path"]).read_text("utf-8").splitlines()
            if line.strip()
        ]
        assert any(record["event"] == "error" for record in events)
        assert events[-1]["event"] == "call_end"
        return True

    assert asyncio.run(scenario())


def test_status_fields_match_the_contract(here):
    async def scenario():
        manager = make_manager(here)
        payload = await manager.initiate("+8613800000000", {"goal": "回访"})
        session = manager.session(payload["call_id"])
        await wait_state(session, calls.STATE_AWAITING)
        status = manager.status(payload["call_id"])
        for key in ("state", "steps_done", "digits", "last_event_at"):
            assert key in status, key
        assert status["state"] == calls.STATE_AWAITING
        assert "T" in status["last_event_at"], "last_event_at 应是 ISO 时间戳"
        await manager.end(payload["call_id"])
        after = manager.status(payload["call_id"])
        assert after["state"] == calls.STATE_ENDED
        assert after["duration_ms"] >= 0
        return True

    assert asyncio.run(scenario())


# --------------------------------------------------------------------------- MCP 外壳
def test_initialize_and_tools_list():
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["serverInfo"]["name"] == "voice"
    assert init["result"]["capabilities"] == {"tools": {}}

    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [tool["name"] for tool in listed["result"]["tools"]]
    assert names == list(server.TOOL_NAMES)
    assert set(names) == {
        "initiate_call",
        "continue_call",
        "speak_to_user",
        "end_call",
        "call_status",
        "list_scripts",
    }
    for tool in listed["result"]["tools"]:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"


def test_notifications_and_unknown_methods():
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "ping", "id": 3})["result"] == {}
    missing = server.handle({"jsonrpc": "2.0", "id": 4, "method": "nope/nope"})
    assert missing["error"]["code"] == -32601


def test_tools_call_unknown_tool():
    reply = server.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nope", "arguments": {}}}
    )
    assert reply["result"]["isError"] is True
    body = json.loads(reply["result"]["content"][0]["text"])
    assert body["error"]["code"] == "unknown_tool"


def test_initiate_without_token_is_refused_before_any_side_effect(monkeypatch):
    monkeypatch.setenv(approval.SECRET_ENV, SECRET)
    monkeypatch.setattr(server, "_runtime", None)
    reply = server.tool_initiate({"to": "+8613800000000", "brief": {"goal": "x"}})
    assert reply["isError"] is True
    body = json.loads(reply["content"][0]["text"])
    assert body["error"]["code"] == "approval_token_missing"
    assert server._runtime is None, "验证失败之前不许拉起事件循环"


def test_initiate_with_forged_token_is_refused(monkeypatch):
    monkeypatch.setattr(server, "_runtime", None)
    forged = approval.make_token("another-secret", to="+8613800000000")
    reply = server.tool_initiate(
        {"to": "+8613800000000", "brief": {"goal": "x"}, "approval_token": forged}
    )
    assert reply["isError"] is True
    body = json.loads(reply["content"][0]["text"])
    assert body["error"]["code"] == "signature_invalid"


def test_initiate_without_secret_is_refused(monkeypatch):
    monkeypatch.delenv(approval.SECRET_ENV, raising=False)
    monkeypatch.setattr(server, "_runtime", None)
    token = approval.make_token(SECRET, to="+8613800000000")
    reply = server.tool_initiate(
        {"to": "+8613800000000", "brief": {"goal": "x"}, "approval_token": token}
    )
    body = json.loads(reply["content"][0]["text"])
    assert body["error"]["code"] == "secret_missing"


def test_initiate_rejected_when_voice_disabled(monkeypatch):
    monkeypatch.setenv(server.ENABLED_ENV, "0")
    reply = server.tool_initiate(
        {"to": "+8613800000000", "brief": {}, "approval_token": "v1.a.b"}
    )
    body = json.loads(reply["content"][0]["text"])
    assert body["error"]["code"] == "voice_disabled"
    assert server.voice_enabled() is False


def test_list_scripts_tool_reports_catalog():
    reply = server.tool_scripts({})
    assert reply["isError"] is False
    body = json.loads(reply["content"][0]["text"])
    assert body["count"] == len(body["scripts"]) == 3
    assert all(item["steps"] >= 2 for item in body["scripts"])


def test_utility_argument_helpers():
    assert server._args(None) == {}
    assert server._args({"a": 1}) == {"a": 1}
    assert server._text_argument({"x": "  y  "}, "x") == "y"
    assert server._text_argument({"x": "   "}, "x") is None
    assert server._text_argument({"x": 1}, "x") is None
