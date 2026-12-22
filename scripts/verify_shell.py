#!/usr/bin/env python3
"""真机验收 `backend/mcp/shell_server.py`：白名单 / 人工确认 / 拒绝无副作用 / 超时杀树 / 输出截断。

和 pytest 的区别：这里**不打桩**——起一个真后端（`http.server` 线程，`/internal/questions`
按脚本给定的答案回「允许一次」或「拒绝」），再用真子进程 + stdio JSON-RPC 驱动真
`shell_server.py`，跑的都是真 PowerShell/真 bash。pytest 里跑的是闸门逻辑，这里跑的是
"这台机器上到底行不行"。

用法：`python scripts/verify_shell.py`（全过 exit 0，任何一条 FAIL exit 1）。

五条：
  1. `echo hello` → 白名单自动放行**且没有弹确认**，输出含 hello；
  2. 非白名单命令 → 弹确认（假后端记下请求体）→ 答「允许一次」→ 真的执行出输出；
  3. 同一条命令改答「拒绝」→ `shell_denied` 且**无副作用**（`echo x > out.txt` 不该生成文件）；
  4. `Start-Sleep 5` + `timeout_ms=500` → `timed_out=true`、耗时 < 3s、进程真的死了
     （兜底证据：睡眠之后那条写文件的命令在 6s 后仍然没有发生）；
  5. 输出 100KB → stdout 被截到 32KB 档并带 `…[truncated N bytes]` 标记。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER = REPO_ROOT / "backend" / "mcp" / "shell_server.py"
SCRATCH_ROOT = REPO_ROOT / "backend" / ".verify-shell"
ALLOW_LABEL = "允许一次"
DENY_LABEL = "拒绝"
CALL_TIMEOUT = 120.0
MAX_OUTPUT_BYTES = 32 * 1024

# 平台外壳：Windows 只有 PowerShell 能用（Git bash 在本机起不来），POSIX 用 bash。
IS_WINDOWS = os.name == "nt"


def sleep_command(seconds: int) -> str:
    return f"Start-Sleep {seconds}" if IS_WINDOWS else f"sleep {seconds}"


def write_after_sleep(seconds: int, name: str) -> str:
    """睡完之后才写文件：进程没被真杀掉的话，这个文件迟早会出现。"""
    if IS_WINDOWS:
        return f"Start-Sleep {seconds}; Write-Output done > {name}"
    return f"sleep {seconds}; echo done > {name}"


def python_print_command(count: int) -> str:
    """用当前解释器（绝对路径）打印 count 个 x，走外壳一次输出 100KB。"""
    quoted = f'"{sys.executable}"'
    prefix = f"& {quoted}" if IS_WINDOWS else quoted
    return f'{prefix} -c "print(\'x\' * {count})"'


class FakeBackend:
    """假后端：只实现 `POST /internal/questions`，答案由 `self.answer` 决定。"""

    def __init__(self) -> None:
        self.answer = ALLOW_LABEL
        self.requests: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host, port = self._httpd.server_address[:2] if self._httpd else ("127.0.0.1", 0)
        return f"http://{host}:{port}"

    def start(self) -> str:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            server_version = "FakeBackend/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:  # 静音
                return

            def do_POST(self) -> None:  # noqa: N802 - http.server 的命名约定
                if not self.path.rstrip("/").endswith("/internal/questions"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("content-length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self.send_error(400)
                    return
                backend.requests.append(payload)
                body = json.dumps(
                    {
                        "question_id": "q-" + uuid.uuid4().hex[:8],
                        "status": "answered",
                        "answer": {"labels": [backend.answer], "custom": ""},
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="fake-backend", daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


class ShellClient:
    """真 `shell_server.py` 的 stdio JSON-RPC 客户端（后台线程读 stdout/stderr，避免管道写满）。"""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._replies: "queue.Queue[str]" = queue.Queue()
        self.stderr_lines: list[str] = []
        self._next_id = 0
        threading.Thread(target=self._pump_stdout, name="stdout", daemon=True).start()
        threading.Thread(target=self._pump_stderr, name="stderr", daemon=True).start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._replies.put(line)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip("\n"))

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            message["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        try:
            line = self._replies.get(timeout=CALL_TIMEOUT)
        except queue.Empty:
            raise AssertionError(f"{method} 在 {CALL_TIMEOUT}s 内没有回包；stderr={self.stderr_lines[-5:]}")
        reply = json.loads(line)
        assert reply.get("id") == self._next_id, f"回包 id 对不上：{reply}"
        return reply

    def call(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        result = reply["result"]
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result.get("isError"))

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


class Report:
    def __init__(self) -> None:
        self.failures = 0

    def check(self, name: str, ok: bool, detail: str) -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
        print(f"        {detail}")
        if not ok:
            self.failures += 1


def main() -> int:
    if not SERVER.is_file():
        print(f"shell server not found: {SERVER}")
        return 1
    scratch = SCRATCH_ROOT / ("v-" + uuid.uuid4().hex[:8])
    scratch.mkdir(parents=True, exist_ok=True)
    backend = FakeBackend()
    backend_url = backend.start()
    env = dict(os.environ)
    env.update(
        {
            "SHELL_ROOT": str(REPO_ROOT),
            "MCP_ASK_BACKEND_URL": backend_url,
            "PYTHONIOENCODING": "utf-8",
        }
    )
    env.pop("SHELL_ALLOW_PREFIXES", None)  # 用默认白名单
    env.pop("SHELL_BIN", None)
    client = ShellClient(env)
    report = Report()
    print(f"repo      = {REPO_ROOT}")
    print(f"shell     = {SERVER}")
    print(f"fake api  = {backend_url}")
    print(f"scratch   = {scratch}")
    print(f"platform  = {sys.platform} (os.name={os.name})")
    print()
    try:
        init = client.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        print("serverInfo:", json.dumps(init["result"]["serverInfo"], ensure_ascii=False))
        tools = client.request("tools/list")["result"]["tools"]
        print("tools     :", [tool["name"] for tool in tools])
        print()

        # -- 1. 白名单自动放行（不该弹确认）------------------------------------
        backend.requests.clear()
        payload, is_error = client.call("shell_run", {"command": "echo hello"})
        ok = (
            not is_error
            and payload.get("exit_code") == 0
            and payload.get("auto_approved") is True
            and "hello" in (payload.get("stdout") or "").lower()
            and not backend.requests
        )
        report.check(
            "1. 白名单 `echo hello` 自动放行（无确认）",
            ok,
            f"rc={payload.get('exit_code')} auto_approved={payload.get('auto_approved')} "
            f"stdout={payload.get('stdout')!r} 确认请求数={len(backend.requests)} "
            f"duration_ms={payload.get('duration_ms')}",
        )

        # -- 2. 非白名单 → 弹确认 → 允许一次 → 真的跑 ---------------------------
        backend.requests.clear()
        backend.answer = ALLOW_LABEL
        command = (
            'powershell -NoProfile -Command "Write-Output ok"'
            if IS_WINDOWS
            else "bash -lc 'echo ok'"
        )
        payload, is_error = client.call("shell_run", {"command": command})
        asked = backend.requests[-1] if backend.requests else {}
        options = [option.get("label") for option in asked.get("options") or []]
        ok = (
            not is_error
            and payload.get("auto_approved") is False
            and "ok" in (payload.get("stdout") or "").lower()
            and asked.get("header") == "执行命令？"
            and asked.get("question") == command
            and options == [ALLOW_LABEL, DENY_LABEL]
            and asked.get("allow_custom") is False
        )
        report.check(
            "2. 非白名单命令 → 确认 → 允许一次 → 执行",
            ok,
            f"rc={payload.get('exit_code')} stdout={payload.get('stdout')!r} "
            f"header={asked.get('header')!r} options={options} allow_custom={asked.get('allow_custom')} "
            f"question={asked.get('question')!r} duration_ms={payload.get('duration_ms')}",
        )

        # -- 3. 同一条 → 答「拒绝」→ shell_denied 且无副作用 ---------------------
        backend.requests.clear()
        backend.answer = DENY_LABEL
        target = scratch / "out.txt"
        command = (
            f'powershell -NoProfile -Command "Set-Content -Path {target.name} -Value x"'
            if IS_WINDOWS
            else f"sh -c 'echo x > {target.name}'"
        )
        payload, is_error = client.call("shell_run", {"command": command, "cwd": str(scratch)})
        time.sleep(0.5)
        ok = (
            is_error
            and payload.get("ok") is False
            and (payload.get("error") or {}).get("code") == "shell_denied"
            and not target.exists()
            and len(backend.requests) == 1
        )
        report.check(
            "3. 答「拒绝」→ shell_denied 且没有副作用",
            ok,
            f"isError={is_error} code={(payload.get('error') or {}).get('code')} "
            f"{target.name}_exists={target.exists()} 确认请求数={len(backend.requests)}",
        )
        backend.answer = ALLOW_LABEL

        # -- 4. 超时 → 杀进程树 ------------------------------------------------
        marker = scratch / "after_sleep.txt"
        command = write_after_sleep(5, marker.name)
        started = time.monotonic()
        payload, is_error = client.call(
            "shell_run", {"command": command, "timeout_ms": 500, "cwd": str(scratch)}
        )
        elapsed = time.monotonic() - started
        # 给了 5s 的睡眠：进程树真被杀了，这个标记文件就永远不会出现（等 6s 再判）。
        time.sleep(6.0)
        ok = (
            is_error
            and payload.get("timed_out") is True
            and payload.get("exit_code") is None
            and (payload.get("error") or {}).get("code") == "shell_timeout"
            and elapsed < 3.0
            and not marker.exists()
        )
        report.check(
            "4. `Start-Sleep 5` + timeout_ms=500 → 超时、<3s 返回、进程树已清理",
            ok,
            f"isError={is_error} timed_out={payload.get('timed_out')} "
            f"exit_code={payload.get('exit_code')} code={(payload.get('error') or {}).get('code')} "
            f"耗时={elapsed:.2f}s 6s后标记文件存在={marker.exists()}",
        )

        # -- 5. 100KB 输出被截到 32KB -----------------------------------------
        payload, is_error = client.call("shell_run", {"command": python_print_command(100_000)})
        stdout = payload.get("stdout") or ""
        head, _, marker_text = stdout.partition("\n…[")
        ok = (
            not is_error
            and payload.get("exit_code") == 0
            and len(head.encode("utf-8")) == MAX_OUTPUT_BYTES
            and marker_text.startswith("truncated ")
            and "bytes]" in marker_text
        )
        report.check(
            "5. 100KB 输出 → stdout 截到 32KB 档并带 truncated 标记",
            ok,
            f"rc={payload.get('exit_code')} stdout_bytes={len(stdout.encode('utf-8'))} "
            f"head_bytes={len(head.encode('utf-8'))} 标记={('…[' + marker_text) if marker_text else '(缺失)'}",
        )

        # -- 附：stdio 会话里的 shell 日志（stderr 有 trace）---------------------
        print()
        run_lines = [line for line in client.stderr_lines if '"event": "run"' in line]
        print(f"stderr trace 行数 = {len(client.stderr_lines)}（其中 run={len(run_lines)}）")
        for line in run_lines[:2]:
            print("  " + line[:200])
    finally:
        client.close()
        backend.stop()
        shutil.rmtree(scratch, ignore_errors=True)

    print()
    if report.failures:
        print(f"FAILED: {report.failures} 条没过")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
