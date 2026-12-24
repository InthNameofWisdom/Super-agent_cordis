"""`.mcp.json` 的生成与写盘（docs/sdk-notes §20）。

为什么值得单独测：三个 MCP server（ask/agents/cordis）全部靠这个文件起进程，而 `command` 一旦
退回裸 `python`，Ubuntu 上就整体哑掉，错误还埋在 SDK 日志里 —— 这里钉住"写绝对解释器路径"、
"三个 key 齐全"、"超时梯队不变"、"幂等"、"损坏能覆盖"这五件事。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

from app import mcp_config
from app.config import ROOT_DIR

# A private directory inside the repo: the OS temp dir is not listable from this sandboxed test
# process, and pytest's own tmp_path base hits the same wall (same trick as test_history.py).
WORK_ROOT = Path(__file__).resolve().parents[1] / ".test-mcp"


@pytest.fixture()
def work_dir():
    root = WORK_ROOT / ("c-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)

# §0.21：`fs` 现在 work/outbound 的**三档权限都挂**（读也受管），所以它属于默认 work+read 的清单。
# §0.22：`comfy`（ComfyUI 生图/生视频）同样三档都挂，超时 600s（要盖住 `comfy_generate_image`
# 的 wait_seconds 上限 540s；视频默认不等，靠 comfy_job 轮询）。
EXPECTED_TIMEOUTS = {
    "ask": 960_000,
    "agents": 360_000,
    "cordis": 60_000,
    "search": 60_000,
    "comfy": 600_000,
    "fs": 600_000,
}
EXPECTED_ARGS = {
    "ask": ["backend/mcp/ask_server.py"],
    "agents": ["backend/mcp/agents_server.py"],
    "cordis": ["backend/mcp/cordis_server.py"],
    "search": ["backend/mcp/search_server.py"],
    "comfy": ["backend/mcp/comfy_server.py"],
    "fs": ["backend/mcp/fs_server.py"],
}


def test_render_uses_the_running_interpreter_and_keeps_all_three_servers():
    config = mcp_config.render_mcp_config()
    servers = config["mcpServers"]
    assert set(servers) == set(EXPECTED_TIMEOUTS)
    for key, server in servers.items():
        assert server["command"] == sys.executable, "must be the absolute interpreter path"
        assert server["args"] == EXPECTED_ARGS[key], "args stay repo-root relative"
        assert (ROOT_DIR / server["args"][0]).is_file()
        assert server["requestTimeoutMs"] == EXPECTED_TIMEOUTS[key]


def test_render_honours_an_explicit_interpreter_and_serialises_as_json():
    text = mcp_config.render_mcp_config_text(interpreter="/usr/bin/python3.12")
    assert text.endswith("\n")
    rendered = json.loads(text)
    for server in rendered["mcpServers"].values():
        assert server["command"] == "/usr/bin/python3.12"


def test_write_is_idempotent_and_does_not_touch_mtime(work_dir: Path):
    target = work_dir / mcp_config.MCP_FILENAME
    assert mcp_config.write_mcp_config(target) == target
    first = target.read_bytes()
    stale = 1_600_000_000
    os.utime(target, (stale, stale))

    assert mcp_config.write_mcp_config(target) == target
    assert target.read_bytes() == first
    assert int(target.stat().st_mtime) == stale, "identical content must not be rewritten"
    assert not list(work_dir.glob(".mcp-config-*")), "no temporary file may survive"


def test_render_filters_by_mode_and_voice_script_is_env_overridable(monkeypatch, work_dir: Path):
    """契约 v1.8.2 §3.9：配置按模式裁剪（chat 只留 ask）；语音 server 的位置可由 VOICE_MCP_SCRIPT 改写。"""
    assert list(mcp_config.render_mcp_config(mode="chat")["mcpServers"]) == ["ask"]
    assert list(mcp_config.render_mcp_config(mode="work")["mcpServers"]) == [
        "ask",
        "agents",
        "cordis",
        "search",
        "comfy",
        "fs",
    ]
    assert list(mcp_config.render_mcp_config(mode="outbound")["mcpServers"]) == [
        "ask",
        "agents",
        "cordis",
        "search",
        "voice",
        "comfy",
        "fs",
    ]
    monkeypatch.setenv(mcp_config.VOICE_SCRIPT_ENV, "backend/mcp/ask_server.py")
    outbound = mcp_config.render_mcp_config(mode="outbound")["mcpServers"]["voice"]
    assert outbound["args"] == ["backend/mcp/ask_server.py"]
    assert outbound["command"] == sys.executable
    assert mcp_config.write_mcp_config(work_dir / mcp_config.MCP_FILENAME, mode="chat") is not None
    written = json.loads((work_dir / mcp_config.MCP_FILENAME).read_text(encoding="utf-8"))
    assert list(written["mcpServers"]) == ["ask"]


def test_write_replaces_a_corrupt_file(work_dir: Path):
    target = work_dir / mcp_config.MCP_FILENAME
    target.write_text('{"mcpServers": {"ask": {"command": "python"', encoding="utf-8")
    assert mcp_config.write_mcp_config(target, interpreter="/opt/py/bin/python3") == target
    repaired = json.loads(target.read_text(encoding="utf-8"))
    assert repaired["mcpServers"]["ask"]["command"] == "/opt/py/bin/python3"
    assert set(repaired["mcpServers"]) == set(EXPECTED_TIMEOUTS)
