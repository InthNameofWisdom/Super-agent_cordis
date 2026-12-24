"""会话级工作目录（workspace）+ 目录外访问申请权限（docs/plan-ui.md §7.5.2 / §7.5.3）。

三组不变量：

1. **workspace 是会话属性，会话内固定**：`POST /agent/stream` 收绝对路径（省略 = 仓库根），
   不存在的目录 / 文件 / 相对路径一律 422；同会话换 workspace 是 409（与 mode / permission 同款）；
   `/state` 与 `/sessions` 都回报它，旧行缺字段回落仓库根。
2. **fs / shell 的根跟着 workspace 走**：`.mcp.json` 里 `FS_WRITE_ROOT` / `SHELL_ROOT` = workspace。
3. **越界 → 申请权限（本会话记住）**：fs 先查 `GET /internal/grants`（命中就放行），没命中弹
   `POST /internal/questions`（带 `grant`），答「允许」才放行且由后端记进该会话；拒绝/超时/没有
   确认通道 → `fs_outside_root`；没有活跃 turn 时 `/internal/grants` 是 409。

已知限制（docs/plan-subagents.md §0.20）：**SDK 自带的 read/ls/grep/find 不受 workspace 约束**，
这一版只有 fs_write / fs_edit / shell_run 这几个我们自己的工具受约束。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import mcp_config, modes
from app.config import ROOT_DIR, Settings
from app.main import create_app
from app.sessions import SessionRegistry, SessionWorkspaceConflict

from .helpers import parse_sse

BACKEND_DIR = Path(__file__).resolve().parents[1]
WORK_ROOT = BACKEND_DIR / ".test-workspace"
FS_SERVER_PATH = BACKEND_DIR / "mcp" / "fs_server.py"
ALLOW_LABEL = "允许"
DENY_LABEL = "拒绝"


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


async def open_app(settings: Settings, client_addr: tuple[str, int] = ("127.0.0.1", 43111)):
    app = create_app(settings)
    await app.state.runtime.start()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client_addr), base_url="http://test"
    )
    return app, client


async def shutdown(app, client) -> None:
    await client.aclose()
    await app.state.runtime.aclose()


async def wait_until(predicate, timeout: float = 10.0, label: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {label}")


class Workspaces:
    """两个真目录：A 是本次会话的工作目录，B 是"工作目录之外"的目标。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.a = base / "a"
        self.b = base / "b"
        self.a.mkdir(parents=True)
        self.b.mkdir(parents=True)
        self.file = base / "not-a-dir.txt"
        self.file.write_text("x", encoding="utf-8")


@pytest.fixture()
def ws() -> Workspaces:
    base = WORK_ROOT / ("w-" + uuid.uuid4().hex[:8])
    base.mkdir(parents=True, exist_ok=True)
    subject = Workspaces(base)
    try:
        yield subject
    finally:
        shutil.rmtree(base, ignore_errors=True)


# -- 1. workspace 是会话属性，会话内固定 --------------------------------------


def test_omitted_workspace_is_the_repo_root(ws: Workspaces):
    settings = make_settings(mcp_config_path=ws.base / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            raw = await client.post("/agent/stream", json={"prompt": "hi"})
            assert raw.status_code == 200, raw.text
            sid = parse_sse(raw.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            listing = (await client.get("/sessions")).json()
            return state, listing
        finally:
            await shutdown(app, client)

    state, listing = run(scenario())
    assert state["workspace"] == str(ROOT_DIR), "省略 workspace = 仓库根（resolve 之后的绝对路径）"
    rows = listing["sessions"]
    assert [row["workspace"] for row in rows] == [str(ROOT_DIR)]


def test_explicit_workspace_is_reported_and_mounted(ws: Workspaces):
    settings = make_settings(mcp_config_path=ws.base / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            raw = await client.post(
                "/agent/stream",
                json={"prompt": "hi", "permission": "write", "workspace": str(ws.a)},
            )
            assert raw.status_code == 200, raw.text
            sid = parse_sse(raw.text)[0]["data"]["session_id"]
            state = (await client.get(f"/agent/{sid}/state")).json()
            listing = (await client.get("/sessions")).json()
            return state, listing
        finally:
            await shutdown(app, client)

    state, listing = run(scenario())
    assert state["workspace"] == str(ws.a.resolve())
    assert [row["workspace"] for row in listing["sessions"]] == [str(ws.a.resolve())]
    on_disk = json.loads((ws.base / mcp_config.MCP_FILENAME).read_text(encoding="utf-8"))
    assert on_disk["mcpServers"]["fs"]["env"]["FS_WRITE_ROOT"] == str(ws.a.resolve())


@pytest.mark.parametrize("bad", ["missing", "file", "relative"])
def test_unusable_workspace_is_422(ws: Workspaces, bad: str):
    settings = make_settings(mcp_config_path=ws.base / mcp_config.MCP_FILENAME)
    wanted = {
        "missing": str(ws.base / "no-such-dir"),
        "file": str(ws.file),
        "relative": "backend",
    }[bad]

    async def scenario():
        app, client = await open_app(settings)
        try:
            return await client.post("/agent/stream", json={"prompt": "hi", "workspace": wanted})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "workspace" in detail, detail
    if bad == "missing":
        assert "does not exist" in detail
    if bad == "file":
        assert "not a directory" in detail
    if bad == "relative":
        assert "absolute path" in detail


def test_switching_workspace_on_a_live_session_is_409(ws: Workspaces):
    settings = make_settings(mcp_config_path=ws.base / mcp_config.MCP_FILENAME)

    async def scenario():
        app, client = await open_app(settings)
        try:
            first = await client.post(
                "/agent/stream", json={"prompt": "hi", "workspace": str(ws.a)}
            )
            assert first.status_code == 200, first.text
            sid = parse_sse(first.text)[0]["data"]["session_id"]
            moved = await client.post(
                "/agent/stream",
                json={"prompt": "hi again", "session_id": sid, "workspace": str(ws.b)},
            )
            same = await client.post(
                "/agent/stream",
                json={"prompt": "hi again", "session_id": sid, "workspace": str(ws.a)},
            )
            return moved, same
        finally:
            await shutdown(app, client)

    moved, same = run(scenario())
    assert moved.status_code == 409, moved.text
    assert moved.json() == {
        "detail": "workspace is fixed for this session; start a new session to switch"
    }
    assert same.status_code == 200, "同一个 workspace 再来一轮是允许的（只有换目录才是 409）"


def test_registry_refuses_a_workspace_change(ws: Workspaces):
    async def factory(sid, *, title=None, resume_file=None, mode=None, workspace=None):
        return object()

    async def scenario():
        registry = SessionRegistry(factory, sweep_interval=3600.0)
        entry, _ = await registry.get_or_create("s-ws", mode="work", workspace=str(ws.a))
        assert entry.workspace == str(ws.a.resolve())
        with pytest.raises(SessionWorkspaceConflict):
            await registry.get_or_create("s-ws", mode="work", workspace=str(ws.b))
        same, created = await registry.get_or_create("s-ws", mode="work", workspace=str(ws.a))
        assert same is entry and created is False

    run(scenario())


def test_legacy_row_without_workspace_falls_back_to_the_repo_root(ws: Workspaces):
    store_dir = ws.base / "sessions"
    store_dir.mkdir(parents=True)
    transcript = store_dir / "legacy.jsonl"
    transcript.write_text("\n", encoding="utf-8")
    legacy = {
        "version": 1,
        "sessions": [
            {
                "session_id": "s-legacy-ws",
                "title": "旧会话",
                "created_at": 100,
                "updated_at": 200,
                "message_count": 2,
                "session_file": str(transcript),
                "mode": "work",
                "permission": "read",
            }
        ],
    }
    (store_dir / "index.json").write_text(json.dumps(legacy), encoding="utf-8")
    settings = make_settings(
        mcp_config_path=ws.base / mcp_config.MCP_FILENAME,
        session_persist=True,
        session_dir=store_dir,
    )

    async def scenario():
        app, client = await open_app(settings)
        try:
            await client.post("/agent/stream", json={"prompt": "hi", "workspace": str(ws.a)})
            return (await client.get("/sessions")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    by_id = {row["session_id"]: row for row in body["sessions"]}
    assert by_id["s-legacy-ws"]["workspace"] == str(ROOT_DIR), "历史行没有 workspace = 仓库根"
    fresh = [row for sid, row in by_id.items() if sid != "s-legacy-ws"]
    assert [row["workspace"] for row in fresh] == [str(ws.a.resolve())]
    stored = {
        row["session_id"]: row.get("workspace")
        for row in json.loads((store_dir / "index.json").read_text(encoding="utf-8"))["sessions"]
    }
    assert stored["s-legacy-ws"] is None, "读侧回落，不回头改写历史行"


# -- 2. fs / shell 的根跟着 workspace 走 --------------------------------------


def test_render_pins_the_workspace_as_the_fs_and_shell_root(ws: Workspaces):
    rendered = mcp_config.render_mcp_config(
        mode="work", permission="full", workspace=str(ws.a)
    )["mcpServers"]
    assert rendered["fs"]["env"]["FS_WRITE_ROOT"] == str(ws.a.resolve())
    assert rendered["shell"]["env"]["SHELL_ROOT"] == str(ws.a.resolve()), "shell 的根同一个 workspace"
    assert rendered["fs"]["env"][mcp_config.SHELL_ASK_ENV] == "http://127.0.0.1:8000", "越界申请通道"
    assert rendered["shell"]["env"][mcp_config.SHELL_ASK_ENV] == "http://127.0.0.1:8000"


def test_render_without_workspace_defaults_to_the_repo_root():
    rendered = mcp_config.render_mcp_config(mode="work", permission="write")["mcpServers"]
    assert rendered["fs"]["env"]["FS_WRITE_ROOT"] == str(mcp_config.repo_root())


def test_config_content_changes_when_the_workspace_changes(ws: Workspaces):
    target = ws.base / mcp_config.MCP_FILENAME
    first = mcp_config.write_mcp_config(
        target, mode="work", permission="write", workspace=str(ws.a)
    )
    assert first == target
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["fs"]["env"][
        "FS_WRITE_ROOT"
    ] == str(ws.a.resolve())
    stale = 1_600_000_000
    os_utime = __import__("os").utime
    os_utime(target, (stale, stale))

    mcp_config.write_mcp_config(target, mode="work", permission="write", workspace=str(ws.a))
    assert int(target.stat().st_mtime) == stale, "同一个 workspace 再渲染一次不动文件"
    mcp_config.write_mcp_config(target, mode="work", permission="write", workspace=str(ws.b))
    assert int(target.stat().st_mtime) != stale, "换了 workspace 内容变了，必须写下去"
    assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["fs"]["env"][
        "FS_WRITE_ROOT"
    ] == str(ws.b.resolve())


# -- 3. fs_server：越界 -> 查授权 -> 弹问题 ------------------------------------


def _load_fs_server():
    import importlib.util

    spec = importlib.util.spec_from_file_location("fs_server_under_test", FS_SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fs_server = _load_fs_server()


class FakeResponse:
    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


class FakeBackend:
    """假后端：`GET /internal/grants` 给一张授权表，`POST /internal/questions` 按脚本作答。"""

    ASK = "/internal/questions"
    GRANTS = "/internal/grants"

    def __init__(self, *, grants: list[str] | None = None, allow: bool = True) -> None:
        self.grants = list(grants or [])
        self.allow = allow
        self.questions: list[dict[str, Any]] = []
        self.grant_lookups = 0

    def urlopen(self, request: urllib.request.Request, timeout: float | None = None) -> FakeResponse:
        url = request.full_url
        if url.endswith(self.GRANTS):
            self.grant_lookups += 1
            return FakeResponse(200, {"grants": self.grants, "session_id": "s-test"})
        if url.endswith(self.ASK):
            self.questions.append(json.loads(request.data.decode("utf-8")))
            label = ALLOW_LABEL if self.allow else DENY_LABEL
            return FakeResponse(
                200,
                {
                    "question_id": "q-test",
                    "status": "answered",
                    "answer": {"labels": [label], "custom": None},
                },
            )
        raise AssertionError(f"unexpected url {url}")


def install_backend(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    monkeypatch.setenv(fs_server.ASK_BACKEND_ENV, "http://127.0.0.1:9")
    # §0.21：`fs_write`/`fs_edit` 只在 FS_ALLOW_WRITE 为真时可用（= permission write/full）。
    # 这些用例测的是越界申请的路径规则，用的都是写工具，所以显式把写工具打开。
    monkeypatch.setenv(fs_server.ALLOW_WRITE_ENV, "1")
    monkeypatch.setattr(urllib.request, "urlopen", backend.urlopen)


class FsGuard:
    def __init__(self, root: Path, outside: Path) -> None:
        self.root = root
        self.outside = outside

    def call(self, name: str, arguments: Any) -> tuple[dict[str, Any], bool]:
        result = fs_server.call_tool(name, arguments, self.root)
        return json.loads(result["content"][0]["text"]), bool(result["isError"])


def guard_for(ws: Workspaces) -> FsGuard:
    return FsGuard(ws.a, ws.b)


def test_fs_outside_write_is_allowed_when_the_session_already_holds_the_grant(
    ws: Workspaces, monkeypatch: pytest.MonkeyPatch
):
    guard = guard_for(ws)
    target = ws.b / "granted.txt"
    backend = FakeBackend(grants=[str(ws.b.resolve())])
    install_backend(monkeypatch, backend)

    payload, is_error = guard.call("fs_write", {"path": str(target), "content": "写在外面"})
    assert is_error is False, payload
    assert payload["ok"] is True
    assert target.read_text(encoding="utf-8") == "写在外面", "拿到授权就真的写了"
    assert backend.grant_lookups == 1, "先问后端这个会话已经批准过什么"
    assert backend.questions == [], "已经批准过的路径不再弹第二次"


def test_fs_outside_write_asks_the_user_and_writes_when_allowed(
    ws: Workspaces, monkeypatch: pytest.MonkeyPatch
):
    guard = guard_for(ws)
    target = ws.b / "asked.txt"
    backend = FakeBackend(allow=True)
    install_backend(monkeypatch, backend)

    payload, is_error = guard.call("fs_write", {"path": str(target), "content": "批准后写入"})
    assert is_error is False, payload
    assert target.read_text(encoding="utf-8") == "批准后写入"
    assert len(backend.questions) == 1
    asked = backend.questions[0]
    assert asked["header"] == "访问工作目录外的路径？"
    assert asked["options"] == [{"label": ALLOW_LABEL}, {"label": DENY_LABEL}]
    assert asked["allow_custom"] is False
    assert asked["multi_select"] is False
    assert asked["grant"] == {"kind": "outside_path", "path": str(target.resolve())}, "授权粒度=目标路径"
    assert "写入" in asked["question"], "问题里要写明操作"
    assert str(target.resolve()) in asked["question"], "问题里要写明目标路径"


def test_fs_outside_write_denied_is_fs_outside_root_and_writes_nothing(
    ws: Workspaces, monkeypatch: pytest.MonkeyPatch
):
    guard = guard_for(ws)
    target = ws.b / "denied.txt"
    backend = FakeBackend(allow=False)
    install_backend(monkeypatch, backend)

    payload, is_error = guard.call("fs_write", {"path": str(target), "content": "不该落盘"})
    assert is_error is True
    assert payload["ok"] is False
    assert payload["error"]["code"] == "fs_outside_root", "错误码不变，语义补上『未获授权』"
    assert "未获授权" in payload["error"]["message"], payload["error"]["message"]
    assert not target.exists(), "拒绝时一个字节都不许落盘"
    assert len(backend.questions) == 1, "被拒也要真的问过用户"


def test_fs_outside_edit_goes_through_the_same_gate(ws: Workspaces, monkeypatch: pytest.MonkeyPatch):
    guard = guard_for(ws)
    target = ws.b / "victim.txt"
    target.write_text("原文", encoding="utf-8")
    backend = FakeBackend(allow=False)
    install_backend(monkeypatch, backend)

    payload, is_error = guard.call(
        "fs_edit", {"path": str(target), "edits": [{"oldText": "原文", "newText": "改"}]}
    )
    assert is_error is True and payload["error"]["code"] == "fs_outside_root"
    assert target.read_text(encoding="utf-8") == "原文"
    assert "编辑" in backend.questions[0]["question"], "fs_edit 的问题里写的是『编辑』"


def test_fs_outside_without_a_confirmation_channel_is_refused_without_any_request(
    ws: Workspaces, monkeypatch: pytest.MonkeyPatch
):
    guard = guard_for(ws)
    target = ws.b / "nochannel.txt"
    monkeypatch.delenv(fs_server.ASK_BACKEND_ENV, raising=False)
    monkeypatch.setenv(fs_server.ALLOW_WRITE_ENV, "1")  # 用的是写工具（FS_ALLOW_WRITE 见 §0.21）

    def boom(request, timeout=None):  # noqa: ANN001 - 不该被调到
        raise AssertionError("没有确认通道时不应该发任何 HTTP 请求")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    payload, is_error = guard.call("fs_write", {"path": str(target), "content": "x"})
    assert is_error is True
    assert payload["error"]["code"] == "fs_outside_root"
    assert "未获授权" in payload["error"]["message"]
    assert not target.exists()


def test_fs_inside_the_workspace_never_consults_grants(
    ws: Workspaces, monkeypatch: pytest.MonkeyPatch
):
    guard = guard_for(ws)
    backend = FakeBackend(grants=[])
    install_backend(monkeypatch, backend)

    payload, is_error = guard.call("fs_write", {"path": "inner.txt", "content": "x"})
    assert is_error is False and payload["ok"] is True
    assert backend.grant_lookups == 0 and backend.questions == [], "工作目录内不需要任何申请"


# -- 4. 后端：grants 的归属与 /agent/{sid}/answer 的记账 -----------------------


def test_internal_grants_without_a_stream_is_409():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            return await client.get("/internal/grants")
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 409
    assert response.json() == {"detail": "no active turn"}


def test_internal_grants_from_non_loopback_is_403():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings, client_addr=("10.9.9.9", 50000))
        try:
            return await client.get("/internal/grants")
        finally:
            await shutdown(app, client)

    assert run(scenario()).status_code == 403


def test_answer_allow_records_the_grant_for_that_session_only():
    settings = make_settings(fake_step_delay=1.0, question_timeout=5.0)

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            stream_task = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "越界写一个文件"})
            )
            await wait_until(lambda: len(runtime.registry.streams) > 0, label="a live stream")
            session_id = runtime.registry.streams.session_ids()[0]

            outside = str(BACKEND_DIR / "outside-grant.txt")
            ask_task = asyncio.create_task(
                client.post(
                    "/internal/questions",
                    json={
                        "question": "写入工作目录之外的路径：" + outside,
                        "header": "访问工作目录外的路径？",
                        "options": [{"label": ALLOW_LABEL}, {"label": DENY_LABEL}],
                        "allow_custom": False,
                        "timeout_seconds": 5,
                        "grant": {"kind": "outside_path", "path": outside},
                    },
                )
            )
            await wait_until(
                lambda: bool(runtime.questions.pending_ids()), label="a registered question"
            )
            question_id = runtime.questions.pending_ids()[0]
            before = (await client.get("/internal/grants")).json()
            answer = await client.post(
                f"/agent/{session_id}/answer",
                json={"question_id": question_id, "labels": [ALLOW_LABEL], "custom": None},
            )
            await ask_task
            after = (await client.get("/internal/grants")).json()
            other = (await client.get("/internal/grants")).json()
            stream = await stream_task
            return session_id, before, answer, after, other, stream.status_code
        finally:
            await shutdown(app, client)

    session_id, before, answer, after, other, status = run(scenario())
    assert status == 200
    assert before["grants"] == [], "还没回答，什么都不该被批准"
    assert answer.status_code == 200
    assert after == {"grants": [str(Path(BACKEND_DIR / "outside-grant.txt").resolve())], "session_id": session_id}
    assert other == after
    assert session_id


def test_answer_deny_records_nothing():
    settings = make_settings(fake_step_delay=1.0, question_timeout=5.0)

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            stream_task = asyncio.create_task(
                client.post("/agent/stream", json={"prompt": "越界写一个文件"})
            )
            await wait_until(lambda: len(runtime.registry.streams) > 0, label="a live stream")
            session_id = runtime.registry.streams.session_ids()[0]
            ask_task = asyncio.create_task(
                client.post(
                    "/internal/questions",
                    json={
                        "question": "写入工作目录之外的路径：X",
                        "header": "访问工作目录外的路径？",
                        "options": [{"label": ALLOW_LABEL}, {"label": DENY_LABEL}],
                        "allow_custom": False,
                        "timeout_seconds": 5,
                        "grant": {"kind": "outside_path", "path": "/tmp/never-granted"},
                    },
                )
            )
            await wait_until(
                lambda: bool(runtime.questions.pending_ids()), label="a registered question"
            )
            question_id = runtime.questions.pending_ids()[0]
            await client.post(
                f"/agent/{session_id}/answer",
                json={"question_id": question_id, "labels": [DENY_LABEL], "custom": None},
            )
            await ask_task
            grants = (await client.get("/internal/grants")).json()
            await stream_task
            return grants
        finally:
            await shutdown(app, client)

    assert run(scenario())["grants"] == [], "答『拒绝』不产生任何授权"


def test_grants_die_with_the_session():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            raw = await client.post("/agent/stream", json={"prompt": "hi"})
            assert raw.status_code == 200, raw.text
            session_id = parse_sse(raw.text)[0]["data"]["session_id"]
            runtime.record_grant(session_id, str(BACKEND_DIR / "outside.txt"))
            granted = runtime.grants_for(session_id)
            await client.delete(f"/sessions/{session_id}")
            return granted, runtime.grants_for(session_id)
        finally:
            await shutdown(app, client)

    granted, after = run(scenario())
    assert granted and after == [], "会话关闭即失效（不做永久授权）"


def test_active_session_is_only_answerable_when_exactly_one_is_streaming():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        runtime = app.state.runtime
        try:
            assert runtime.active_session_id() is None, "没有活跃 turn -> 说不清是谁"
            queue_a: asyncio.Queue[Any] = asyncio.Queue()
            queue_b: asyncio.Queue[Any] = asyncio.Queue()
            runtime.registry.streams.register("s-a", queue_a)
            assert runtime.active_session_id() == "s-a"
            runtime.registry.streams.register("s-b", queue_b)
            assert runtime.active_session_id() is None, "两个会话同时在跑 -> 不猜，宁可不给授权"
            assert runtime.grants_for(runtime.active_session_id()) == []
            return True
        finally:
            await shutdown(app, client)

    assert run(scenario()) is True


# -- 5. GET /fs/browse：服务端目录浏览器 --------------------------------------


def test_browse_lists_subdirectories_only(ws: Workspaces):
    (ws.a / "sub-one").mkdir()
    (ws.a / "sub-two").mkdir()
    (ws.a / "a-file.txt").write_text("x", encoding="utf-8")
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            return await client.get("/fs/browse", params={"path": str(ws.a)})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["path"] == str(ws.a.resolve())
    assert body["parent"] == str(ws.a.resolve().parent)
    names = [entry["name"] for entry in body["entries"]]
    assert names == ["sub-one", "sub-two"], "只列目录，文件不出现"
    for entry in body["entries"]:
        assert entry["is_dir"] is True
        assert set(entry) == {"name", "path", "is_dir"}
        assert Path(entry["path"]).is_dir()
        assert Path(entry["path"]).parent == ws.a.resolve()


def test_browse_without_a_path_lists_the_roots():
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            return (await client.get("/fs/browse")).json()
        finally:
            await shutdown(app, client)

    body = run(scenario())
    assert body["path"] is None and body["parent"] is None
    entries = body["entries"]
    assert entries, "至少要列出一个根"
    if __import__("os").name == "nt":
        assert all(entry["name"].endswith(":\\") for entry in entries), entries
    else:
        assert [entry["path"] for entry in entries] == ["/"]
    for entry in entries:
        assert entry["is_dir"] is True and Path(entry["path"]).is_dir()


def test_browse_reports_bad_paths(ws: Workspaces):
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            missing = await client.get("/fs/browse", params={"path": str(ws.base / "nope")})
            a_file = await client.get("/fs/browse", params={"path": str(ws.file)})
            relative = await client.get("/fs/browse", params={"path": "backend"})
            return missing, a_file, relative
        finally:
            await shutdown(app, client)

    missing, a_file, relative = run(scenario())
    assert missing.status_code == 404, missing.text
    assert a_file.status_code == 404, a_file.text
    assert relative.status_code == 422, relative.text
    assert "absolute path" in relative.json()["detail"]


def test_browse_is_not_limited_to_the_session_workspace(ws: Workspaces):
    """它是"选目录"用的，必须能到处看 —— 别把它缩到 workspace 里。"""
    settings = make_settings()

    async def scenario():
        app, client = await open_app(settings)
        try:
            raw = await client.post(
                "/agent/stream", json={"prompt": "hi", "workspace": str(ws.a)}
            )
            assert raw.status_code == 200
            return await client.get("/fs/browse", params={"path": str(ws.b)})
        finally:
            await shutdown(app, client)

    response = run(scenario())
    assert response.status_code == 200, response.text
    assert response.json()["path"] == str(ws.b.resolve())


# -- 6. 提示词不许说假话 ------------------------------------------------------


def test_write_prompt_does_not_claim_reads_are_blocked():
    """§0.21 反转了这条：读现在**也**受工作目录约束（走 fs_read/fs_ls/fs_grep/fs_find），
    所以提示词里那句"读工具不受工作目录约束"的免责必须消失，换成"读也用这把尺子"。"""
    prompt = modes.spec_for("work", "write").prompt_suffix
    assert "读工具不受工作目录约束" not in prompt, "那句话现在是假话（读也受管）"
    assert "读也用这把尺子" in prompt, "必须如实说明读同样受约束、同样会申请授权"
    assert "工作目录" in prompt, "边界现在是工作目录，不是写死的仓库根"


def test_sdk_cwd_stays_at_the_mcp_config_dir_even_when_workspace_differs(ws: Workspaces, monkeypatch):
    """SDK 在 Session.create(cwd) 时读 <cwd>/.mcp.json —— cwd 必须是配置所在目录。

    曾经把 cwd 设成 workspace：那个目录里没有 .mcp.json，session.tools() 变成 []，
    而读工具现在全走 fs（§0.21），于是自定义 workspace 的会话一个工具都没有。
    """
    import super_sdk

    captured: dict[str, Any] = {}

    class DummySession:
        async def aclose(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def fake_create(**kwargs: Any) -> DummySession:
        captured.update(kwargs)
        return DummySession()

    monkeypatch.setattr(super_sdk.Session, "create", fake_create)
    settings = make_settings(
        mode="real",
        provider="local",
        model="qwen3.8-27b",
        api_key="k",
        mcp_config_path=ws.base / mcp_config.MCP_FILENAME,
    )
    runtime = create_app(settings).state.runtime
    run(runtime._spawn_session(("mcp",), "sys", persist=False, workspace=str(ws.a)))

    assert Path(captured["cwd"]).resolve() == ws.base.resolve()
    assert Path(captured["cwd"]).resolve() != ws.a.resolve()



def test_full_prompt_says_the_command_itself_is_not_path_sandboxed():
    prompt = modes.spec_for("work", "full").prompt_suffix
    assert "命令本身不做沙箱隔离" in prompt
    assert "工作目录" in prompt
