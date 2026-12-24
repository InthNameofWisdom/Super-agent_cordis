#!/usr/bin/env python3
"""真机验证 `fs` 只读工具的 workspace 边界（§0.21「读也受约束」）。

它**不是单元测试**：真的起 `backend/mcp/fs_server.py` 子进程 + 真的 MCP stdio 帧 + 一个
**假后端**（只实现 `GET /internal/grants` 与 `POST /internal/questions`），因为"读也要申请权限"
这件事只能这样证明。验五条：

1. 读根内文件 / 列根内目录 → 直接成功，**不弹任何问题**（连 grants 都不查就更好，这里只看问题）；
2. 读根外文件 → 弹一张问题（打印后端的真实请求体），**答「拒绝」→ fs_outside_root（未获授权）**；
3. 读根外文件 → 答「允许」→ 真读到内容，且**本会话记住了**（第二次读同一目标不再弹问题）；
4. 根外目录当 grep 起点 → 同一条流程（读和写是同一把尺子）；
5. `FS_ALLOW_WRITE=0` 的子进程：`tools/list` **没有** fs_write / fs_edit，且硬 call 也调不动。

五条全过 → 退出码 0；有任何一条不符 → 退出码 1。
工作目录是仓库根下的 `.verify-fs-read/`，脚本自己建、跑完自己删。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER = REPO_ROOT / "backend" / "mcp" / "fs_server.py"
WORK_DIR = REPO_ROOT / ".verify-fs-read"
ASK_HEADER = "访问工作目录外的路径？"
ALLOW_LABEL = "允许"
DENY_LABEL = "拒绝"


def _out(text: str = "") -> None:
    print(text, flush=True)


class FakeBackend:
    """假后端：`GET /internal/grants` + `POST /internal/questions`（返回体与真后端同形）。"""

    def __init__(self) -> None:
        self.grants: list[str] = []
        self.questions: list[dict[str, Any]] = []
        self.allow = True
        backend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D102 - 静音访问日志
                pass

            def _send(self, status: int, body: dict[str, Any]) -> None:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
                if self.path.rstrip("/").endswith("/internal/grants"):
                    self._send(200, {"grants": backend.grants, "session_id": "s-verify"})
                else:
                    self._send(404, {"detail": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                if not self.path.rstrip("/").endswith("/internal/questions"):
                    self._send(404, {"detail": "not found"})
                    return
                body = json.loads(raw.decode("utf-8"))
                backend.questions.append(body)
                # 真后端的行为：用户答「允许」时把 grant.path 记进本会话。
                grant = body.get("grant") or {}
                if backend.allow and isinstance(grant, dict) and grant.get("path"):
                    backend.grants.append(str(grant["path"]))
                self._send(
                    200,
                    {
                        "question_id": "q-verify",
                        "status": "answered",
                        "answer": {
                            "labels": [ALLOW_LABEL if backend.allow else DENY_LABEL],
                            "custom": None,
                        },
                    },
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class Stdio:
    """一个真的 MCP 子进程：写一行请求、读一行响应（stdio NDJSON）。"""

    def __init__(self, root: Path, backend_url: str, *, allow_write: str = "0") -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env={
                **os.environ,
                "FS_WRITE_ROOT": str(root),
                "MCP_ASK_BACKEND_URL": backend_url,
                "FS_ALLOW_WRITE": allow_write,
            },
        )
        self._id = 0

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            frame["params"] = params
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(frame, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line.strip():
            raise RuntimeError(f"服务器没有回包（method={method}）；stderr={self._tail_stderr()}")
        return json.loads(line)

    def call(self, name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        result = reply["result"]
        return json.loads(result["content"][0]["text"]), bool(result["isError"])

    def _tail_stderr(self) -> str:
        try:
            assert self.proc.stderr
            return self.proc.stderr.read()[-800:]
        except Exception:
            return ""

    def close(self) -> int:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            return self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self.proc.kill()
            return -1


def check(label: str, condition: bool, detail: str = "") -> bool:
    _out(f"[{'PASS' if condition else 'FAIL'}] {label}" + (f"  {detail}" if detail else ""))
    return bool(condition)


def main() -> int:
    base = WORK_DIR / ("run-" + uuid.uuid4().hex[:8])
    root = base / "root"
    outside = base / "outside"
    root.mkdir(parents=True)
    outside.mkdir(parents=True)
    (root / "inside.txt").write_text("工作目录内的文件\n第二行\n", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "nested.txt").write_text("子目录里的文件\n", encoding="utf-8")
    (outside / "secret.txt").write_text("根外的秘密内容\n", encoding="utf-8")
    _out(f"工作区根（FS_WRITE_ROOT）: {root}")
    _out(f"根外目录（越界目标）     : {outside}")

    backend = FakeBackend()
    _out(f"假后端（grants/questions）: {backend.url}")
    results: list[bool] = []
    client: Stdio | None = None
    try:
        client = Stdio(root, backend.url, allow_write="0")
        info = client.request("initialize", {})
        _out(f"MCP 服务器: {info['result']['serverInfo']['name']} {info['result']['serverInfo']['version']}")
        tools = [tool["name"] for tool in client.request("tools/list")["result"]["tools"]]
        _out(f"工具（FS_ALLOW_WRITE=0）: {tools}")
        _out()

        _out("== 1. 根内：直接成功，不弹任何问题 ==")
        payload, is_error = client.call("fs_read", {"path": "inside.txt"})
        results.append(
            check(
                "1a. fs_read 根内文件",
                payload.get("ok") is True and not is_error and payload["content"] == "工作目录内的文件\n第二行",
                json.dumps(payload, ensure_ascii=False),
            )
        )
        payload, is_error = client.call("fs_ls", {})
        names = sorted(entry["name"] for entry in payload.get("entries", []))
        results.append(
            check(
                "1b. fs_ls 默认列工作目录根（含子目录 sub）",
                payload.get("ok") is True and names == ["inside.txt", "sub"],
                json.dumps(names, ensure_ascii=False),
            )
        )
        payload, is_error = client.call("fs_grep", {"pattern": "文件", "glob": "*.txt"})
        found = sorted({item["path"] for item in payload.get("matches", [])})
        results.append(
            check(
                "1c. fs_grep 根内匹配",
                payload.get("ok") is True and found == ["inside.txt", "sub/nested.txt"],
                json.dumps(found, ensure_ascii=False),
            )
        )
        payload, is_error = client.call("fs_find", {"name_glob": "*.txt"})
        results.append(
            check(
                "1d. fs_find 文件名匹配",
                payload.get("ok") is True and sorted(payload.get("matches", [])) == ["inside.txt", "sub/nested.txt"],
                json.dumps(payload.get("matches"), ensure_ascii=False),
            )
        )
        results.append(check("1e. 根内四次调用一个问题都没弹", backend.questions == [], f"questions={len(backend.questions)}"))
        _out()

        _out("== 2. 根外读：弹问题 → 答「拒绝」→ fs_outside_root ==")
        backend.allow = False
        secret = outside / "secret.txt"
        payload, is_error = client.call("fs_read", {"path": str(secret)})
        results.append(
            check(
                "2a. 答「拒绝」→ fs_outside_root 且未获授权",
                is_error is True
                and payload.get("error", {}).get("code") == "fs_outside_root"
                and "未获授权" in payload.get("error", {}).get("message", ""),
                json.dumps(payload, ensure_ascii=False),
            )
        )
        results.append(check("2b. 拒绝时没有泄露任何内容", "content" not in payload))
        results.append(check("2c. 确实弹了一次问题", len(backend.questions) == 1, f"questions={len(backend.questions)}"))
        if backend.questions:
            _out("    问题帧（后端收到的真实请求体）：")
            _out("      " + json.dumps(backend.questions[0], ensure_ascii=False))
        _out()

        _out("== 3. 根外读：答「允许」→ 读到内容，并且本会话记住 ==")
        backend.allow = True
        asked_before = len(backend.questions)
        payload, is_error = client.call("fs_read", {"path": str(secret)})
        results.append(
            check(
                "3a. 答「允许」→ 真的读到了根外文件",
                payload.get("ok") is True and payload.get("content") == "根外的秘密内容",
                json.dumps(payload, ensure_ascii=False),
            )
        )
        results.append(
            check(
                "3b. 允许后后端记下了这条授权",
                str(secret.resolve()) in backend.grants,
                json.dumps(backend.grants, ensure_ascii=False),
            )
        )
        again, _ = client.call("fs_read", {"path": str(secret)})
        results.append(
            check(
                "3c. 第二次读同一目标：直接放行，不再弹问题",
                again.get("ok") is True and len(backend.questions) == asked_before + 1,
                f"questions={len(backend.questions)}",
            )
        )
        _out()

        _out("== 4. 根外目录当扫描起点（grep）走同一条 ==")
        backend.allow = False
        before = len(backend.questions)
        payload, is_error = client.call("fs_grep", {"pattern": "秘密", "path": str(outside)})
        results.append(
            check(
                "4a. grep 起点越界 → 先问；这次答「拒绝」→ fs_outside_root",
                is_error is True and payload.get("error", {}).get("code") == "fs_outside_root",
                json.dumps(payload, ensure_ascii=False),
            )
        )
        results.append(check("4b. 确实为它弹了一次问题", len(backend.questions) == before + 1))
        _out()

        _out("== 5. FS_ALLOW_WRITE=0：写工具既不在清单里，也调不动 ==")
        results.append(
            check(
                "5a. tools/list 只有 4 个只读工具",
                tools == ["fs_read", "fs_ls", "fs_grep", "fs_find"],
                json.dumps(tools, ensure_ascii=False),
            )
        )
        payload, is_error = client.call("fs_write", {"path": "x.txt", "content": "x"})
        results.append(
            check(
                "5b. 硬 call fs_write 被拒（且一个字节都没写）",
                is_error is True and payload.get("error", {}).get("code") == "fs_bad_args" and not (root / "x.txt").exists(),
                json.dumps(payload, ensure_ascii=False),
            )
        )
        client.close()
        client = None

        writer = Stdio(root, backend.url, allow_write="1")
        writer.request("initialize", {})
        write_tools = [tool["name"] for tool in writer.request("tools/list")["result"]["tools"]]
        results.append(
            check(
                "5c. FS_ALLOW_WRITE=1 时清单变成 6 个（多了 fs_write / fs_edit）",
                write_tools == ["fs_read", "fs_ls", "fs_grep", "fs_find", "fs_write", "fs_edit"],
                json.dumps(write_tools, ensure_ascii=False),
            )
        )
        writer.close()
    finally:
        if client is not None:
            client.close()
        backend.close()
        shutil.rmtree(base, ignore_errors=True)
        try:
            WORK_DIR.rmdir()
        except OSError:
            pass

    passed = all(results)
    _out()
    if passed:
        _out("结论：根内读全部直接成功；根外读一律先弹问题，拒绝 → fs_outside_root，允许 → 读到并记住；"
             "read 档（FS_ALLOW_WRITE=0）连写工具都看不到（退出码 0）。")
        return 0
    _out(f"结论：有 {results.count(False)} 项不符合预期（退出码 1）。")
    return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    raise SystemExit(main())
