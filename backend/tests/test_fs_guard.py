"""`fs` 写工具（契约 v1.8.3 §3.9「工作权限」）：路径规则矩阵 + 结构化错误口径。

为什么这个文件比 server 本身还长：**SDK 不自带 cwd 约束**（实测 `write`/`edit` 能把文件写到
`%TEMP%`、改 `%TEMP%` 下的文件），所以"工作区内修改"这句话的全部内容就是这里的每一条路径规则。
一条规则漏了，模型就能在仓库外落盘，而现象是"看起来一切正常"。

三条不变量（缺一不可）：

1. `root.resolve()` + `(root / path).resolve()` + `is_relative_to(root)`：绝对路径越界、`..` 逃逸、
   根内符号链接指向根外，三种越界走同一个出口；
2. 失败永远是 `isError:true` + `{"ok":false,"error":{"code","message"}}` JSON 文本 —— 不是一行裸字符串，
   也不是异常栈；写盘前就拒绝，磁盘上不留任何痕迹；
3. 落盘是 `.part` + `os.replace`：读者要么看到旧内容要么看到新内容。

目录用仓库内的私有目录（这个沙箱里 OS 临时目录不可列）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = BACKEND_DIR / "mcp" / "fs_server.py"
TEST_ROOT = BACKEND_DIR / ".test-fs"
ONE_MB = 1024 * 1024


def _load_server():
    """`backend/mcp` 不是包（MCP 服务器都是脚本），按路径加载，测的就是真文件。"""
    spec = importlib.util.spec_from_file_location("fs_server_under_test", SERVER_PATH)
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

    def call(self, name: str, arguments: Any) -> tuple[dict[str, Any], bool]:
        result = fs_server.call_tool(name, arguments, self.root)
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result["isError"])


@pytest.fixture()
def guard() -> Guard:
    base = TEST_ROOT / ("g-" + uuid.uuid4().hex[:8])
    base.mkdir(parents=True, exist_ok=True)
    subject = Guard(base)
    try:
        yield subject
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(autouse=True)
def _write_tools_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """本文件测的是**写工具本身**的路径规则，所以把写工具打开（§0.21 起 `fs_write`/`fs_edit`
    只在 `FS_ALLOW_WRITE` 为真时可用，真实部署由 mcp_config 按 permission 注入）。
    read 档只有 4 个只读工具那一条在 `test_fs_read.py`。"""
    monkeypatch.setenv(fs_server.ALLOW_WRITE_ENV, "1")


def _make_dir_link(link: Path, target: Path) -> bool:
    """造一个目录软链：先试 os.symlink，Windows 上退回 junction（junction 不需要管理员）。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name != "nt":
        return False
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


def _remove_link(link: Path) -> None:
    for attempt in (os.rmdir, os.unlink):
        try:
            attempt(link)
            return
        except OSError:
            continue


def _expect(payload: dict[str, Any], is_error: bool, code: str | None = None) -> dict[str, Any]:
    assert is_error is True, payload
    assert payload["ok"] is False
    assert set(payload["error"]) == {"code", "message"}, "结构化错误只有 code/message 两个键"
    assert payload["error"]["message"].strip()
    if code is not None:
        assert payload["error"]["code"] == code, payload["error"]
    return payload["error"]


# -- 1. 根内：真的写进去了 ----------------------------------------------------

def test_write_inside_root_lands_on_disk_byte_for_byte(guard: Guard):
    payload, is_error = guard.call("fs_write", {"path": "notes/hello.txt", "content": "第一行\n第二行\n"})
    assert is_error is False, payload
    assert payload["ok"] is True
    assert payload["path"] == "notes/hello.txt"
    assert payload["created"] is True
    assert payload["bytes"] == len("第一行\n第二行\n".encode())
    target = guard.root / "notes" / "hello.txt"
    assert target.read_text(encoding="utf-8") == "第一行\n第二行\n"
    assert not list(target.parent.glob("*.part")), "原子写的临时文件必须已被 os.replace 吃掉"


def test_write_creates_missing_parent_directories(guard: Guard):
    """父目录不存在 = 自动建（不是报错）。这条行为被写进 docstring 与工具描述，这里是它的断言。"""
    payload, is_error = guard.call("fs_write", {"path": "deep/nested/dir/file.txt", "content": "x"})
    assert is_error is False, payload
    target = guard.root / "deep" / "nested" / "dir" / "file.txt"
    assert target.is_file() and target.read_text(encoding="utf-8") == "x"
    assert payload["created"] is True


def test_absolute_path_inside_root_is_accepted(guard: Guard):
    target = guard.root / "abs.txt"
    payload, is_error = guard.call("fs_write", {"path": str(target), "content": "ok"})
    assert is_error is False, payload
    assert target.read_text(encoding="utf-8") == "ok"


def test_overwrite_true_replaces_and_overwrite_false_refuses(guard: Guard):
    target = guard.root / "keep.txt"
    target.write_text("原内容", encoding="utf-8")
    refused, is_error = guard.call("fs_write", {"path": "keep.txt", "content": "新", "overwrite": False})
    assert _expect(refused, is_error, "fs_exists")["code"] == "fs_exists"
    assert target.read_text(encoding="utf-8") == "原内容", "被拒绝的写入不许动原文件"

    replaced, is_error = guard.call("fs_write", {"path": "keep.txt", "content": "新内容"})
    assert is_error is False, replaced
    assert replaced["created"] is False
    assert target.read_text(encoding="utf-8") == "新内容"


# -- 2. 越界：四条各一条，全部拒绝 --------------------------------------------

@pytest.mark.parametrize(
    "path",
    ["../outside/x.txt", "a/../../outside/x.txt", "notes/../../outside/x.txt", "../root/../outside/x.txt"],
)
def test_dotdot_escape_is_refused(guard: Guard, path: str):
    payload, is_error = guard.call("fs_write", {"path": path, "content": "nope"})
    assert _expect(payload, is_error, "fs_outside_root")
    assert not (guard.outside / "x.txt").exists(), "拒绝时一个字节都不许落盘"


def test_absolute_path_outside_root_is_refused(guard: Guard):
    escape = guard.outside / "abs.txt"
    payload, is_error = guard.call("fs_write", {"path": str(escape), "content": "nope"})
    assert _expect(payload, is_error, "fs_outside_root")
    assert not escape.exists()


def test_symlink_escape_is_refused(guard: Guard):
    """根内的软链指向根外：`resolve()` 之后它就不是根内的路径了。"""
    link = guard.root / "escape"
    if not _make_dir_link(link, guard.outside):
        pytest.skip("这个环境既不能建 symlink 也不能建 junction（scripts/verify_fs_guard.py 用相对穿越替代）")
    try:
        payload, is_error = guard.call("fs_write", {"path": "escape/via_link.txt", "content": "nope"})
        assert _expect(payload, is_error, "fs_outside_root")
        assert not (guard.outside / "via_link.txt").exists()
        # 直接写链接本身（不是链接里的路径）同样越界：它 resolve 之后就是根外那个目录。
        direct, is_error = guard.call("fs_write", {"path": "escape", "content": "nope"})
        assert _expect(direct, is_error, "fs_outside_root")
    finally:
        _remove_link(link)


def test_edit_outside_root_is_refused(guard: Guard):
    keep = guard.outside / "victim.txt"
    keep.write_text("别动我", encoding="utf-8")
    payload, is_error = guard.call(
        "fs_edit", {"path": "../outside/victim.txt", "edits": [{"oldText": "别动", "newText": "改"}]}
    )
    assert _expect(payload, is_error, "fs_outside_root")
    assert keep.read_text(encoding="utf-8") == "别动我"


# -- 3. 参数与状态：每一条都有自己的 code -------------------------------------

@pytest.mark.parametrize("path", ["", "   ", None, 42])
def test_empty_or_non_string_path_is_fs_invalid_path(guard: Guard, path: Any):
    payload, is_error = guard.call("fs_write", {"path": path, "content": "x"})
    assert _expect(payload, is_error, "fs_invalid_path")


def test_nul_byte_in_path_is_refused(guard: Guard):
    payload, is_error = guard.call("fs_write", {"path": "a\x00b.txt", "content": "x"})
    assert _expect(payload, is_error, "fs_invalid_path")


def test_directory_targets_are_fs_is_directory(guard: Guard):
    (guard.root / "sub").mkdir()
    for path in ("sub", ".", "sub/"):
        payload, is_error = guard.call("fs_write", {"path": path, "content": "x"})
        assert _expect(payload, is_error, "fs_is_directory"), path


def test_content_over_one_megabyte_is_refused_not_truncated(guard: Guard):
    payload, is_error = guard.call("fs_write", {"path": "big.txt", "content": "a" * (ONE_MB + 1)})
    error = _expect(payload, is_error, "fs_too_large")
    assert str(ONE_MB) in error["message"], "错误里要写明上限和实际大小"
    assert not (guard.root / "big.txt").exists(), "超限时连空文件都不许留"


def test_exactly_one_megabyte_is_allowed(guard: Guard):
    payload, is_error = guard.call("fs_write", {"path": "exact.txt", "content": "a" * ONE_MB})
    assert is_error is False, payload
    assert (guard.root / "exact.txt").stat().st_size == ONE_MB


def test_missing_content_and_bad_overwrite_are_fs_bad_args(guard: Guard):
    payload, is_error = guard.call("fs_write", {"path": "x.txt"})
    assert _expect(payload, is_error, "fs_bad_args")
    payload, is_error = guard.call("fs_write", {"path": "x.txt", "content": "c", "overwrite": "yes"})
    assert _expect(payload, is_error, "fs_bad_args")
    payload, is_error = guard.call("fs_write", "not-an-object")
    assert _expect(payload, is_error, "fs_bad_args")


# -- 4. fs_edit ---------------------------------------------------------------

def test_edit_applies_edits_in_order(guard: Guard):
    target = guard.root / "code.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    payload, is_error = guard.call(
        "fs_edit",
        {
            "path": "code.py",
            "edits": [
                {"oldText": "x = 1", "newText": "x = 10"},
                {"oldText": "y = 2", "newText": "y = 20"},
            ],
        },
    )
    assert is_error is False, payload
    assert target.read_text(encoding="utf-8") == "x = 10\ny = 20\n"
    assert [item["occurrences"] for item in payload["edits"]] == [1, 1]


def test_edit_can_insert_with_empty_new_text(guard: Guard):
    target = guard.root / "code.py"
    # 用字节写：Windows 的文本模式会把 "\n" 翻译成 "\r\n"，而 fs_edit 是一字不差的匹配。
    target.write_bytes(b"keep\nremove me\n")
    payload, is_error = guard.call(
        "fs_edit", {"path": "code.py", "edits": [{"oldText": "remove me\n", "newText": ""}]}
    )
    assert is_error is False, payload
    assert target.read_bytes() == b"keep\n"


def test_edit_with_unknown_old_text_is_fs_no_match_and_changes_nothing(guard: Guard):
    target = guard.root / "code.py"
    target.write_text("x = 1\n", encoding="utf-8")
    payload, is_error = guard.call(
        "fs_edit",
        {
            "path": "code.py",
            "edits": [
                {"oldText": "x = 1", "newText": "x = 2"},
                {"oldText": "并不存在的原文", "newText": "y"},
            ],
        },
    )
    error = _expect(payload, is_error, "fs_no_match")
    assert "edits[1]" in error["message"], "要指出是哪一条编辑没匹配上"
    assert target.read_text(encoding="utf-8") == "x = 1\n", "整次编辑失败 = 一个字节都不改"


def test_edit_of_a_missing_file_is_fs_not_found(guard: Guard):
    payload, is_error = guard.call(
        "fs_edit", {"path": "nope.txt", "edits": [{"oldText": "a", "newText": "b"}]}
    )
    assert _expect(payload, is_error, "fs_not_found")
    assert not (guard.root / "nope.txt").exists()


@pytest.mark.parametrize(
    "edits",
    [None, [], "nope", [{"oldText": "", "newText": "x"}], [{"newText": "x"}], [{"oldText": "a"}], ["x"]],
)
def test_malformed_edits_are_fs_bad_args(guard: Guard, edits: Any):
    (guard.root / "f.txt").write_text("a", encoding="utf-8")
    payload, is_error = guard.call("fs_edit", {"path": "f.txt", "edits": edits})
    assert _expect(payload, is_error, "fs_bad_args")


def test_edit_refuses_non_utf8_files(guard: Guard):
    target = guard.root / "bin.dat"
    target.write_bytes(b"\xff\xfe\x00binary")
    payload, is_error = guard.call(
        "fs_edit", {"path": "bin.dat", "edits": [{"oldText": "a", "newText": "b"}]}
    )
    assert _expect(payload, is_error, "fs_io_error")
    assert target.read_bytes() == b"\xff\xfe\x00binary"


# -- 4b. 换行符宽容：Windows 上模型写 `\n`、文件是 `\r\n` ------------------------

def test_edit_matches_lf_old_text_against_a_crlf_file_and_writes_back_crlf(guard: Guard):
    """CRLF 文件 + `\\n` 的 oldText → 成功，且写回**仍然是 CRLF**（不许悄悄改成 LF）。"""
    target = guard.root / "crlf.txt"
    target.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    payload, is_error = guard.call(
        "fs_edit",
        {"path": "crlf.txt", "edits": [{"oldText": "line1\nline2\n", "newText": "lineX\nlineY\n"}]},
    )
    assert is_error is False, payload
    assert target.read_bytes() == b"lineX\r\nlineY\r\nline3\r\n"


def test_edit_matches_crlf_old_text_against_an_lf_file_and_stays_lf(guard: Guard):
    """反方向同样要成立：LF 文件 + `\\r\\n` 的 oldText → 成功，写回仍是 LF。"""
    target = guard.root / "lf.txt"
    target.write_bytes(b"a\nb\nc\n")
    payload, is_error = guard.call(
        "fs_edit",
        {"path": "lf.txt", "edits": [{"oldText": "a\r\nb", "newText": "A\r\nB"}]},
    )
    assert is_error is False, payload
    assert target.read_bytes() == b"A\nB\nc\n"


def test_mixed_newlines_are_unified_to_the_dominant_style(guard: Guard):
    """混合换行文件（2 个 CRLF + 1 个裸 LF）→ 归一匹配，回写统一成主风格 CRLF。"""
    target = guard.root / "mixed.txt"
    target.write_bytes(b"a\r\nb\r\nc\n")
    payload, is_error = guard.call(
        "fs_edit", {"path": "mixed.txt", "edits": [{"oldText": "c\n", "newText": "C\n"}]}
    )
    assert is_error is False, payload
    assert target.read_bytes() == b"a\r\nb\r\nC\r\n", "未被编辑的行也统一成主风格（docstring 已写明）"


def test_edit_no_match_message_says_newlines_were_normalized(guard: Guard):
    target = guard.root / "crlf.txt"
    target.write_bytes(b"keep\r\n")
    payload, is_error = guard.call(
        "fs_edit", {"path": "crlf.txt", "edits": [{"oldText": "nope\r\n", "newText": "x"}]}
    )
    error = _expect(payload, is_error, "fs_no_match")
    assert "CRLF/LF" in error["message"], "要告诉模型换行已经归一过，别再猜是换行问题"
    assert target.read_bytes() == b"keep\r\n", "失败的文件一个字节都不改"


# -- 5. MCP 协议层：错误永远是结构化 JSON，不是一行字符串 ----------------------

def test_tools_list_exposes_both_tools_with_schemas():
    reply = fs_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in reply["result"]["tools"]}
    # FS_ALLOW_WRITE=1（autouse）→ 4 个只读 + 2 个写工具；只读那 4 个的形状在 test_fs_read.py 测。
    assert set(tools) == {"fs_read", "fs_ls", "fs_grep", "fs_find", "fs_write", "fs_edit"}
    assert tools["fs_write"]["inputSchema"]["required"] == ["path", "content"]
    assert tools["fs_edit"]["inputSchema"]["required"] == ["path", "edits"]
    for tool in tools.values():
        assert "仓库根" in tool["description"], "工具描述必须写明根内限制"


def test_unknown_tool_is_a_structured_error(guard: Guard):
    reply = fs_server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "write", "arguments": {"path": "x.txt", "content": "x"}},
        },
        guard.root,
    )
    assert reply["result"]["isError"] is True
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert payload["ok"] is False and payload["error"]["code"] == "fs_bad_args"


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "../x.txt", "content": "x"},
        {"path": "", "content": "x"},
        {"path": "d", "content": "x"},
        {"path": "big.txt", "content": "a" * (ONE_MB + 1)},
        {"path": "exists.txt", "content": "x", "overwrite": False},
        {"path": "missing.txt", "edits": [{"oldText": "a", "newText": "b"}]},
        {"path": "exists.txt", "edits": [{"oldText": "zzz", "newText": "b"}]},
    ],
)
def test_every_failure_is_machine_readable(guard: Guard, arguments: dict[str, Any]):
    """`isError:true` + JSON `{ok:false,error:{code,message}}`；不许是一行裸字符串。"""
    (guard.root / "exists.txt").write_text("a", encoding="utf-8")
    (guard.root / "d").mkdir(exist_ok=True)
    name = "fs_edit" if "edits" in arguments else "fs_write"
    result = fs_server.call_tool(name, arguments, guard.root)
    assert result["isError"] is True
    text = result["content"][0]["text"]
    payload = json.loads(text)  # 解析不了就说明是裸字符串，这条断言就是"口径"本身
    assert payload["ok"] is False
    assert payload["error"]["code"].startswith("fs_")
    assert payload["error"]["message"].endswith("。") or payload["error"]["message"].strip()


# -- 6. 根从哪儿来 ------------------------------------------------------------

def test_root_comes_from_the_env_and_defaults_to_the_repo_root(monkeypatch):
    monkeypatch.delenv("FS_WRITE_ROOT", raising=False)
    assert fs_server.write_root() == BACKEND_DIR.parent.resolve(), "缺省 = backend 的上一级 = 仓库根"
    monkeypatch.setenv("FS_WRITE_ROOT", str(BACKEND_DIR / ".." / "backend"))
    assert fs_server.write_root() == BACKEND_DIR.resolve(), "env 优先，且是 resolve() 之后的绝对路径"


# -- 7. 真 stdio 往返（子进程 + 真 MCP 帧）-----------------------------------

def test_stdio_roundtrip(guard: Guard):
    """真的起进程：初始化、列工具、根内写成功、越界被拒（并且拒绝是画在结果里的 JSON）。"""
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "fs_write", "arguments": {"path": "ok.txt", "content": "written"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "fs_write", "arguments": {"path": "../escaped.txt", "content": "no"}},
        },
        {"jsonrpc": "2.0", "id": 5, "method": "ping"},
    ]
    script = "".join(json.dumps(frame) + "\n" for frame in frames)
    done = subprocess.run(
        [sys.executable, str(SERVER_PATH)],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "FS_WRITE_ROOT": str(guard.root), "FS_ALLOW_WRITE": "1"},
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    replies = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    by_id = {reply["id"]: reply for reply in replies}
    assert by_id[1]["result"]["serverInfo"]["name"] == "fs"
    assert {tool["name"] for tool in by_id[2]["result"]["tools"]} == {
        "fs_read",
        "fs_ls",
        "fs_grep",
        "fs_find",
        "fs_write",
        "fs_edit",
    }

    ok = by_id[3]["result"]
    assert ok["isError"] is False
    assert json.loads(ok["content"][0]["text"])["ok"] is True
    assert (guard.root / "ok.txt").read_text(encoding="utf-8") == "written"

    denied = by_id[4]["result"]
    assert denied["isError"] is True
    assert json.loads(denied["content"][0]["text"])["error"]["code"] == "fs_outside_root"
    assert not (guard.base / "escaped.txt").exists(), "父进程的根之外什么都没写"
    assert by_id[5]["result"] == {}, "stdio 循环没死"
