#!/usr/bin/env python3
"""真机验收 会话级工作目录（workspace）+ 目录外访问申请权限（docs/plan-ui.md §7.5.2 / §7.5.3）。

和 pytest 的区别：这里**不打桩**——起一个真后端（`AGENT_MODE=fake`，独立的 `SESSION_DIR` /
`MCP_CONFIG_PATH`，跑在随机端口），再用**真的** `.mcp.json` 里的 `FS_WRITE_ROOT` 起一个真
`fs_server.py` 子进程（stdio JSON-RPC），越界申请发给一个假 `/internal/questions` 后端。

五条：
  1. 建 `workspace=<临时目录 A>` 的会话 → `/state.workspace` == A、`/sessions` 该行 == A；
  2. 同一会话换 workspace（B）→ 409；
  3. 该会话的 `.mcp.json` 里 `FS_WRITE_ROOT` == A（读文件断言）；
  4. `fs_write` 写 A 内 → 成功且不弹问题；写 A 外（B）→ 弹问题（带 grant）：
     答「允许」→ 真的写进去；答「拒绝」→ `fs_outside_root` 且一个字节都没落盘；
     批准后第二次写同一目标 → 直接放行（"本会话记住"）；
  5. `GET /fs/browse?path=<A>` → 列出 A 的子目录，文件不出现。

用法：`python scripts/verify_workspace.py`（全过 exit 0，任何一条 FAIL exit 1）。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SCRATCH_ROOT = BACKEND / ".verify-workspace"
FS_SERVER = BACKEND / "mcp" / "fs_server.py"
ALLOW_LABEL = "允许"
DENY_LABEL = "拒绝"
CALL_TIMEOUT = 120.0


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str, detail: str = "") -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if detail:
            print("         " + detail)
        if not ok:
            self.failures.append(message)
        return ok


class FakeGrantBackend:
    """假后端：`/internal/grants` + `/internal/questions`（答案由 `self.answer` 决定）。"""

    def __init__(self) -> None:
        self.answer = ALLOW_LABEL
        self.grants: list[str] = []
        self.questions: list[dict[str, Any]] = []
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
            server_version = "FakeGrantBackend/1.0"

            def log_message(self, fmt: str, *args: Any) -> None:  # 静音
                return

            def _send(self, payload: Any, status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - http.server 的命名约定
                if not self.path.rstrip("/").endswith("/internal/grants"):
                    self.send_error(404)
                    return
                self._send({"grants": list(backend.grants), "session_id": "verify-workspace"})

            def do_POST(self) -> None:  # noqa: N802
                if not self.path.rstrip("/").endswith("/internal/questions"):
                    self.send_error(404)
                    return
                length = int(self.headers.get("content-length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except json.JSONDecodeError:
                    self.send_error(400)
                    return
                backend.questions.append(payload)
                grant = payload.get("grant") or {}
                if backend.answer == ALLOW_LABEL and grant.get("path"):
                    # 真后端会把它记进本会话；这里照做，好让"批准后第二次访问直接放行"能被验到。
                    if grant["path"] not in backend.grants:
                        backend.grants.append(str(grant["path"]))
                self._send(
                    {
                        "question_id": "q-" + uuid.uuid4().hex[:8],
                        "status": "answered",
                        "answer": {"labels": [backend.answer], "custom": None},
                    }
                )

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self._thread = threading.Thread(target=httpd.serve_forever, name="fake-grants", daemon=True)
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


class FsClient:
    """真 `fs_server.py` 的 stdio JSON-RPC 客户端（后台线程读 stdout，避免管道写满）。"""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(FS_SERVER)],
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
            raise AssertionError(
                f"{method} 在 {CALL_TIMEOUT}s 内没有回包；stderr={self.stderr_lines[-5:]}"
            )
        reply = json.loads(line)
        assert reply.get("id") == self._next_id, f"回包 id 对不上：{reply}"
        return reply

    def call(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), bool(result.get("isError"))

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


def wait_health(base: str, timeout: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(base + "/health", timeout=2.0)
            if response.status_code == 200:
                return response.json()
        except Exception as exc:  # noqa: BLE001 - not up yet
            last = exc
        time.sleep(0.25)
    raise SystemExit("server did not become healthy: " + str(last))


def parse_block(block: str) -> dict | None:
    name = None
    data: list[str] = []
    for line in block.split("\n"):
        if line.startswith("event:"):
            name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data.append(line[len("data:") :].lstrip())
    if name is None:
        return None
    body = "".join(data)
    return {"event": name, "data": json.loads(body) if body else None}


def stream_session_id(base: str, payload: dict[str, Any], timeout: float = 120.0) -> tuple[int, str | None, str]:
    """跑完一轮，返回 (HTTP 状态码, session_id, 原始 SSE 文本)。非 200 时 SSE 文本是响应体。"""
    session_id: str | None = None
    buffer = ""
    chunks: list[str] = []
    with httpx.Client(timeout=timeout) as client:
        with client.stream("POST", base + "/agent/stream", json=payload) as response:
            if response.status_code != 200:
                response.read()
                return response.status_code, None, response.text[:400]
            for chunk in response.iter_raw():
                text = chunk.decode("utf-8", "replace").replace("\r\n", "\n")
                buffer += text
                chunks.append(text)
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed and parsed["event"] == "session":
                        session_id = parsed["data"]["session_id"]
    return 200, session_id, "".join(chunks)


def start_backend(port: int, env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(BACKEND),
        env=env,
    )


def stop_backend(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()


def main() -> int:
    scratch = SCRATCH_ROOT / ("run-" + uuid.uuid4().hex[:8])
    workspace_a = scratch / "workspace-a"
    workspace_b = scratch / "outside-b"
    session_dir = scratch / "sessions"
    mcp_path = scratch / ".mcp.json"
    workspace_a.mkdir(parents=True)
    workspace_b.mkdir(parents=True)
    session_dir.mkdir(parents=True)
    (workspace_a / "sub-one").mkdir()
    (workspace_a / "sub-two").mkdir()
    (workspace_a / "a-file.txt").write_text("只是给 browse 用的", encoding="utf-8")

    port = free_port()
    base = "http://127.0.0.1:" + str(port)
    checker = Checker()
    # 越界申请的确认通道：真后端跑在随机端口，`.mcp.json` 里注入的就是这个地址。
    env = dict(
        os.environ,
        AGENT_MODE="fake",
        SESSION_DIR=str(session_dir),
        MCP_CONFIG_PATH=str(mcp_path),
        MCP_ASK_BACKEND_URL=base,
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    env.pop("AGENT_TOOLS", None)
    env.pop("SHELL_ALLOW_PREFIXES", None)  # 默认白名单，不做特殊放宽

    print("workspace A (会话工作目录) = " + str(workspace_a))
    print("workspace B (目录外的目标) = " + str(workspace_b))
    print("session_dir              = " + str(session_dir))
    print("mcp config               = " + str(mcp_path))
    print("backend                  = " + base)
    print()

    process = start_backend(port, env)
    fake = FakeGrantBackend()
    fake_url = fake.start()
    fs_client: FsClient | None = None
    try:
        health = wait_health(base)
        checker.check(health.get("ok") is True, "/health ok=true", json.dumps(health, ensure_ascii=False))
        print()

        # -- 1. 建 workspace=A 的会话 -------------------------------------------
        print("===== 1. 建 workspace=A 的会话（permission=write，需要 fs 服务器在场）=====")
        status, session_id, _ = stream_session_id(
            base,
            {"prompt": "你好", "permission": "write", "workspace": str(workspace_a)},
        )
        checker.check(status == 200 and bool(session_id), "建会话成功", f"status={status} session={session_id}")
        assert session_id, "没有 session id，后面的检查没有意义"
        state = httpx.get(f"{base}/agent/{session_id}/state", timeout=20.0).json()
        listing = httpx.get(base + "/sessions", timeout=20.0).json()
        row = next((item for item in listing["sessions"] if item["session_id"] == session_id), None)
        print("  /state.workspace = " + str(state.get("workspace")))
        print("  /sessions row    = " + json.dumps(row, ensure_ascii=False))
        checker.check(
            state.get("workspace") == str(workspace_a.resolve()),
            "1a. /state.workspace == A",
            f"{state.get('workspace')!r} vs {str(workspace_a.resolve())!r}",
        )
        checker.check(
            row is not None and row.get("workspace") == str(workspace_a.resolve()),
            "1b. /sessions 该行 workspace == A",
            f"{(row or {}).get('workspace')!r}",
        )
        print()

        # -- 2. 同会话换 workspace -> 409 ----------------------------------------
        print("===== 2. 同一会话换 workspace -> 409 =====")
        moved_status, _, moved_text = stream_session_id(
            base,
            {
                # mode / permission 都照原样带回来：这一条验的只该是 workspace（三项都是会话内固定的，
                # 少带一个 permission 会先撞上 permission 的 409，验不到 workspace）。
                "prompt": "换目录",
                "session_id": session_id,
                "permission": "write",
                "workspace": str(workspace_b),
            },
        )
        print("  HTTP " + str(moved_status) + " " + moved_text)
        checker.check(moved_status == 409, "2a. 换 workspace 是 409", "HTTP " + str(moved_status))
        checker.check(
            "workspace is fixed for this session" in moved_text,
            "2b. detail 说明 workspace 在会话内固定",
            moved_text[:200],
        )
        print()

        # -- 3. .mcp.json 里的 FS_WRITE_ROOT == A --------------------------------
        print("===== 3. 该会话的 .mcp.json =====")
        on_disk = json.loads(mcp_path.read_text(encoding="utf-8"))
        fs_env = on_disk["mcpServers"]["fs"]["env"]
        print("  fs env = " + json.dumps(fs_env, ensure_ascii=False))
        checker.check(
            fs_env.get("FS_WRITE_ROOT") == str(workspace_a.resolve()),
            "3a. .mcp.json 的 FS_WRITE_ROOT == A",
            f"{fs_env.get('FS_WRITE_ROOT')!r}",
        )
        checker.check(
            fs_env.get("MCP_ASK_BACKEND_URL") == base,
            "3b. 越界申请通道也写进了快照（MCP_ASK_BACKEND_URL）",
            f"{fs_env.get('MCP_ASK_BACKEND_URL')!r}",
        )
        print()

        # -- 4. 越界写：申请 / 允许 / 拒绝 -----------------------------------------
        print("===== 4. fs_write：A 内放行、A 外要申请 =====")
        child_env = dict(os.environ)
        child_env.update(
            {
                # 根与通道都取自**这台会话自己的快照**：验的就是这份快照对不对。
                "FS_WRITE_ROOT": fs_env["FS_WRITE_ROOT"],
                "MCP_ASK_BACKEND_URL": fake_url,
                "PYTHONIOENCODING": "utf-8",
            }
        )
        fs_client = FsClient(child_env)
        info = fs_client.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
        print("  MCP 服务器: " + json.dumps(info["result"]["serverInfo"], ensure_ascii=False))

        fake.questions.clear()
        inner = workspace_a / "inner.txt"
        payload, is_error = fs_client.call("fs_write", {"path": "inner.txt", "content": "A 内的文件"})
        ok = not is_error and payload.get("ok") is True and inner.read_text(encoding="utf-8") == "A 内的文件"
        checker.check(
            ok,
            "4a. 写 A 内成功（工作目录内）",
            f"isError={is_error} payload={json.dumps(payload, ensure_ascii=False)}",
        )
        checker.check(not fake.questions, "4b. 写 A 内不弹任何问题", f"问题数={len(fake.questions)}")

        # 允许：越界写 → 弹问题 → 「允许」→ 真的写入
        fake.questions.clear()
        fake.answer = ALLOW_LABEL
        outside_allow = workspace_b / "allowed.txt"
        payload, is_error = fs_client.call(
            "fs_write", {"path": str(outside_allow), "content": "批准后写到 A 外面"}
        )
        asked = fake.questions[-1] if fake.questions else {}
        options = [option.get("label") for option in asked.get("options") or []]
        print("  真实 question 帧 = " + json.dumps(asked, ensure_ascii=False))
        print("  返回 = " + json.dumps(payload, ensure_ascii=False))
        checker.check(
            not is_error
            and payload.get("ok") is True
            and outside_allow.read_text(encoding="utf-8") == "批准后写到 A 外面",
            "4c. 越界写：答「允许」→ 真的写进去了",
            f"isError={is_error} exists={outside_allow.exists()}",
        )
        checker.check(
            asked.get("header") == "访问工作目录外的路径？"
            and options == [ALLOW_LABEL, DENY_LABEL]
            and asked.get("allow_custom") is False
            and asked.get("grant") == {"kind": "outside_path", "path": str(outside_allow.resolve())}
            and str(outside_allow.resolve()) in (asked.get("question") or ""),
            "4d. 问题帧形状对：header/options/allow_custom/grant + 写明目标路径",
            f"header={asked.get('header')!r} options={options} grant={asked.get('grant')}",
        )

        # 本会话记住：同一目标再来一次，不再问
        fake.questions.clear()
        payload, is_error = fs_client.call(
            "fs_write", {"path": str(outside_allow), "content": "第二次写同一个目标"}
        )
        checker.check(
            not is_error
            and payload.get("ok") is True
            and outside_allow.read_text(encoding="utf-8") == "第二次写同一个目标"
            and not fake.questions,
            "4e. 批准过之后第二次写同一目标：直接放行（本会话记住）",
            f"isError={is_error} 问题数={len(fake.questions)}",
        )

        # 拒绝：越界写 → 弹问题 → 「拒绝」→ fs_outside_root 且无副作用
        fake.questions.clear()
        fake.answer = DENY_LABEL
        outside_deny = workspace_b / "denied.txt"
        payload, is_error = fs_client.call(
            "fs_write", {"path": str(outside_deny), "content": "不该落盘"}
        )
        asked = fake.questions[-1] if fake.questions else {}
        print("  真实 question 帧 = " + json.dumps(asked, ensure_ascii=False))
        print("  返回 = " + json.dumps(payload, ensure_ascii=False))
        checker.check(
            is_error
            and payload.get("ok") is False
            and (payload.get("error") or {}).get("code") == "fs_outside_root"
            and "未获授权" in ((payload.get("error") or {}).get("message") or "")
            and not outside_deny.exists()
            and len(fake.questions) == 1,
            "4f. 答「拒绝」→ fs_outside_root（未获授权）且一个字节都没写",
            f"isError={is_error} code={(payload.get('error') or {}).get('code')} "
            f"exists={outside_deny.exists()} 问题数={len(fake.questions)}",
        )
        print()

        # -- 5. GET /fs/browse ---------------------------------------------------
        print("===== 5. GET /fs/browse?path=<A> =====")
        browse = httpx.get(base + "/fs/browse", params={"path": str(workspace_a)}, timeout=20.0)
        body = browse.json()
        names = [entry["name"] for entry in body.get("entries", [])]
        print("  HTTP " + str(browse.status_code) + " " + json.dumps(body, ensure_ascii=False))
        checker.check(browse.status_code == 200, "5a. /fs/browse 200", "HTTP " + str(browse.status_code))
        checker.check(
            names == ["sub-one", "sub-two"],
            "5b. 列出 A 的子目录，且**不含** a-file.txt（只列目录）",
            f"entries={names}",
        )
        checker.check(
            body.get("parent") == str(workspace_a.resolve().parent),
            "5c. parent 指向上一级（前端「上一级」按钮要它）",
            f"{body.get('parent')!r}",
        )
        roots = httpx.get(base + "/fs/browse", timeout=20.0).json()
        checker.check(
            bool(roots.get("entries")) and roots.get("path") is None,
            "5d. 空 path 列根（Windows 盘符 / POSIX 的 /）",
            json.dumps(roots, ensure_ascii=False)[:200],
        )
        print()
    finally:
        if fs_client is not None:
            fs_client.close()
        fake.stop()
        stop_backend(process)
        shutil.rmtree(scratch, ignore_errors=True)

    print()
    if checker.failures:
        print(f"FAILED: {len(checker.failures)} 条没过")
        for item in checker.failures:
            print("  - " + item)
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
