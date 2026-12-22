"""`shell` 工具（契约 §3.9 第三档权限 full）：白名单、人工确认、cwd 边界、超时杀树、输出截断。

为什么这个文件要存在：`permission=full` 是唯一一个"模型能在这台机器上跑任意命令"的档位，
它的安全性全部落在 `shell_server.py` 的三条闸门里（白名单前缀 + 元字符一票否决 + 人工确认）。
每一条都必须是**能被测出来的**，否则"要弹确认"就只是一句注释。

三条不变量：

1. 自动放行需要**两条同时成立**：命中白名单前缀 **且** 命令里没有 shell 元字符
   （`; | & > < \\`` `$(` 换行）。`ls; rm -rf x` 必须以 `ls` 开头却仍然要确认。
2. **fail closed**：没有「允许一次」就没有进程。拒绝 / 超时 / 没有 `MCP_ASK_BACKEND_URL`
   三条路都收敛到 `shell_denied`，并且 runner 一次都没被调用（"没执行"是可验证的，不是声称的）。
3. 超时**杀进程树**且 `exit_code=null`：证明方式是耗时 —— 子进程还活着的话，握在它手里的
   管道会让 `communicate()` 一直等到它自己结束（20s），所以"1~3 秒就返回"本身就是它死了。

跑真进程的只有两条（`echo` 与超时）：其余用假 runner，快且跨平台。
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SERVER_PATH = BACKEND_DIR / "mcp" / "shell_server.py"
TEST_ROOT = BACKEND_DIR / ".test-shell"
SLEEP_SECONDS = 20


def _load_server():
    """`backend/mcp` 不是包（MCP 服务器都是脚本），按路径加载，测的就是真文件。"""
    spec = importlib.util.spec_from_file_location("shell_server_under_test", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shell_server = _load_server()


class FakeRunner:
    """替身 `run_command`：记下 argv/cwd/timeout，回一份写好的结果（不真起进程）。"""

    def __init__(self, exit_code: int | None = 0, timed_out: bool = False,
                 out: bytes = b"", err: bytes = b"") -> None:
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.out = out
        self.err = err
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], cwd: Path, timeout_s: float):
        self.calls.append({"argv": list(argv), "cwd": Path(cwd), "timeout_s": timeout_s})
        return self.exit_code, self.timed_out, self.out, self.err


class Guard:
    """一个仓库根 + 根外的兄弟目录（越界的合法目标）。"""

    def __init__(self, root: Path, outside: Path) -> None:
        self.root = root
        self.outside = outside

    def call(self, arguments: Any, name: str = shell_server.SHELL_RUN) -> tuple[dict[str, Any], bool]:
        result = shell_server.call_tool(name, arguments, self.root)
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result["isError"])


@pytest.fixture()
def guard(monkeypatch: pytest.MonkeyPatch) -> Guard:
    base = TEST_ROOT / ("g-" + uuid.uuid4().hex[:8])
    root = base / "root"
    outside = base / "outside"
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    # 白名单与确认通道都由环境变量决定：先把环境清干净，每条测试自己决定。
    monkeypatch.delenv(shell_server.ALLOW_PREFIXES_ENV, raising=False)
    monkeypatch.delenv(shell_server.SHELL_BIN_ENV, raising=False)
    monkeypatch.delenv(shell_server.ASK_BACKEND_ENV, raising=False)
    subject = Guard(root, outside)
    try:
        yield subject
    finally:
        shutil.rmtree(base, ignore_errors=True)


def _no_confirmation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """把确认通道换成"被调用就记下来"，并回 False（拒绝）。"""
    seen: list[str] = []

    def deny(command: str) -> bool:
        seen.append(command)
        return False

    monkeypatch.setattr(shell_server, "request_confirmation", deny)
    return seen


def _allow_confirmation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def allow(command: str) -> bool:
        seen.append(command)
        return True

    monkeypatch.setattr(shell_server, "request_confirmation", allow)
    return seen


# -- 1. 白名单 + 元字符 -------------------------------------------------------

def test_whitelisted_command_runs_without_any_confirmation(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    """命中前缀且没有元字符：不弹确认，直接跑。"""
    runner = FakeRunner(out=b"hello\n")
    monkeypatch.setattr(shell_server, "run_command", runner)
    asked = _allow_confirmation(monkeypatch)

    payload, is_error = guard.call({"command": "echo hello"})

    assert is_error is False
    assert payload["ok"] is True and payload["exit_code"] == 0 and payload["timed_out"] is False
    assert payload["auto_approved"] is True, "白名单命中必须是自动放行"
    assert payload["stdout"] == "hello\n"
    assert asked == [], "白名单内的命令不该弹确认"
    assert len(runner.calls) == 1
    argv = runner.calls[0]["argv"]
    assert argv[-1] == "echo hello", "命令原样交给 shell"
    assert argv[0] in ("powershell", "/bin/bash") or os.getenv(shell_server.SHELL_BIN_ENV) == argv[0]


@pytest.mark.parametrize(
    "command",
    [
        "ls; python -c print(1)",
        "cat README.md | head -5",
        "echo ok && del x",
        "echo x > out.txt",
        "cat < in.txt",
        "echo `whoami`",
        "echo $(whoami)",
        "ls\nrm -rf backend",
        "git status; git branch -D main",
    ],
)
def test_meta_characters_force_confirmation_even_behind_a_whitelisted_prefix(
    guard: Guard, monkeypatch: pytest.MonkeyPatch, command: str
):
    """前缀在白名单里也没用：含元字符就必须走确认（这是防注入的那一条）。"""
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    asked = _no_confirmation(monkeypatch)

    assert shell_server.is_whitelisted(command) is False, f"{command!r} 不许自动放行"
    payload, is_error = guard.call({"command": command})

    assert asked == [command], "必须把原命令交给用户确认"
    assert is_error is True
    assert payload["error"]["code"] == "shell_denied"
    assert runner.calls == [], "被拒的命令一个进程都不许起"


def test_prefix_must_land_on_a_word_boundary():
    """`ls` 不该顺手放行 `lsof` 这类"只是长得像"的命令。"""
    assert shell_server.is_whitelisted("ls -la") is True
    assert shell_server.is_whitelisted("ls") is True
    assert shell_server.is_whitelisted("lsof -i") is False
    assert shell_server.is_whitelisted("pytest -x") is True
    assert shell_server.is_whitelisted("pytestfoo") is False


def test_python_c_is_never_whitelisted_by_default():
    """`python -c` 后面接任意字符串就是任意代码执行，且不含元字符 —— 必须人工确认。"""
    assert shell_server.is_whitelisted('python -c "print(1)"') is False
    assert shell_server.is_whitelisted("python --version") is True
    assert shell_server.is_whitelisted("python -m pytest -q") is True
    assert shell_server.is_whitelisted("python scripts/hello_shell.py") is False


def test_allow_prefixes_env_overrides_and_empty_means_deny_everything(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(shell_server.ALLOW_PREFIXES_ENV, "echo, ls")
    assert shell_server.is_whitelisted("echo hi") is True
    assert shell_server.is_whitelisted("cat README.md") is False, "被覆盖掉的前缀不再放行"
    # 显式留空 = 一个前缀都不放行（更严的方向）。
    monkeypatch.setenv(shell_server.ALLOW_PREFIXES_ENV, "")
    assert shell_server.is_whitelisted("echo hi") is False


# -- 2. 人工确认（HITL） ------------------------------------------------------

def test_confirmation_allow_once_executes(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    runner = FakeRunner(out=b"ok\n")
    monkeypatch.setattr(shell_server, "run_command", runner)
    asked = _allow_confirmation(monkeypatch)

    payload, is_error = guard.call({"command": "python scripts/hello_shell.py"})

    assert asked == ["python scripts/hello_shell.py"]
    assert is_error is False and payload["ok"] is True
    assert payload["auto_approved"] is False, "这条是确认来的，不能标成自动放行"
    assert payload["stdout"] == "ok\n"
    assert runner.calls[0]["argv"][-1] == "python scripts/hello_shell.py"


def test_confirmation_refusal_denies_and_never_spawns(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    asked = _no_confirmation(monkeypatch)

    payload, is_error = guard.call({"command": "echo x > out.txt"})

    assert asked == ["echo x > out.txt"]
    assert is_error is True
    assert payload["ok"] is False
    assert payload["error"]["code"] == "shell_denied"
    assert runner.calls == [], "拒绝之后不许起进程（副作用等于没发生）"
    assert not (guard.root / "out.txt").exists()


def test_missing_backend_url_denies_without_asking(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    """`MCP_ASK_BACKEND_URL` 没配 = 没有确认通道 = fail closed（不是"那就跑吧"）。"""
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    monkeypatch.delenv(shell_server.ASK_BACKEND_ENV, raising=False)

    payload, is_error = guard.call({"command": "python scripts/hello_shell.py"})

    assert is_error is True
    assert payload["error"]["code"] == "shell_denied"
    assert runner.calls == [], "没有确认通道就不执行"


def test_request_confirmation_posts_the_contract_body_and_reads_the_answer(
    monkeypatch: pytest.MonkeyPatch,
):
    """确认请求的 body 形状 + "只有「允许一次」才算允许"的判定。"""
    captured: list[dict[str, Any]] = []

    class FakeResponse:
        status = 200

        def __init__(self, body: dict[str, Any]) -> None:
            self._body = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    def fake_urlopen(request, timeout=None):
        captured.append(
            {
                "url": request.full_url,
                "body": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        return FakeResponse(canned)

    monkeypatch.setenv(shell_server.ASK_BACKEND_ENV, "http://127.0.0.1:8000/")
    monkeypatch.setattr(shell_server.urllib.request, "urlopen", fake_urlopen)

    canned: dict[str, Any] = {"status": "answered", "answer": {"labels": ["允许一次"], "custom": ""}}
    assert shell_server.request_confirmation("python x.py") is True
    body = captured[-1]["body"]
    assert captured[-1]["url"] == "http://127.0.0.1:8000/internal/questions"
    assert body["header"] == "执行命令？"
    assert body["question"] == "python x.py"
    assert [option["label"] for option in body["options"]] == ["允许一次", "拒绝"]
    assert body["allow_custom"] is False

    # 长命令被截到 300 字（问题卡片不该塞一整段脚本）。
    shell_server.request_confirmation("x" * 500)
    assert len(captured[-1]["body"]["question"]) == 300

    # 其余答案一律不算允许。
    for answer in (
        {"status": "answered", "answer": {"labels": ["拒绝"], "custom": ""}},
        {"status": "answered", "answer": {"labels": [], "custom": "允许一次"}},
        {"status": "timeout", "answer": None},
        {"status": "rejected", "answer": None},
        {"status": "answered", "answer": None},
    ):
        canned = answer
        assert shell_server.request_confirmation("python x.py") is False, f"{answer!r} 不是允许"


def test_confirmation_transport_failure_is_a_refusal(monkeypatch: pytest.MonkeyPatch):
    """确认通道连不上（后端没起/端口错）：不发命令，不抛异常。"""
    monkeypatch.setenv(shell_server.ASK_BACKEND_ENV, "http://127.0.0.1:1")

    def boom(request, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(shell_server.urllib.request, "urlopen", boom)
    assert shell_server.request_confirmation("python x.py") is False


# -- 3. cwd 边界 / 参数校验 ---------------------------------------------------

def test_cwd_outside_the_repository_root_is_refused(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)

    for raw in (str(guard.outside), "../outside", str(guard.outside / "sub")):
        payload, is_error = guard.call({"command": "echo hi", "cwd": raw})
        assert is_error is True, raw
        assert payload["error"]["code"] == "shell_cwd_outside", raw
    assert runner.calls == [], "cwd 越界时命令根本没跑"


def test_cwd_inside_the_root_is_honoured_and_defaults_to_the_root(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)

    sub = guard.root / "scripts"
    sub.mkdir(exist_ok=True)
    guard.call({"command": "echo hi", "cwd": "scripts"})
    assert runner.calls[-1]["cwd"] == sub.resolve()

    guard.call({"command": "echo hi"})
    assert runner.calls[-1]["cwd"] == guard.root.resolve(), "默认 cwd 就是仓库根"


def test_cwd_that_does_not_exist_is_a_bad_argument(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)

    payload, is_error = guard.call({"command": "echo hi", "cwd": "nope/missing"})
    assert is_error is True and payload["error"]["code"] == "shell_bad_args"
    assert runner.calls == []


# -- 3b. cwd 越出工作目录 -> 申请权限（docs/plan-ui.md §7.5.3）-------------------


class FakeGrantChannel:
    """假后端：`GET /internal/grants` 给授权表，`POST /internal/questions` 按脚本作答。"""

    def __init__(self, *, grants: list[str] | None = None, allow: bool = True) -> None:
        self.grants = list(grants or [])
        self.allow = allow
        self.questions: list[dict[str, Any]] = []
        self.lookups = 0

    def urlopen(self, request: Any, timeout: float | None = None) -> Any:
        url = request.full_url
        if url.endswith("/internal/grants"):
            self.lookups += 1
            return _FakeResponse({"grants": self.grants, "session_id": "s-shell"})
        if url.endswith("/internal/questions"):
            self.questions.append(json.loads(request.data.decode("utf-8")))
            label = shell_server.GRANT_ALLOW_LABEL if self.allow else shell_server.GRANT_DENY_LABEL
            return _FakeResponse(
                {"question_id": "q-shell", "status": "answered", "answer": {"labels": [label]}}
            )
        raise AssertionError(f"unexpected url {url}")


class _FakeResponse:
    status = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _install_grant_channel(monkeypatch: pytest.MonkeyPatch, channel: FakeGrantChannel) -> None:
    import urllib.request

    monkeypatch.setenv(shell_server.ASK_BACKEND_ENV, "http://127.0.0.1:9")
    monkeypatch.setattr(urllib.request, "urlopen", channel.urlopen)


def test_cwd_outside_is_allowed_when_the_session_holds_the_grant(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)
    channel = FakeGrantChannel(grants=[str(guard.outside.resolve())])
    _install_grant_channel(monkeypatch, channel)

    payload, is_error = guard.call({"command": "echo hi", "cwd": str(guard.outside)})
    assert is_error is False, payload
    assert runner.calls[-1]["cwd"] == guard.outside.resolve(), "已批准的根外 cwd 真的用上了"
    assert channel.lookups == 1 and channel.questions == [], "查过授权就不再弹问题"


def test_cwd_outside_asks_the_user_and_runs_when_allowed(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)
    channel = FakeGrantChannel(allow=True)
    _install_grant_channel(monkeypatch, channel)

    payload, is_error = guard.call({"command": "echo hi", "cwd": str(guard.outside)})
    assert is_error is False, payload
    assert runner.calls[-1]["cwd"] == guard.outside.resolve()
    asked = channel.questions[0]
    assert asked["header"] == "访问工作目录外的路径？"
    assert [option["label"] for option in asked["options"]] == [
        shell_server.GRANT_ALLOW_LABEL,
        shell_server.GRANT_DENY_LABEL,
    ]
    assert asked["allow_custom"] is False
    assert asked["grant"] == {"kind": "outside_path", "path": str(guard.outside.resolve())}
    assert str(guard.outside.resolve()) in asked["question"], "问题里要写明目标目录"


def test_cwd_outside_denied_stays_shell_cwd_outside_and_never_spawns(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)
    channel = FakeGrantChannel(allow=False)
    _install_grant_channel(monkeypatch, channel)

    payload, is_error = guard.call({"command": "echo hi", "cwd": str(guard.outside)})
    assert is_error is True
    assert payload["error"]["code"] == "shell_cwd_outside", "错误码不变，语义补上『未获授权』"
    assert "未获授权" in payload["error"]["message"]
    assert runner.calls == [], "被拒时命令根本没跑"
    assert len(channel.questions) == 1


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"command": ""},
        {"command": "   "},
        {"command": 7},
        {"command": "echo hi", "timeout_ms": "soon"},
        {"command": "echo hi", "timeout_ms": 0},
        {"command": "echo hi", "timeout_ms": True},
        {"command": "echo hi", "cwd": 3},
    ],
)
def test_bad_arguments_are_structured_errors(guard: Guard, arguments: Any):
    payload, is_error = guard.call(arguments)
    assert is_error is True
    assert payload["ok"] is False
    assert payload["error"]["code"] == "shell_bad_args"


def test_timeout_ms_is_clamped_to_the_ceiling(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    runner = FakeRunner()
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)

    guard.call({"command": "echo hi", "timeout_ms": 999_999})
    assert runner.calls[-1]["timeout_s"] == shell_server.MAX_TIMEOUT_MS / 1000.0
    guard.call({"command": "echo hi"})
    assert runner.calls[-1]["timeout_s"] == shell_server.DEFAULT_TIMEOUT_MS / 1000.0


def test_unknown_tool_name_is_refused(guard: Guard):
    payload, is_error = guard.call({"command": "echo hi"}, name="shell_anything")
    assert is_error is True and payload["error"]["code"] == "shell_bad_args"


def test_shell_bin_env_overrides_the_executable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(shell_server.SHELL_BIN_ENV, "/custom/shell")
    argv = shell_server.argv_for("echo hi")
    assert argv[0] == "/custom/shell"
    assert argv[-1] == "echo hi"
    expected_flags = ["-NoProfile", "-NonInteractive", "-Command"] if os.name == "nt" else ["-lc"]
    assert argv[1:-1] == expected_flags


# -- 4. 输出截断 --------------------------------------------------------------

def test_stdout_and_stderr_are_clipped_to_32kb_with_an_explicit_marker(
    guard: Guard, monkeypatch: pytest.MonkeyPatch
):
    runner = FakeRunner(out=b"x" * 100_000, err=b"e" * 40_000)
    monkeypatch.setattr(shell_server, "run_command", runner)
    _allow_confirmation(monkeypatch)

    payload, is_error = guard.call({"command": "python -c \"print('x'*100000)\""})

    assert is_error is False
    assert payload["stdout"].count("x") == shell_server.MAX_OUTPUT_BYTES
    assert "…[truncated 67232 bytes]" in payload["stdout"], "被砍掉多少字节必须写清"
    head, _, marker = payload["stderr"].partition("\n…[")
    assert len(head) == shell_server.MAX_OUTPUT_BYTES and set(head) == {"e"}
    assert marker == "truncated 7232 bytes]", "stderr 同样截断，且各自算各自的额度"
    assert len(payload["stdout"]) < 100_000


def test_short_output_is_returned_untouched():
    assert shell_server.clip(b"") == ""
    assert shell_server.clip(b"hello\n") == "hello\n"
    exact = b"y" * shell_server.MAX_OUTPUT_BYTES
    assert "truncated" not in shell_server.clip(exact), "正好等于上限不算截断"


# -- 5. 真进程：能起、能超时、超时后进程真的死了 ------------------------------

def test_real_shell_runs_a_whitelisted_command(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    """真跑一次 `echo hello`：证明后端进程里 PowerShell/bash 起得来且输出回来了。

    这条不打桩——平台壳起不来的话，这个档位就没有意义，必须在这里红。
    """
    asked = _no_confirmation(monkeypatch)  # echo 在白名单里，本来也不该问
    payload, is_error = guard.call({"command": "echo hello", "timeout_ms": 30_000})

    assert asked == []
    assert is_error is False, payload
    assert payload["exit_code"] == 0, payload
    assert payload["timed_out"] is False
    assert "hello" in payload["stdout"].lower(), payload


def test_real_timeout_kills_the_process_tree(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    """超时：`timed_out=true` + `exit_code=null`，并且**进程真的死了**。

    证据是耗时：`Start-Sleep 20` 的睡眠进程还活着的话，它握着的管道会让 `communicate()`
    一直等到它自己结束（20 秒）。这条测试在 3 秒内返回 = 整棵进程树已经被收掉。
    """
    monkeypatch.setattr(shell_server, "run_command", shell_server.run_command)  # 显式：走真进程
    _allow_confirmation(monkeypatch)
    command = f"Start-Sleep {SLEEP_SECONDS}" if os.name == "nt" else f"sleep {SLEEP_SECONDS}"

    payload, is_error = guard.call({"command": command, "timeout_ms": 1500})

    assert is_error is True, payload
    assert payload["timed_out"] is True
    assert payload["exit_code"] is None, "我们自己杀的进程，返回码没有意义"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "shell_timeout"
    assert payload["duration_ms"] < 8_000, (
        f"耗时 {payload['duration_ms']}ms 说明管道被子进程继续握着：进程树没被清理"
    )


# -- 6. stdio 信封（与其他 MCP server 同款） ----------------------------------

def test_stdio_round_trip_and_notifications(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    import_tools = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        {"jsonrpc": "2.0", "id": 4, "method": "nope/nope"},
    ]
    stdin = io.StringIO("\n".join(json.dumps(item) for item in import_tools) + "\nnot json\n")
    stdout = io.StringIO()

    assert shell_server.serve(stdin=stdin, stdout=stdout, root=guard.root) == 0
    replies = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4], "通知不回包，坏行被跳过"

    init, listing, pong, unknown = replies
    assert init["result"]["serverInfo"]["name"] == "shell"
    assert [tool["name"] for tool in listing["result"]["tools"]] == ["shell_run"]
    schema = listing["result"]["tools"][0]["inputSchema"]
    assert schema["required"] == ["command"]
    assert set(schema["properties"]) == {"command", "timeout_ms", "cwd"}
    assert pong["result"] == {}
    assert unknown["error"]["code"] == -32601


def test_stdio_never_dies_on_a_tool_error(guard: Guard, monkeypatch: pytest.MonkeyPatch):
    """一次调用炸了，会话照样活着（下一条 JSON-RPC 还能回）。"""
    monkeypatch.setattr(shell_server, "request_confirmation", lambda command: False)
    calls = [
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "shell_run", "arguments": {"command": "python x.py"}},
        },
        {"jsonrpc": "2.0", "id": 11, "method": "ping"},
    ]
    stdin = io.StringIO("\n".join(json.dumps(item) for item in calls) + "\n")
    stdout = io.StringIO()
    assert shell_server.serve(stdin=stdin, stdout=stdout, root=guard.root) == 0
    replies = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert [reply["id"] for reply in replies] == [10, 11]
    assert replies[0]["result"]["isError"] is True
    assert replies[1]["result"] == {}
