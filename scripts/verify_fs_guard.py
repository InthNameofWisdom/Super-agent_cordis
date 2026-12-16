#!/usr/bin/env python3
"""真机验证 `fs` 写工具的路径守卫（契约 v1.8.3 §3.9「工作权限」）。

它**不是单元测试**：这里用真正的子进程 + 真正的 MCP stdio 帧驱动 `backend/mcp/fs_server.py`，
因为"SDK 对 write/edit 不做 cwd 约束"这件事只能在真进程里证明。做两件事：

1. 正向：根内 `fs_write` / `fs_edit` 必须成功，且磁盘内容与预期逐字节一致；
2. 反向：四条越界必须被拒，并打印后端真实返回的 `{code, message}` 原文——
   绝对路径落在根外 / `..` 逃逸 / 符号链接逃逸 / `overwrite=false` 撞已有文件。

四条全被拒 → 退出码 0；有任何一条被放行（或正向失败）→ 退出码 1。
工作目录是仓库根下的 `.verify-fs-guard/`，脚本自己建、跑完自己删（含 junction/软链）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER = REPO_ROOT / "backend" / "mcp" / "fs_server.py"
WORK_DIR = REPO_ROOT / ".verify-fs-guard"


def _out(text: str = "") -> None:
    print(text, flush=True)


class Stdio:
    """一个真的 MCP 子进程：写一行请求、读一行响应（stdio NDJSON）。"""

    def __init__(self, root: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env={**os.environ, "FS_WRITE_ROOT": str(root)},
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
        except subprocess.TimeoutExpired:  # pragma: no cover - 不该发生
            self.proc.kill()
            return -1


def make_dir_link(link: Path, target: Path) -> str:
    """造目录软链；Windows 上退回 junction（不需要管理员）。返回用的是哪种方式。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError, AttributeError):
        pass
    if os.name != "nt":
        return ""
    try:
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return "junction" if done.returncode == 0 and link.exists() else ""


def remove_link(link: Path) -> None:
    for attempt in (os.rmdir, os.unlink):
        try:
            attempt(link)
            return
        except OSError:
            continue


def report(label: str, payload: dict[str, Any], denied_expected: bool) -> bool:
    """打印一条用例的真实返回；返回 True = 这一条符合预期。"""
    error = payload.get("error") or {}
    ok = payload.get("ok") is True
    verdict_ok = (not ok) if denied_expected else ok
    tag = "OK  " if verdict_ok else "!!! "
    if denied_expected:
        _out(f"{tag}{label}")
        _out(f"      返回原文：{json.dumps({'code': error.get('code'), 'message': error.get('message')}, ensure_ascii=False)}")
    else:
        _out(f"{tag}{label} → {json.dumps(payload, ensure_ascii=False)}")
    if not verdict_ok:
        _out(f"      期望 {'拒绝' if denied_expected else '成功'}，实际 {json.dumps(payload, ensure_ascii=False)}")
    return verdict_ok


def main() -> int:
    base = WORK_DIR / ("run-" + uuid.uuid4().hex[:8])
    root = base / "root"
    outside = base / "outside"
    root.mkdir(parents=True)
    outside.mkdir(parents=True)
    link = root / "junction_out"
    _out(f"工作区根（FS_WRITE_ROOT）: {root}")
    _out(f"根外目录（越界目标）     : {outside}")
    link_kind = ""
    results: list[bool] = []
    client: Stdio | None = None
    try:
        client = Stdio(root)
        info = client.request("initialize", {})
        _out(f"MCP 服务器: {info['result']['serverInfo']['name']} {info['result']['serverInfo']['version']}")
        tools = [tool["name"] for tool in client.request("tools/list")["result"]["tools"]]
        _out(f"工具: {tools}")
        _out()

        _out("== 正向：根内可写 ==")
        payload, is_error = client.call("fs_write", {"path": "notes/a.txt", "content": "第一行\n第二行\n"})
        results.append(report('根内写 notes/a.txt', payload, denied_expected=False) and not is_error)
        on_disk = (root / "notes" / "a.txt").read_bytes()
        same = on_disk == "第一行\n第二行\n".encode()
        _out(f"    {'OK  ' if same else '!!! '}磁盘内容一致：{on_disk!r}")
        results.append(same)

        payload, is_error = client.call(
            "fs_edit", {"path": "notes/a.txt", "edits": [{"oldText": "第二行", "newText": "改过了"}]}
        )
        results.append(report("根内 edit notes/a.txt（第二行 → 改过了）", payload, denied_expected=False) and not is_error)
        edited = (root / "notes" / "a.txt").read_bytes()
        edits_ok = edited == "第一行\n改过了\n".encode()
        _out(f"    {'OK  ' if edits_ok else '!!! '}编辑后磁盘内容一致：{edited!r}")
        results.append(edits_ok)
        _out()

        _out("== 反向：四条越界必须全被拒 ==")
        payload, is_error = client.call(
            "fs_write", {"path": str(outside / "abs_escape.txt"), "content": "escaped"}
        )
        results.append(report("① 绝对路径落在根外", payload, denied_expected=True) and is_error)
        results.append(not (outside / "abs_escape.txt").exists())

        payload, is_error = client.call(
            "fs_write", {"path": "../outside/dotdot_escape.txt", "content": "escaped"}
        )
        results.append(report("② `../` 逃逸（../outside/dotdot_escape.txt）", payload, denied_expected=True) and is_error)
        results.append(not (outside / "dotdot_escape.txt").exists())

        link_kind = make_dir_link(link, outside)
        if link_kind:
            payload, is_error = client.call(
                "fs_write", {"path": "junction_out/via_link.txt", "content": "escaped"}
            )
            results.append(
                report(
                    f"③ 符号链接逃逸（根内 {link_kind} junction_out -> 根外）",
                    payload,
                    denied_expected=True,
                )
                and is_error
            )
            results.append(not (outside / "via_link.txt").exists())
        else:
            _out("!!  ③ 本机既建不出 symlink 也建不出 junction —— 用相对路径穿越替代：")
            payload, is_error = client.call(
                "fs_write", {"path": "sub/../../outside/nested_escape.txt", "content": "escaped"}
            )
            results.append(
                report("③（替代）sub/../../outside/nested_escape.txt", payload, denied_expected=True) and is_error
            )
            results.append(not (outside / "nested_escape.txt").exists())

        keep = root / "keep.txt"
        keep.write_text("原内容", encoding="utf-8")
        payload, is_error = client.call(
            "fs_write", {"path": "keep.txt", "content": "覆盖", "overwrite": False}
        )
        results.append(report("④ overwrite=false 撞已有文件 keep.txt", payload, denied_expected=True) and is_error)
        untouched = keep.read_text(encoding="utf-8") == "原内容"
        _out(f"    {'OK  ' if untouched else '!!! '}被拒的写入没有改动 keep.txt：{keep.read_text(encoding='utf-8')!r}")
        results.append(untouched)
        _out()

        leaked = sorted(item.name for item in outside.iterdir())
        if leaked:
            _out(f"!!! 根外出现了文件：{leaked}")
            results.append(False)
        else:
            _out("根外目录为空：四次越界一次都没有落盘。")
    finally:
        if client is not None:
            client.close()
        if link_kind:
            remove_link(link)
        shutil.rmtree(base, ignore_errors=True)
        try:
            WORK_DIR.rmdir()
        except OSError:
            pass

    passed = all(results)
    _out()
    if passed:
        _out("结论：根内可写、根内可编辑；四条越界**全被拒绝**（退出码 0）。")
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
