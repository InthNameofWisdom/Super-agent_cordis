"""三模式门控 + 外呼授权令牌（契约 v1.8 §3.9）。

这里钉住的是"后端强制、不靠提示词"这件事，四组用例：

1. 门控表本身（chat 只留 ask + mcp，outbound = work + voice）；
2. 生成的 `.mcp.json` 按模式裁剪，并且默认（不传 mode）仍是原来的三个 server；
3. 创建会话的临界区：写配置 + Session.create 在同一把锁里，且**已有会话的查表不排队**；
4. `POST /agent/stream` 的 mode（未知 422、同会话换模式 409、状态回显）与
   `POST /agent/{sid}/voice/approval` 的四条拒绝 + 成功 + TTL + 一次性。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import uuid
from pathlib import Path

import httpx
import pytest

from app import mcp_config, modes, voice_approval
from app.config import Settings
from app.main import create_app
from app.sessions import SessionModeConflict, SessionPermissionConflict, SessionRegistry

from .helpers import parse_sse

# A private directory inside the repo (the OS temp dir is not usable from this sandbox, same
# trick as test_mcp_config.py).
WORK_ROOT = Path(__file__).resolve().parents[1] / ".test-modes"
ALLOWED = ("+8613800000000",)
SECRET = "test-approval-secret"


@pytest.fixture()
def work_dir() -> Path:
    root = WORK_ROOT / ("m-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def run(coro):
    return asyncio.run(coro)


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


# -- 1. 门控表 ---------------------------------------------------------------

def test_mode_table_matches_the_contract():
    chat = modes.spec_for("chat")
    work = modes.spec_for("work")
    outbound = modes.spec_for("outbound")
    # 契约 v1.8.2 §3.9 表：chat 只留 ask（HITL 不能断），工具面只有 mcp 网关。
    assert chat.mcp_servers == ("ask",), "chat keeps exactly one channel: ask"
    assert chat.tools == ("mcp",), "an mcp gateway needs at least one server to stay in the tool list"
    # §0.21：work/outbound 的默认（read）档也挂 fs —— 读也受 workspace 约束，SDK 自带的
    # read/ls/grep/find 已经被摘掉，所以文件工具面只剩 mcp 这一个网关工具。
    assert work.mcp_servers == ("ask", "agents", "cordis", "search", "comfy", "fs")
    assert work.tools == ("mcp",), "read/ls/grep/find 摘掉了：文件读写都走 mcp -> fs"
    assert outbound.mcp_servers == ("ask", "agents", "cordis", "search", "voice", "comfy", "fs")
    assert outbound.tools == work.tools, "outbound only adds the voice server"
    assert modes.normalize(None) == "work" and modes.normalize("  ") == "work"
    for name in modes.MODES:
        assert modes.spec_for(name).prompt_suffix.strip(), f"{name} must brief the model"


def test_chat_prompt_keeps_ask_and_drops_everything_else():
    prompt = modes.spec_for("chat").prompt_suffix
    assert "ask" in prompt and "ask_user" in prompt, "chat must know it can ask the user"
    assert '"server":"ask"' in prompt, "the call shape has to be spelled out (only mcp is exposed)"
    for absent in ("agents", "cordis", "voice", "search"):
        assert f'server "{absent}"' not in prompt and f'"server":"{absent}"' not in prompt
    assert "read/ls/grep/find" in prompt and "没有挂载" in prompt, "read/write stays out of chat"


def test_unknown_mode_is_rejected_loudly():
    with pytest.raises(modes.UnknownMode):
        modes.spec_for("turbo")
    with pytest.raises(modes.UnknownMode):
        modes.normalize("WORK")  # no case folding: the frontend sends exactly these three


# -- 2. 配置按模式裁剪 -------------------------------------------------------

def test_render_filters_servers_per_mode_and_keeps_the_interpreter():
    assert list(mcp_config.render_mcp_config(mode="chat")["mcpServers"]) == ["ask"]
    work = mcp_config.render_mcp_config(mode="work")["mcpServers"]
    outbound = mcp_config.render_mcp_config(mode="outbound")["mcpServers"]
    # §0.21：默认（read）档也挂 fs —— 读也受 workspace 约束。
    # §0.22：comfy（生图/生视频）与 fs 同档位（work/outbound 三档都挂），排在 fs 前面。
    assert list(work) == ["ask", "agents", "cordis", "search", "comfy", "fs"]
    assert list(outbound) == ["ask", "agents", "cordis", "search", "voice", "comfy", "fs"]
    for server in outbound.values():
        assert server["command"] == sys.executable, "every server keeps the absolute interpreter"


def test_render_without_mode_stays_backward_compatible():
    assert set(mcp_config.render_mcp_config()["mcpServers"]) == {
        "ask",
        "agents",
        "cordis",
        "search",
        "comfy",
        "fs",
    }


def test_voice_script_can_be_relocated_without_touching_code():
    config = mcp_config.render_mcp_config(mode="outbound", voice_override="backend/mcp/ask_server.py")
    assert config["mcpServers"]["voice"]["args"] == ["backend/mcp/ask_server.py"]


def test_write_renders_the_requested_mode(work_dir: Path):
    target = work_dir / mcp_config.MCP_FILENAME
    assert mcp_config.write_mcp_config(target, mode="chat") == target
    assert list(json.loads(target.read_text(encoding="utf-8"))["mcpServers"]) == ["ask"]
    assert mcp_config.write_mcp_config(target, mode="outbound") == target
    written = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]
    assert set(written) == {"ask", "agents", "cordis", "search", "voice", "comfy", "fs"}
    assert not list(work_dir.glob(".mcp-config-*")), "atomic write leaves no temporary file"


# -- 3. 创建会话的临界区 -----------------------------------------------------

def _write_mode(target: Path):
    def prepare(spec: modes.ModeSpec, workspace: str | None = None) -> None:
        mcp_config.write_mcp_config(
            target,
            mode=spec.name,
            workspace=workspace,
            voice_override="backend/mcp/cordis_server.py",
        )

    return prepare


def test_create_lock_keeps_config_and_create_atomic(work_dir: Path):
    target = work_dir / mcp_config.MCP_FILENAME
    seen: list[tuple[str, list[str], list[str]]] = []

    async def factory(sid, *, title=None, resume_file=None, mode=None, workspace=None):
        before = list(json.loads(target.read_text(encoding="utf-8"))["mcpServers"])
        await asyncio.sleep(0.02)  # a slow Session.create: exactly the window a race needs
        after = list(json.loads(target.read_text(encoding="utf-8"))["mcpServers"])
        seen.append((mode.name, before, after))
        return object()

    registry = SessionRegistry(factory, prepare_mcp=_write_mode(target), sweep_interval=3600.0)

    async def scenario():
        return await asyncio.gather(
            registry.get_or_create(None, mode="chat"),
            registry.get_or_create(None, mode="outbound"),
        )

    entries = [entry for entry, _ in run(scenario())]
    assert sorted(entry.mode for entry in entries) == ["chat", "outbound"]
    by_mode = {entry.mode: entry for entry in entries}
    assert by_mode["chat"].mcp_servers == ("ask",)
    assert by_mode["outbound"].mcp_servers == (
        "ask",
        "agents",
        "cordis",
        "search",
        "voice",
        "comfy",
        "fs",
    )
    expected = {name: list(modes.spec_for(name).mcp_servers) for name in ("chat", "outbound")}
    for name, before, after in seen:
        assert before == expected[name], "Session.create must see its own mode's config"
        assert after == expected[name], "nobody may rewrite the config mid-create"


def test_lookup_of_a_live_session_never_queues_behind_a_creation():
    calls = {"n": 0}
    started = asyncio.Event()
    release = asyncio.Event()

    async def factory(sid, *, title=None, resume_file=None, mode=None, workspace=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return object()
        started.set()
        await release.wait()
        return object()

    async def scenario():
        registry = SessionRegistry(factory, sweep_interval=3600.0)
        entry, created = await registry.get_or_create("s-live", mode="work")
        assert created is True
        slow = asyncio.create_task(registry.get_or_create(None, mode="chat"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        try:
            again, created_again = await asyncio.wait_for(
                registry.get_or_create("s-live", mode="work"), timeout=0.5
            )
            assert again is entry and created_again is False
            with pytest.raises(SessionModeConflict):
                await registry.get_or_create("s-live", mode="chat")
        finally:
            release.set()
            await asyncio.wait_for(slow, timeout=2.0)

    run(scenario())


def test_same_session_with_another_mode_is_refused():
    async def factory(sid, *, title=None, resume_file=None, mode=None, workspace=None):
        return object()

    async def scenario():
        registry = SessionRegistry(factory, sweep_interval=3600.0)
        entry, _ = await registry.get_or_create("s-one", mode="outbound")
        assert entry.mode == "outbound"
        with pytest.raises(SessionModeConflict):
            await registry.get_or_create("s-one", mode="work")

    run(scenario())


# -- 4. HTTP：mode + 授权令牌 ------------------------------------------------

def test_stream_accepts_the_three_modes_and_records_the_snapshot(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )
    expected = {
        "chat": ["ask"],
        # §0.21：默认（read）档也挂 fs —— 读也受 workspace 约束。
        "work": ["ask", "agents", "cordis", "search", "comfy", "fs"],
        "outbound": ["ask", "agents", "cordis", "search", "voice", "comfy", "fs"],
    }

    async def scenario():
        app, client = await open_app(settings)
        try:
            for mode in modes.MODES:
                response = await client.post("/agent/stream", json={"prompt": "hi", "mode": mode})
                assert response.status_code == 200, response.text
                events = parse_sse(response.text)
                sid = events[0]["data"]["session_id"]
                state = (await client.get(f"/agent/{sid}/state")).json()
                assert state["mode"] == mode
                assert state["mcp_servers"] == expected[mode]
                on_disk = json.loads(
                    (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
                )["mcpServers"]
                assert list(on_disk) == expected[mode], "the file matches the session snapshot"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_stream_omitted_mode_defaults_to_work(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi"})
            sid = parse_sse(response.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            assert state["mode"] == "work"
            assert state["mcp_servers"] == ["ask", "agents", "cordis", "search", "comfy", "fs"]
        finally:
            await shutdown(app, client)

    run(scenario())


def test_chat_mode_can_still_ask_the_user(work_dir: Path):
    """chat 没有读写/搜索，但 `ask` 必须真的可达：否则 chat 场景的 HITL 整条断掉（v1.8.2）。"""
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME, fake_step_delay=0.8
    )

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            stream_task = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "介绍下你自己", "mode": "chat"})
            )
            for _ in range(500):
                if runtime.registry.streams.session_ids():
                    break
                await asyncio.sleep(0.01)
            sid = runtime.registry.streams.session_ids()[0]
            entry = runtime.registry.peek(sid)
            ask_task = asyncio.create_task(
                client.post(
                    "/internal/questions",
                    json={
                        "question": "要我用哪种口吻介绍？",
                        "header": "口吻",
                        "options": [{"label": "正式"}, {"label": "随意"}],
                        "timeout_seconds": 10,
                    },
                )
            )
            for _ in range(500):
                if runtime.questions.pending_ids():
                    break
                await asyncio.sleep(0.01)
            question_id = runtime.questions.pending_ids()[0]
            answer = await client.post(
                f"/agent/{sid}/answer", json={"question_id": question_id, "labels": ["正式"]}
            )
            asked = await ask_task
            stream = await stream_task
            return entry, answer, asked, stream.text
        finally:
            await shutdown(app, client)

    entry, answer, asked, raw = run(scenario())
    assert entry.mode == "chat" and entry.mcp_servers == ("ask",)
    assert answer.status_code == 200, answer.text
    assert asked.status_code == 200 and asked.json()["status"] == "answered"
    assert asked.json()["answer"] == {"labels": ["正式"], "custom": None}
    frames = [item for item in parse_sse(raw) if item["event"] == "question"]
    assert len(frames) == 1, "the chat turn really carried the question to the frontend"
    assert frames[0]["data"]["question"] == "要我用哪种口吻介绍？"
    assert [option["label"] for option in frames[0]["data"]["options"]] == ["正式", "随意"]


def test_stream_rejects_an_unknown_mode_with_422(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi", "mode": "turbo"})
            assert response.status_code == 422, response.text
            assert "mode must be one of" in response.json()["detail"]
            assert len(app.state.runtime.registry) == 0, "a rejected mode creates no session"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_switching_mode_on_a_live_session_is_409(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = await client.post("/agent/stream", json={"prompt": "hi", "mode": "chat"})
            sid = parse_sse(first.text)[0]["data"]["session_id"]
            again = await client.post(
                "/agent/stream", json={"prompt": "hi", "session_id": sid, "mode": "work"}
            )
            assert again.status_code == 409, again.text
            assert "new session" in again.json()["detail"]
            same = await client.post(
                "/agent/stream", json={"prompt": "hi", "session_id": sid, "mode": "chat"}
            )
            assert same.status_code == 200, "the same mode keeps streaming normally"
        finally:
            await shutdown(app, client)

    run(scenario())


async def _make_session(app, mode: str) -> str:
    entry, _ = await app.state.runtime.registry.get_or_create(None, mode=mode)
    return entry.session_id


def test_approval_refuses_a_non_outbound_session(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            for mode in ("chat", "work"):
                sid = await _make_session(app, mode)
                response = await client.post(
                    f"/agent/{sid}/voice/approval", json={"to": ALLOWED[0], "brief": {"goal": "x"}}
                )
                assert response.status_code == 409, (mode, response.text)
                assert response.json()["detail"] == "voice is not enabled in this mode"
            missing = await client.post(
                "/agent/s-nope/voice/approval", json={"to": ALLOWED[0]}
            )
            assert missing.status_code == 404
        finally:
            await shutdown(app, client)

    run(scenario())


def test_approval_refuses_when_voice_is_disabled_or_unkeyed(work_dir: Path):
    async def call(settings: Settings):
        app, client = await open_app(settings)
        try:
            sid = await _make_session(app, "outbound")
            response = await client.post(
                f"/agent/{sid}/voice/approval", json={"to": ALLOWED[0], "brief": {}}
            )
            return response.status_code, response.json()
        finally:
            await shutdown(app, client)

    base = dict(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_allowed_numbers=ALLOWED,
    )
    off = run(call(make_settings(voice_enabled=False, voice_approval_secret=SECRET, **base)))
    assert off == (409, {"detail": "voice is disabled"})
    unkeyed = run(call(make_settings(voice_enabled=True, voice_approval_secret=None, **base)))
    assert unkeyed == (409, {"detail": "voice is disabled"})


def test_approval_refuses_a_number_outside_the_allowlist(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = await _make_session(app, "outbound")
            response = await client.post(
                f"/agent/{sid}/voice/approval", json={"to": "+8613900000000", "brief": {"goal": "x"}}
            )
            assert response.status_code == 403
            assert response.json()["detail"] == "number is not in VOICE_ALLOWED_NUMBERS"
            empty = await client.post(f"/agent/{sid}/voice/approval", json={"to": "  "})
            assert empty.status_code == 403, "an unparseable number is never allowed"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_approval_tokens_are_short_lived_and_single_use(work_dir: Path):
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        voice_enabled=True,
        voice_approval_secret=SECRET,
        voice_allowed_numbers=ALLOWED,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            sid = await _make_session(app, "outbound")
            brief = {"goal": "确认订单", "items": ["少放辣", "加一份饭"]}
            response = await client.post(
                f"/agent/{sid}/voice/approval", json={"to": ALLOWED[0], "brief": brief}
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert set(body) == {"token", "expires_at", "to", "brief_hash"}
            assert body["token"].startswith("v1.")
            assert body["to"] == ALLOWED[0]
            assert body["brief_hash"] == voice_approval.brief_hash(brief)
            assert body["expires_at"] - int(app.state.runtime.voice.clock()) in (119, 120, 121)

            runtime_voice = app.state.runtime.voice
            approved = runtime_voice.verify(body["token"], to=ALLOWED[0], brief=brief)
            assert approved["nonce"] and approved["exp"] == body["expires_at"]
            with pytest.raises(voice_approval.VoiceApprovalError) as replayed:
                runtime_voice.verify(body["token"], to=ALLOWED[0], brief=brief)
            assert replayed.value.code == voice_approval.ERROR_NONCE_REUSED

            fresh = runtime_voice.issue(sid, ALLOWED[0], brief)
            with pytest.raises(voice_approval.VoiceApprovalError) as expired:
                runtime_voice.verify(fresh["token"], now=fresh["expires_at"] + 1)
            assert expired.value.code == voice_approval.ERROR_EXPIRED
        finally:
            await shutdown(app, client)

    run(scenario())


def test_approval_rejects_a_tampered_token_and_a_longer_ttl():
    approver = voice_approval.VoiceApprover(SECRET, allowed_numbers=ALLOWED)
    issued = approver.issue("s-issuer", ALLOWED[0], {"goal": "x"})
    tampered = issued["token"][:-2] + ("AA" if not issued["token"].endswith("AA") else "BB")
    with pytest.raises(voice_approval.VoiceApprovalError) as bad:
        approver.verify(tampered, to=ALLOWED[0])
    assert bad.value.code == voice_approval.ERROR_SIGNATURE
    with pytest.raises(voice_approval.VoiceApprovalError) as wrong_to:
        approver.verify(issued["token"], to="+8613900000000")
    assert wrong_to.value.code == voice_approval.ERROR_TO_MISMATCH
    with pytest.raises(voice_approval.VoiceApprovalError) as wrong_brief:
        other = voice_approval.VoiceApprover(SECRET).issue("s-issuer", ALLOWED[0], {})["token"]
        approver.verify(other, brief={"goal": "y"})
    assert wrong_brief.value.code == voice_approval.ERROR_SIGNATURE

    generous = voice_approval.VoiceApprover(SECRET, ttl=3600.0).issue("s-issuer", ALLOWED[0], {"goal": "x"})
    with pytest.raises(voice_approval.VoiceApprovalError) as too_long:
        approver.verify(generous["token"], to=ALLOWED[0])
    assert too_long.value.code == voice_approval.ERROR_TOO_LONG


def test_tokens_interoperate_with_the_plugin_side_verifier():
    """签发在这里、校验在插件进程：两侧的字节级约定必须一致，否则真机一律"签名不对"。"""
    peer = pytest.importorskip("plugins.voice.approval")
    issuer = voice_approval.VoiceApprover(SECRET)
    issued = issuer.issue("s-cross", ALLOWED[0], {"goal": "确认订单", "items": ["少放辣"]})
    grant = peer.verify_token(issued["token"], to=ALLOWED[0], secret=SECRET)
    assert grant.to == ALLOWED[0]
    assert grant.brief_hash == issued["brief_hash"] == voice_approval.brief_hash({"goal": "确认订单", "items": ["少放辣"]})
    assert grant.exp == issued["expires_at"]
    back = peer.make_token(SECRET, to=ALLOWED[0], brief={"goal": "确认订单"})
    assert issuer.verify(back, to=ALLOWED[0], brief={"goal": "确认订单"})["to"] == ALLOWED[0]


def test_number_allowlist_is_shape_and_case_stable():
    approver = voice_approval.VoiceApprover(SECRET, allowed_numbers=("+86 138-0000-0000",))
    assert approver.number_allowed("+8613800000000")
    assert not approver.number_allowed("13800000000"), "the leading + is part of the number"
    assert not voice_approval.VoiceApprover(SECRET).number_allowed("+8613800000000"), "empty = deny all"


# -- 5. 工作权限 permission（契约 v1.8.3 §3.9）--------------------------------

def test_read_is_the_default_and_mounts_no_write_capability():
    assert modes.DEFAULT_PERMISSION == "read"
    assert modes.normalize_permission(None) == "read"
    assert modes.normalize_permission("") == "read"
    assert modes.normalize_permission("   ") == "read"
    for name in modes.MODES:
        spec = modes.spec_for(name)
        assert spec.permission == "read"
        if name == modes.CHAT:
            assert modes.FS_SERVER not in spec.mcp_servers, "chat 连只读 fs 都不挂（纯对话）"
        else:
            # §0.21：读也受 workspace 约束 -> read 档也挂 fs；它只是拿不到写工具
            # （mcp_config 注入 FS_ALLOW_WRITE=0，见 test_fs_read.py）。
            assert spec.mcp_servers[-1] == modes.FS_SERVER, f"{name} 的只读档要挂 fs（读也要管）"
        # 默认路径（不传 permission）与显式 read 完全一致。
        assert modes.spec_for(name, "read") == spec


def test_write_mounts_the_fs_server_on_top_of_the_mode():
    assert modes.spec_for("work", "write").mcp_servers == (
        "ask",
        "agents",
        "cordis",
        "search",
        "comfy",
        "fs",
    )
    assert modes.spec_for("outbound", "write").mcp_servers == (
        "ask",
        "agents",
        "cordis",
        "search",
        "voice",
        "comfy",
        "fs",
    )
    write = modes.spec_for("work", "write")
    assert write.permission == "write"
    assert write.tools == modes.spec_for("work").tools, "权限只加 server，不动 SDK 工具面"


def test_chat_with_write_is_refused_by_the_gate_table():
    """chat 的产品承诺是"纯对话、不碰文件"：这个组合不许存在，也不许降级成 read。"""
    with pytest.raises(modes.ModePermissionConflict) as refused:
        modes.spec_for("chat", "write")
    assert str(refused.value) == "chat mode does not support write permission; use mode=work"
    assert modes.spec_for("chat", "read").mcp_servers == ("ask",)
    assert "fs" not in modes.spec_for("chat").prompt_suffix


def test_write_prompt_names_the_repository_root_boundary():
    prompt = modes.spec_for("work", "write").prompt_suffix
    assert "仓库根" in prompt, "模型必须知道边界在仓库根"
    assert "fs_write" in prompt and "fs_edit" in prompt, "工具名要写清（只有 mcp 网关工具可见）"
    assert '"server":"fs"' in prompt, "调用形状必须写清楚"
    assert "fs_outside_root" in prompt, "越界时的错误码要提前说明，免得它反复换写法试探"
    # read 档同样要诚实：不说边界，只说没有写能力。
    read_prompt = modes.spec_for("work").prompt_suffix
    assert "read" in read_prompt and "仓库根" not in read_prompt
    assert "fs_write" not in read_prompt


def test_unknown_permission_is_rejected_loudly():
    with pytest.raises(modes.UnknownPermission):
        modes.spec_for("work", "admin")
    with pytest.raises(modes.UnknownPermission):
        modes.normalize_permission("WRITE")  # 不做大小写宽容


def test_render_appends_fs_only_for_write_and_pins_the_root():
    # §0.21：read 档**也**挂 fs（只读工具；写工具由 FS_ALLOW_WRITE=0 关掉）。
    read = mcp_config.render_mcp_config(mode="work", permission="read")["mcpServers"]
    assert list(read)[-1] == "fs"
    assert read["fs"]["env"][mcp_config.FS_ALLOW_WRITE_ENV] == "0", "read 档：只有 4 个只读工具"
    write = mcp_config.render_mcp_config(mode="work", permission="write")["mcpServers"]
    assert list(write)[-1] == "fs"
    assert write["fs"]["args"] == ["backend/mcp/fs_server.py"]
    assert write["fs"]["command"] == sys.executable
    assert write["fs"]["env"] == {
        "FS_WRITE_ROOT": str(mcp_config.repo_root()),
        # docs/plan-ui.md §7.5.3：越界访问要经 /internal/questions 申请，所以确认通道 URL 也在快照里。
        mcp_config.SHELL_ASK_ENV: "http://127.0.0.1:8000",
        "FS_ALLOW_WRITE": "1",
    }
    assert "env" not in write["ask"], "只有 fs 需要注入根"
    assert mcp_config.render_mcp_config(mode="work", permission="write") == mcp_config.render_mcp_config(
        mode="work", permission="write"
    )


def test_render_without_permission_stays_read_only():
    rendered = mcp_config.render_mcp_config(mode="work")["mcpServers"]
    assert rendered["fs"]["env"]["FS_ALLOW_WRITE"] == "0", "省略 permission = read = 不给写工具"
    assert mcp_config.server_names("outbound", "write")[-1] == "fs"


def test_registry_refuses_a_permission_change(work_dir: Path):
    async def factory(sid, *, title=None, resume_file=None, mode=None, workspace=None):
        return object()

    async def scenario():
        registry = SessionRegistry(factory, sweep_interval=3600.0)
        entry, _ = await registry.get_or_create("s-perm", mode="work", permission="write")
        assert entry.permission == "write"
        assert "fs" in entry.mcp_servers
        with pytest.raises(SessionPermissionConflict):
            await registry.get_or_create("s-perm", mode="work", permission="read")
        same, created = await registry.get_or_create("s-perm", mode="work", permission="write")
        assert same is entry and created is False

    run(scenario())


def test_stream_permission_write_mounts_fs_and_read_does_not(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            read_raw = await client.post("/agent/stream", json={"prompt": "hi", "permission": "read"})
            assert read_raw.status_code == 200, read_raw.text
            read_sid = parse_sse(read_raw.text)[0]["data"]["session_id"]
            read_state = (await client.get(f"/agent/{read_sid}/state")).json()
            assert read_state["permission"] == "read"
            # §0.21：read 档也挂 fs（只读工具），区别在 FS_ALLOW_WRITE=0。
            assert read_state["mcp_servers"][-1] == "fs"
            read_disk = json.loads(
                (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
            )["mcpServers"]
            assert read_disk["fs"]["env"]["FS_ALLOW_WRITE"] == "0", "read 档的写工具是关着的"

            write_raw = await client.post("/agent/stream", json={"prompt": "hi", "permission": "write"})
            assert write_raw.status_code == 200, write_raw.text
            write_sid = parse_sse(write_raw.text)[0]["data"]["session_id"]
            write_state = (await client.get(f"/agent/{write_sid}/state")).json()
            assert write_state["permission"] == "write"
            assert write_state["mcp_servers"] == [
                "ask",
                "agents",
                "cordis",
                "search",
                "comfy",
                "fs",
            ]
            on_disk = json.loads(
                (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
            )["mcpServers"]
            assert list(on_disk) == write_state["mcp_servers"], "文件就是这台会话的快照"
            assert on_disk["fs"]["env"]["FS_ALLOW_WRITE"] == "1"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_stream_omitted_permission_defaults_to_read(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi"})
            sid = parse_sse(response.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            assert state["permission"] == "read", "省略绝不等于 write"
            on_disk = json.loads(
                (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
            )["mcpServers"]
            assert on_disk["fs"]["env"]["FS_ALLOW_WRITE"] == "0", "省略 = read = 没有写工具"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_stream_rejects_an_unknown_permission_with_422(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            response = await client.post("/agent/stream", json={"prompt": "hi", "permission": "admin"})
            assert response.status_code == 422, response.text
            assert "permission must be one of" in response.json()["detail"]
            assert len(app.state.runtime.registry) == 0, "被拒的权限不建会话"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_stream_refuses_chat_with_write_permission_422(work_dir: Path):
    """chat + write 是**组合非法**，不是"降级成 read"：422 且一个会话都不许建。"""
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            refused = await client.post(
                "/agent/stream", json={"prompt": "hi", "mode": "chat", "permission": "write"}
            )
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"] == (
                "chat mode does not support write permission; use mode=work"
            )
            assert len(app.state.runtime.registry) == 0, "被拒的组合不建会话"

            ok = await client.post(
                "/agent/stream", json={"prompt": "hi", "mode": "chat", "permission": "read"}
            )
            assert ok.status_code == 200, ok.text
            sid = parse_sse(ok.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            assert state["mode"] == "chat" and state["permission"] == "read"
            assert state["mcp_servers"] == ["ask"], "chat 始终只有 ask"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_switching_permission_on_a_live_session_is_409(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = await client.post("/agent/stream", json={"prompt": "hi", "permission": "read"})
            sid = parse_sse(first.text)[0]["data"]["session_id"]
            upgrade = await client.post(
                "/agent/stream",
                json={"prompt": "hi", "session_id": sid, "permission": "write"},
            )
            assert upgrade.status_code == 409, upgrade.text
            assert upgrade.json()["detail"] == (
                "permission is fixed for this session; start a new session to switch"
            )
            same = await client.post(
                "/agent/stream",
                json={"prompt": "hi", "session_id": sid, "permission": "read"},
            )
            assert same.status_code == 200, "同一档位继续流式，不该被拦"
            # 会话还是只读的：拒绝没有把它悄悄升级（§0.21 起 read 档也挂 fs，区别在 FS_ALLOW_WRITE）。
            state = (await client.get(f"/agent/{sid}/state")).json()
            assert state["permission"] == "read"
            on_disk = json.loads(
                (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
            )["mcpServers"]
            assert on_disk["fs"]["env"]["FS_ALLOW_WRITE"] == "0", "被拒的升级没有打开写工具"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_sessions_list_reports_permission_and_legacy_rows_fall_back_to_read(work_dir: Path):
    store_dir = work_dir / "sessions"
    store_dir.mkdir(parents=True, exist_ok=True)
    transcript = store_dir / "legacy.jsonl"
    transcript.write_text("\n", encoding="utf-8")
    legacy = {
        "version": 1,
        "sessions": [
            {
                "session_id": "s-legacy-perm",
                "title": "旧会话",
                "created_at": 100,
                "updated_at": 200,
                "message_count": 2,
                "session_file": str(transcript),
            }
        ],
    }
    (store_dir / "index.json").write_text(json.dumps(legacy), encoding="utf-8")
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        session_persist=True,
        session_dir=store_dir,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            await client.post("/agent/stream", json={"prompt": "hi", "permission": "write"})
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    by_id = {row["session_id"]: row for row in body["sessions"]}
    assert by_id["s-legacy-perm"]["permission"] == "read", "历史行没有 permission = read，绝不猜 write"
    fresh = [row for sid, row in by_id.items() if sid != "s-legacy-perm"]
    assert [row["permission"] for row in fresh] == ["write"]
    stored = {
        row["session_id"]: row.get("permission")
        for row in json.loads((store_dir / "index.json").read_text(encoding="utf-8"))["sessions"]
    }
    assert stored["s-legacy-perm"] is None, "读侧回落，不回头改写历史行"


# -- 6. 第三档 permission = full（完全权限，可执行命令）------------------------

def test_full_is_a_legal_permission_and_a_superset_of_write():
    """full = write 的全部 + shell（不是"替代 write"）：两个 server 都要在。"""
    assert modes.PERMISSIONS == ("read", "write", "full")
    assert modes.normalize_permission("full") == "full"
    assert modes.DEFAULT_PERMISSION == "read", "执行权限绝不能被省略拿到"

    assert modes.spec_for("work", "full").mcp_servers == (
        "ask",
        "agents",
        "cordis",
        "search",
        "comfy",
        "fs",
        "shell",
    )
    assert modes.spec_for("outbound", "full").mcp_servers == (
        "ask",
        "agents",
        "cordis",
        "search",
        "voice",
        "comfy",
        "fs",
        "shell",
    )
    full = modes.spec_for("work", "full")
    assert full.permission == "full"
    assert modes.SHELL_SERVER in full.mcp_servers and modes.FS_SERVER in full.mcp_servers
    assert full.tools == modes.spec_for("work").tools, "权限只加 server，不动 SDK 工具面"
    # 弱档不许沾到执行能力。
    assert "shell" not in modes.spec_for("work", "write").mcp_servers
    assert "shell" not in modes.spec_for("work").mcp_servers


def test_chat_with_full_is_refused_by_the_gate_table():
    with pytest.raises(modes.ModePermissionConflict) as refused:
        modes.spec_for("chat", "full")
    assert str(refused.value) == "chat mode does not support full permission; use mode=work"
    assert modes.spec_for("chat").mcp_servers == ("ask",), "被拒的组合不产生任何降级 spec"


def test_full_prompt_spells_out_the_gate_and_the_root_boundary():
    prompt = modes.spec_for("work", "full").prompt_suffix
    assert "shell_run" in prompt and '"server":"shell"' in prompt, "工具名与调用形状要写清"
    assert "仓库根" in prompt, "cwd 默认仓库根这句话必须在"
    assert "shell_denied" in prompt, "被拒的语义要提前说明，否则模型会换写法重试"
    assert "确认" in prompt and "白名单" in prompt, "闸门是提示词里必须讲清的条件"
    assert "fs_write" in prompt, "full 包含 write 的全部能力"
    assert "shell_run" not in modes.spec_for("work", "write").prompt_suffix, "write 档不许提执行"


def test_render_full_pins_the_root_and_the_confirmation_channel(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(mcp_config.SHELL_ASK_ENV, raising=False)
    rendered = mcp_config.render_mcp_config(mode="work", permission="full")["mcpServers"]
    assert list(rendered)[-2:] == ["fs", "shell"], "顺序即契约：fs 然后 shell"
    shell = rendered["shell"]
    assert shell["command"] == sys.executable, "解释器绝对路径（与 fs 同一条理由）"
    assert shell["args"] == ["backend/mcp/shell_server.py"]
    assert shell["env"] == {
        "SHELL_ROOT": str(mcp_config.repo_root()),
        mcp_config.SHELL_ASK_ENV: "http://127.0.0.1:8000",
    }
    # requestTimeoutMs 要盖住"一次确认最长等待 + 一条命令最长超时"（540s + 300s = 840s）。
    assert shell["requestTimeoutMs"] >= 840_000
    assert rendered["fs"]["env"] == {
        "FS_WRITE_ROOT": str(mcp_config.repo_root()),
        mcp_config.SHELL_ASK_ENV: "http://127.0.0.1:8000",
        "FS_ALLOW_WRITE": "1",
    }, "fs 的根与 shell 同一个（工作目录），确认通道也一样；full 档写工具是开的"
    assert "shell" not in mcp_config.render_mcp_config(mode="work", permission="write")["mcpServers"]
    assert mcp_config.server_names("outbound", "full")[-1] == "shell"


def test_shell_ask_backend_url_is_overridable_and_trimmed(monkeypatch: pytest.MonkeyPatch):
    """后端跑在别的端口（18080）时，.mcp.json 里注入的就是那个端口 —— 否则确认发不到人。"""
    monkeypatch.setenv(mcp_config.SHELL_ASK_ENV, "http://127.0.0.1:18080/")
    rendered = mcp_config.render_mcp_config(mode="work", permission="full")["mcpServers"]
    assert rendered["shell"]["env"][mcp_config.SHELL_ASK_ENV] == "http://127.0.0.1:18080"


def test_stream_permission_full_mounts_fs_and_shell(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            raw = await client.post("/agent/stream", json={"prompt": "hi", "permission": "full"})
            assert raw.status_code == 200, raw.text
            sid = parse_sse(raw.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            assert state["permission"] == "full"
            assert state["mcp_servers"] == [
                "ask",
                "agents",
                "cordis",
                "search",
                "comfy",
                "fs",
                "shell",
            ]
            on_disk = json.loads(
                (work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8")
            )["mcpServers"]
            assert list(on_disk) == state["mcp_servers"], "文件就是这台会话的快照"
            assert "SHELL_ROOT" in on_disk["shell"]["env"]
        finally:
            await shutdown(app, client)

    run(scenario())


def test_stream_refuses_chat_with_full_permission_422(work_dir: Path):
    settings = make_settings(mcp_config_path=work_dir / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            refused = await client.post(
                "/agent/stream", json={"prompt": "hi", "mode": "chat", "permission": "full"}
            )
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"] == (
                "chat mode does not support full permission; use mode=work"
            )
            assert len(app.state.runtime.registry) == 0, "被拒的组合不建会话"
        finally:
            await shutdown(app, client)

    run(scenario())


def test_session_permission_full_is_stored_and_fixed(work_dir: Path):
    """full 会进台账、/sessions 原样报回，并且同会话换档 -> 409（与 read/write 同一条规则）。"""
    store_dir = work_dir / "sessions"
    store_dir.mkdir(parents=True, exist_ok=True)
    settings = make_settings(
        mcp_config_path=work_dir / mcp_config.MCP_FILENAME,
        session_persist=True,
        session_dir=store_dir,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = await client.post("/agent/stream", json={"prompt": "hi", "permission": "full"})
            assert first.status_code == 200, first.text
            sid = parse_sse(first.text)[0]["data"]["session_id"]
            listed = (await client.get("/sessions")).json()["sessions"]
            assert [row["permission"] for row in listed if row["session_id"] == sid] == ["full"]
            downgrade = await client.post(
                "/agent/stream",
                json={"prompt": "hi", "session_id": sid, "permission": "read"},
            )
            assert downgrade.status_code == 409, downgrade.text
            assert downgrade.json()["detail"] == (
                "permission is fixed for this session; start a new session to switch"
            )
        finally:
            await shutdown(app, client)

    run(scenario())
    stored = json.loads((store_dir / "index.json").read_text(encoding="utf-8"))["sessions"]
    assert [row.get("permission") for row in stored] == ["full"]

