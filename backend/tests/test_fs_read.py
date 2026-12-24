"""`fs` 只读工具（§0.21「读也受 workspace 约束」）：`fs_read` / `fs_ls` / `fs_grep` / `fs_find`。

为什么要有这个文件：SDK 自带的 `read`/`ls`/`grep`/`find` **不做任何 cwd 校验**（§0.17 实测
`read` 能读 `C:\\Windows\\win.ini`），所以它们被从工具面摘掉了（`modes.WORK_TOOLS == ("mcp",)`），
读能力改由我们自己的 `fs` server 提供。这里证明四件事：

1. 四个只读工具在根内**真的能用**（读文件/按行切片、列目录含子目录、grep 匹配与截断、find 文件名）；
2. 越界走**同一套** grant 流程（`GET /internal/grants` 命中放行 -> 否则弹问题 -> 允许执行 / 拒绝
   `fs_outside_root`；没有 `MCP_ASK_BACKEND_URL` = 没有通道 = 拒绝，且一个 HTTP 都不发）；
3. `FS_ALLOW_WRITE` 缺失/为 0 时 `tools/list` 只有 4 个只读工具，为 1 时有 6 个，而且
   read 档下**直接 call `fs_write` 也调不动**（fail closed，不是只"不在清单里"）；
4. `modes`/`mcp_config`: read 档也挂 `fs`（`FS_ALLOW_WRITE=0`），chat 不挂。

目录一律用仓库内的私有目录（与 test_fs_guard.py 同源：这个沙箱里 OS 临时目录不可列）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

from app import mcp_config, modes

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = BACKEND_DIR / "mcp" / "fs_server.py"
TEST_ROOT = BACKEND_DIR / ".test-fs"
ONE_MB = 1024 * 1024
ALLOW_LABEL = "允许"
DENY_LABEL = "拒绝"


def _load_server():
    """`backend/mcp` 不是包（MCP 服务器都是脚本），按路径加载，测的就是真文件。"""
    spec = importlib.util.spec_from_file_location("fs_server_read_under_test", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fs_server = _load_server()


class Guard:
    """一个建好的根 + 一个在根外的兄弟目录（越界的合法目标）。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "root"
        self.outside = base / "outside"
        self.root.mkdir(parents=True)
        self.outside.mkdir(parents=True)
        # 根内结构：a.txt / sub/b.txt / sub/deep/c.txt
        (self.root / "a.txt").write_text("第一行\nalpha\n第三行\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "b.txt").write_text("beta line\nsecond\n", encoding="utf-8")
        (self.root / "sub" / "deep").mkdir()
        (self.root / "sub" / "deep" / "c.py").write_text("print('c')\n", encoding="utf-8")
        # 根外：越界读的目标
        (self.outside / "secret.txt").write_text("根外的秘密内容\n", encoding="utf-8")

    def call(self, name: str, arguments: Any) -> tuple[dict[str, Any], bool]:
        result = fs_server.call_tool(name, arguments, self.root)
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result["isError"])


@pytest.fixture()
def guard() -> Guard:
    base = TEST_ROOT / ("r-" + uuid.uuid4().hex[:8])
    base.mkdir(parents=True, exist_ok=True)
    subject = Guard(base)
    try:
        yield subject
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_confirmation_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认把确认通道摘掉：越界一律拒绝（要测"弹问题"的用例自己 install_backend）。"""
    monkeypatch.delenv(fs_server.ASK_BACKEND_ENV, raising=False)
    monkeypatch.delenv(fs_server.ALLOW_WRITE_ENV, raising=False)


class FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return json.dumps(self._body, ensure_ascii=False).encode("utf-8")

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


class FakeBackend:
    """假后端：`GET /internal/grants` + `POST /internal/questions`（与真后端的返回体同形）。"""

    GRANTS = "/internal/grants"
    ASK = "/internal/questions"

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
    monkeypatch.setattr(urllib.request, "urlopen", backend.urlopen)


def _expect(payload: dict[str, Any], is_error: bool, code: str | None = None) -> dict[str, Any]:
    assert is_error is True, payload
    assert payload["ok"] is False
    assert set(payload["error"]) == {"code", "message"}
    assert payload["error"]["message"].strip()
    if code is not None:
        assert payload["error"]["code"] == code, payload["error"]
    return payload["error"]


# -- 1. 四个只读工具的正向用例 ------------------------------------------------


def test_read_returns_the_whole_file_and_reports_total_lines(guard: Guard):
    payload, is_error = guard.call("fs_read", {"path": "a.txt"})
    assert is_error is False, payload
    assert payload["path"] == "a.txt"
    assert payload["content"] == "第一行\nalpha\n第三行"
    assert payload["lines"] == 3, "lines 是文件总行数（末尾换行不算幽灵行）"
    assert payload["truncated"] is False


def test_read_slices_by_line_with_offset_and_limit(guard: Guard):
    payload, is_error = guard.call("fs_read", {"path": "a.txt", "offset": 2, "limit": 1})
    assert is_error is False, payload
    assert payload["content"] == "alpha"
    assert payload["lines"] == 3, "切片不改变总数"
    assert payload["truncated"] is True, "只拿到一段就得说 truncated"


def test_read_can_read_a_nested_file_inside_the_root(guard: Guard):
    payload, is_error = guard.call("fs_read", {"path": "sub/deep/c.py"})
    assert is_error is False, payload
    assert payload["path"] == "sub/deep/c.py" and payload["content"] == "print('c')"


def test_read_refuses_directories_missing_files_binaries_and_huge_files(guard: Guard):
    payload, is_error = guard.call("fs_read", {"path": "sub"})
    _expect(payload, is_error, "fs_is_directory")
    payload, is_error = guard.call("fs_read", {"path": "nope.txt"})
    _expect(payload, is_error, "fs_not_found")

    (guard.root / "bin.dat").write_bytes(b"abc\x00def")
    payload, is_error = guard.call("fs_read", {"path": "bin.dat"})
    _expect(payload, is_error, "fs_binary")

    (guard.root / "big.txt").write_text("a" * (ONE_MB + 1), encoding="utf-8")
    error = _expect(guard.call("fs_read", {"path": "big.txt"})[0], True, "fs_too_large")
    assert "不会截断" in error["message"], "超限要明确说没截断（否则模型以为文件就这么大）"


def test_read_rejects_bad_line_arguments(guard: Guard):
    for bad in ({"offset": 0}, {"limit": 0}, {"offset": "2"}, {"limit": True}):
        payload, is_error = guard.call("fs_read", {"path": "a.txt", **bad})
        _expect(payload, is_error, "fs_bad_args")


def test_ls_defaults_to_the_root_and_lists_subdirectories(guard: Guard):
    payload, is_error = guard.call("fs_ls", {})
    assert is_error is False, payload
    assert payload["path"] == ".", "省略 path = 工作目录根"
    names = {entry["name"]: entry for entry in payload["entries"]}
    assert set(names) == {"a.txt", "sub"}
    assert names["sub"]["is_dir"] is True, "子目录也要给（模型才知道能进哪）"
    assert names["a.txt"]["is_dir"] is False and names["a.txt"]["size"] > 0


def test_ls_lists_a_subdirectory_and_refuses_a_file(guard: Guard):
    payload, is_error = guard.call("fs_ls", {"path": "sub"})
    assert is_error is False, payload
    assert {entry["name"] for entry in payload["entries"]} == {"b.txt", "deep"}
    payload, is_error = guard.call("fs_ls", {"path": "a.txt"})
    _expect(payload, is_error, "fs_not_a_directory")
    payload, is_error = guard.call("fs_ls", {"path": "no-such-dir"})
    _expect(payload, is_error, "fs_not_found")


def test_grep_matches_lines_with_one_based_line_numbers(guard: Guard):
    payload, is_error = guard.call("fs_grep", {"pattern": "alpha|beta"})
    assert is_error is False, payload
    assert payload["truncated"] is False
    found = {(item["path"], item["line"]): item["text"] for item in payload["matches"]}
    assert found[("a.txt", 2)] == "alpha"
    assert found[("sub/b.txt", 1)] == "beta line"


def test_grep_honours_glob_max_results_and_truncated(guard: Guard):
    payload, is_error = guard.call("fs_grep", {"pattern": "line|alpha", "glob": "*.txt"})
    assert is_error is False, payload
    assert all(item["path"].endswith(".txt") for item in payload["matches"]), "glob 过滤生效"

    payload, is_error = guard.call("fs_grep", {"pattern": ".", "max_results": 2})
    assert is_error is False, payload
    assert len(payload["matches"]) == 2 and payload["truncated"] is True, "max_results 截断要标出来"


def test_grep_on_a_single_file_and_with_a_bad_regex(guard: Guard):
    payload, is_error = guard.call("fs_grep", {"pattern": "third|second", "path": "sub/b.txt"})
    assert is_error is False, payload
    assert [item["line"] for item in payload["matches"]] == [2], "path 也可以就是那个文件"

    payload, is_error = guard.call("fs_grep", {"pattern": "[unclosed"})
    error = _expect(payload, is_error, "fs_bad_args")
    assert "正则" in error["message"]
    payload, is_error = guard.call("fs_grep", {})
    _expect(payload, is_error, "fs_bad_args")


def test_find_matches_file_names_by_glob_or_regex(guard: Guard):
    payload, is_error = guard.call("fs_find", {"name_glob": "*.txt"})
    assert is_error is False, payload
    assert set(payload["matches"]) == {"a.txt", "sub/b.txt"}

    payload, is_error = guard.call("fs_find", {"pattern": r"^c\.py$"})
    assert is_error is False, payload
    assert payload["matches"] == ["sub/deep/c.py"]

    payload, is_error = guard.call("fs_find", {"name_glob": "*.txt", "max_results": 1})
    assert is_error is False, payload
    assert len(payload["matches"]) == 1 and payload["truncated"] is True


def test_find_requires_a_matcher_and_rejects_a_bad_regex(guard: Guard):
    payload, is_error = guard.call("fs_find", {})
    _expect(payload, is_error, "fs_bad_args")
    payload, is_error = guard.call("fs_find", {"pattern": "*[bad"})
    _expect(payload, is_error, "fs_bad_args")


# -- 2. 越界：同一套 grant 流程 ------------------------------------------------


def test_outside_reads_are_allowed_when_the_session_already_holds_the_grant(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    backend = FakeBackend(grants=[str(guard.outside.resolve())])
    install_backend(monkeypatch, backend)
    payload, is_error = guard.call("fs_read", {"path": str(guard.outside / "secret.txt")})
    assert is_error is False, payload
    assert payload["content"] == "根外的秘密内容"
    assert backend.questions == [], "已批准的路径不再弹第二次"

    payload, is_error = guard.call("fs_ls", {"path": str(guard.outside)})
    assert is_error is False, payload
    payload, is_error = guard.call("fs_grep", {"pattern": "秘密", "path": str(guard.outside)})
    assert is_error is False, payload
    payload, is_error = guard.call("fs_find", {"name_glob": "*.txt", "path": str(guard.outside)})
    assert is_error is False, payload
    assert backend.questions == [], "四个只读工具都认同一份授权"


def _outside_args(tool: str, guard: Guard) -> dict[str, Any]:
    """四个只读工具各自的"越界"调用参数：fs_read 指向根外那个文件，其余拿根外目录当起点。"""
    if tool == "fs_read":
        return {"path": str(guard.outside / "secret.txt")}
    if tool == "fs_ls":
        return {"path": str(guard.outside)}
    if tool == "fs_grep":
        return {"pattern": "秘密", "path": str(guard.outside)}
    return {"name_glob": "*.txt", "path": str(guard.outside)}


@pytest.mark.parametrize("tool", ["fs_read", "fs_ls", "fs_grep", "fs_find"])
def test_outside_read_asks_the_user_then_runs_when_allowed(
    guard: Guard, monkeypatch: pytest.MonkeyPatch, tool: str
):
    backend = FakeBackend(allow=True)
    install_backend(monkeypatch, backend)
    arguments = _outside_args(tool, guard)
    payload, is_error = guard.call(tool, arguments)
    assert is_error is False, payload
    assert len(backend.questions) == 1, "越界必须弹一次问题"

    target = Path(arguments["path"]).resolve()
    question = backend.questions[0]
    assert question["header"] == "访问工作目录外的路径？"
    assert any(word in question["question"] for word in ("读取", "列举", "扫描")), "写明这是读操作"
    assert str(target) in question["question"], "问题正文要写明目标路径"
    assert "工作目录是" in question["question"], "也要说清本会话的工作目录在哪"
    assert question["options"] == [{"label": ALLOW_LABEL}, {"label": DENY_LABEL}]
    assert question["allow_custom"] is False and question["multi_select"] is False
    # 授权粒度 = 被请求的那个路径本身（最小权限，与写工具同一条）。
    assert question["grant"] == {"kind": "outside_path", "path": str(target)}


@pytest.mark.parametrize("tool", ["fs_read", "fs_ls", "fs_grep", "fs_find"])
def test_outside_read_denied_is_fs_outside_root_and_leaks_nothing(
    guard: Guard, monkeypatch: pytest.MonkeyPatch, tool: str
):
    backend = FakeBackend(allow=False)
    install_backend(monkeypatch, backend)
    payload, is_error = guard.call(tool, _outside_args(tool, guard))
    error = _expect(payload, is_error, "fs_outside_root")
    assert "未获授权" in error["message"]
    assert "matches" not in payload and "content" not in payload, "被拒就是被拒，不回任何内容"
    assert len(backend.questions) == 1


def test_outside_read_without_a_confirmation_channel_is_refused_without_any_request(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    """没有 `MCP_ASK_BACKEND_URL` = 没有通道 = 越界一律拒绝（fail closed），且不发任何 HTTP。"""

    def boom(request, timeout=None):  # noqa: ANN001 - 不该被调到
        raise AssertionError("没有确认通道时不应该发任何 HTTP 请求")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    payload, is_error = guard.call("fs_read", {"path": str(guard.outside / "secret.txt")})
    error = _expect(payload, is_error, "fs_outside_root")
    assert "没有确认通道" in error["message"]


def test_inside_reads_never_consult_grants(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    backend = FakeBackend()
    install_backend(monkeypatch, backend)
    payload, is_error = guard.call("fs_read", {"path": "a.txt"})
    assert is_error is False, payload
    assert backend.grant_lookups == 0 and backend.questions == [], "根内读不打扰任何人"


def _make_link(link: Path, target: Path) -> bool:
    """根内指向根外的链接：先试 symlink，Windows 上退回 junction（不需要管理员）。"""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name != "nt":
        return False
    import subprocess

    try:
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and link.exists()


def test_a_link_inside_the_root_pointing_outside_is_still_a_boundary(guard: Guard):
    """根内软链/junction 指向根外：resolve() 之后就只是"不在根内"，仍要走申请（未获授权 = 拒）。"""
    link = guard.root / "out_link"
    if not _make_link(link, guard.outside):
        pytest.skip("本机既建不出 symlink 也建不出 junction")
    try:
        payload, is_error = guard.call("fs_read", {"path": "out_link/secret.txt"})
        _expect(payload, is_error, "fs_outside_root")
        # 从根内那个链接当起点扫也一样被拦（grep/find 的起点同一条规则）。
        payload, is_error = guard.call("fs_grep", {"pattern": "秘密", "path": "out_link"})
        _expect(payload, is_error, "fs_outside_root")
    finally:
        for attempt in (os.rmdir, os.unlink):
            try:
                attempt(link)
                break
            except OSError:
                continue


# -- 3. FS_ALLOW_WRITE：read 档只有只读工具 ------------------------------------


def test_tools_list_has_only_the_four_read_tools_when_allow_write_is_absent():
    reply = fs_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in reply["result"]["tools"]]
    assert names == ["fs_read", "fs_ls", "fs_grep", "fs_find"], "缺失 = 关（fail closed）"


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_tools_list_stays_read_only_for_falsy_values(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv(fs_server.ALLOW_WRITE_ENV, value)
    reply = fs_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in reply["result"]["tools"]]
    assert names == ["fs_read", "fs_ls", "fs_grep", "fs_find"]


def test_tools_list_has_six_tools_when_allow_write_is_on(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(fs_server.ALLOW_WRITE_ENV, "1")
    reply = fs_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [tool["name"] for tool in reply["result"]["tools"]]
    assert names == ["fs_read", "fs_ls", "fs_grep", "fs_find", "fs_write", "fs_edit"]
    schemas = {tool["name"]: tool["inputSchema"] for tool in reply["result"]["tools"]}
    assert schemas["fs_read"]["required"] == ["path"]
    assert schemas["fs_ls"]["required"] == []
    assert schemas["fs_grep"]["required"] == ["pattern"]
    assert set(schemas["fs_grep"]["properties"]) == {"pattern", "path", "glob", "max_results"}
    assert set(schemas["fs_find"]["properties"]) == {"name_glob", "pattern", "path", "max_results"}


def test_write_tools_cannot_even_be_called_when_allow_write_is_off(guard: Guard):
    """清单里没有还不够：模型猜一个 fs_write 也必须调不动（fail closed 在 call_tool）。"""
    payload, is_error = guard.call("fs_write", {"path": "x.txt", "content": "x"})
    error = _expect(payload, is_error, "fs_bad_args")
    assert "FS_ALLOW_WRITE" in error["message"]
    payload, is_error = guard.call("fs_edit", {"path": "a.txt", "edits": [{"oldText": "a", "newText": "b"}]})
    _expect(payload, is_error, "fs_bad_args")
    assert not (guard.root / "x.txt").exists(), "被拒的写一个字节都没落盘"


# -- 4. 工具面：read/ls/grep/find 摘掉，fs 三档都挂 ---------------------------


def test_work_and_outbound_no_longer_hand_out_the_sdk_read_tools():
    for name in ("work", "outbound"):
        for permission in modes.PERMISSIONS:
            spec = modes.spec_for(name, permission)
            assert spec.tools == ("mcp",), f"{name}/{permission} 的工具面只剩 mcp 网关"
            for sdk_tool in ("read", "ls", "grep", "find"):
                assert sdk_tool not in spec.tools, f"SDK 自带 {sdk_tool} 不受 workspace 约束，必须摘掉"


def test_chat_keeps_no_fs_at_all():
    spec = modes.spec_for("chat", "read")
    assert spec.mcp_servers == ("ask",) and "fs" == modes.FS_SERVER
    assert modes.FS_SERVER not in spec.mcp_servers
    assert "mcp" in spec.tools


@pytest.mark.parametrize(
    ("permission", "allow_write"),
    [("read", "0"), ("write", "1"), ("full", "1")],
)
def test_fs_is_mounted_at_every_permission_with_the_right_write_switch(
    permission: str, allow_write: str
):
    for mode in ("work", "outbound"):
        rendered = mcp_config.render_mcp_config(mode=mode, permission=permission)["mcpServers"]
        assert modes.FS_SERVER in rendered, f"{mode}/{permission} 要挂 fs（读也受管）"
        env = rendered["fs"]["env"]
        assert env["FS_ALLOW_WRITE"] == allow_write
        assert env["FS_WRITE_ROOT"] == str(mcp_config.repo_root()), "根仍是 workspace（默认仓库根）"
        assert env[mcp_config.SHELL_ASK_ENV].startswith("http://"), "越界申请通道也在快照里"


def test_prompts_describe_the_fs_read_tools_and_drop_the_old_disclaimer():
    for name in ("work", "outbound"):
        prompt = modes.spec_for(name).prompt_suffix
        for tool in ("fs_read", "fs_ls", "fs_grep", "fs_find"):
            assert f'"{tool}"' in prompt, f"{name} 的提示词要点名 {tool}（模型只有 mcp 网关）"
        assert '"server":"fs"' in prompt, "调用形状必须写清楚"
        assert "offset" in prompt and "limit" in prompt, "参数形状要写清楚"
        assert "读工具不受工作目录约束" not in prompt, "旧免责现在是假话"
        assert "fs_outside_root" in prompt, "越界的错误码要提前说明"
    write_prompt = modes.spec_for("work", "write").prompt_suffix
    assert "读也用这把尺子" in write_prompt
