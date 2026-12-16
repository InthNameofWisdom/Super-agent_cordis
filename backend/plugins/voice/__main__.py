"""`python -m plugins.voice` 直接起 stdio MCP server（契约 §3.9 的插件入口）。

两种启动方式都要能跑，因为 `.mcp.json` 只给得了 `command` + `args`（没有包上下文）：

* `python -m plugins.voice`（工作目录在 `backend/`，或 `PYTHONPATH=backend`）——包导入；
* `python backend/plugins/voice/__main__.py`——按文件路径跑，`__package__` 是空的，
  这里把 `backend/` 塞进 `sys.path` 再按包导入。

`VOICE_ENABLED=0` 时**打印一行原因并 exit 0**（不是错误：关闭语音是合法配置，
只是这通"外呼模式"没有工具可用）。原因写 stderr —— stdout 是 NDJSON 协议通道，
一行多余的字就会让 SDK 的 `initialize` 解析失败。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENABLED_ENV = "VOICE_ENABLED"
_FALSEY = ("0", "false", "no", "off")


def disabled(env: dict[str, str] | None = None) -> bool:
    """与 `server.voice_enabled()` 同一判据（刻意内联：禁用时不该 import 引擎与 httpx）。"""
    raw = (env.get(ENABLED_ENV) if env is not None else os.getenv(ENABLED_ENV)) or "1"
    return raw.strip().lower() in _FALSEY


def ensure_importable() -> None:
    if __package__ not in (None, ""):
        return
    root = str(BACKEND_DIR)
    if root not in sys.path:
        sys.path.insert(0, root)


def main() -> int:
    if disabled():
        print(
            f"voice MCP server 未启动：{ENABLED_ENV}=0，外呼能力已关闭（exit 0，不是错误）。",
            file=sys.stderr,
        )
        return 0
    ensure_importable()
    from plugins.voice.server import main as serve

    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
