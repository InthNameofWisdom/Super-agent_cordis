"""`.mcp.json` 是**生成的**，不是手写的（docs/sdk-notes §20）。

为什么必须生成：三个 MCP server 的 `command` 原来是裸 `python`。Windows 上 PATH 里几乎总有
`python`，Ubuntu 上常常只有 `python3` —— 于是三块功能（AI 反问 / 子智能体 / Cordis 桥）会整体哑掉，
错误还埋在 SDK 日志里。生成时写入**当前解释器的绝对路径**（`sys.executable`），后端跑在哪个解释器下，
MCP server 就用哪个解释器起，跨平台都不再依赖 PATH。

**按模式裁剪**（契约 v1.8.2 §3.9）：SDK 在 `Session.create()` 时把 `<cwd>/.mcp.json` 读成快照
（实测 docs/sdk-notes §24），所以哪个会话挂哪些 server，只能靠"建会话前把文件写成这个模式的样子"。
谁决定挂哪些：`app/modes.py` 的模式表；本模块只负责渲染 + 原子落盘，**不要在这里硬编码模式例外**。
`chat` **不是空清单**：它只挂 `ask`（纯对话不给读写/搜索，但必须保留"向你提问确认"的能力）——
真正的"没有工具"是 `mcpServers: {}`，那已经不是 chat 的形状了。不传 `mode` 时保持旧行为
（= work：ask/agents/cordis/search 四个 server）。

入库的是可读样例 `.mcp.json.example`；真正的 `.mcp.json` 每次后端启动时重写，并且已进 `.gitignore`。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import modes
from .config import BACKEND_DIR

log = logging.getLogger("app.mcp_config")

MCP_FILENAME = ".mcp.json"
EXAMPLE_FILENAME = ".mcp.json.example"

# key -> (相对仓库根的脚本路径, requestTimeoutMs)。
# 超时梯队不许降：后端提问 TTL 上限 900s < ask_server 等待 930s < 这里的 960s。
SERVERS: tuple[tuple[str, str, int], ...] = (
    ("ask", "backend/mcp/ask_server.py", 960_000),
    ("agents", "backend/mcp/agents_server.py", 360_000),
    ("cordis", "backend/mcp/cordis_server.py", 60_000),
    # 联网检索（契约 v1.3 P1）：一次检索是秒级的，60s 已经远超上游超时（默认 8s）。
    ("search", "backend/mcp/search_server.py", 60_000),
    # 工作区内的读写工具（契约 v1.8.3 §3.9 + §0.21）：**work/outbound 的三档权限都挂**。
    # SDK 自带的 write/edit/read/ls/grep/find 都不做 cwd 约束，所以读和写都只能由这个自带路径
    # 校验的 server 提供；read 档只是拿不到 fs_write/fs_edit（`FS_ALLOW_WRITE=0`，见 _server_env）。
    # 超时 600s：越界访问会经 `POST /internal/questions` 弹给用户确认（docs/plan-ui.md §7.5.3），
    # 而人在想的时候工具调用不能先被 SDK 判死 —— 后端问题 TTL 300s < fs 的询问 HTTP 超时 540s
    # < 这里的 600s，与 shell 同一条阶梯（shell 多一档命令自身 300s，所以它要 900s）。
    (modes.FS_SERVER, "backend/mcp/fs_server.py", 600_000),
    # 命令执行（§3.9 第三档 full）：只在 permission=full 时出现。requestTimeoutMs 要盖住
    # **一次"命令"可能花掉的全部时间**：人工确认最长等 540s（shell_server 的
    # SHELL_ASK_HTTP_TIMEOUT_SECONDS，见那里的阶梯 后端 TTL 300s < 540s）+ 命令自身的上限
    # 300s（MAX_TIMEOUT_MS）= 840s < 900s。给短了，SDK 会在用户还在想的时候先把调用判死。
    (modes.SHELL_SERVER, "backend/mcp/shell_server.py", 900_000),
    # ComfyUI 生图/生视频（docs/plan-subagents.md §0.22）：work/outbound 的**三档权限都挂**。
    # 超时 600s：`comfy_generate_image` 的 wait_seconds 默认 180s、上限 540s（MAX_WAIT_SECONDS），
    # 600s 才盖得住"人让它多等一会儿"这件事；`comfy_generate_video` 默认 wait_seconds=0
    #（提交即返回 job_id），视频的 20+ 分钟靠 comfy_job 轮询，不靠这个超时。
    (modes.COMFY_SERVER, "backend/mcp/comfy_server.py", 600_000),
    # 外呼 server（契约 §3.9 的 voice 工具）：只在 outbound 模式下出现在配置里。
    # 它住在插件目录里，核心 app **不 import 它**（守卫 grep 必须为空）——这里只是子进程的
    # 脚本路径，所以按段拼出来，免得把"导入方向"的守卫和"子进程路径"混成一件事。
    # 超时必须够长：一通电话是分钟级的，而 initiate_call 要等到通话结束才返回。
    (modes.VOICE_SERVER, os.path.join("backend", "plugins", "voice", "__main__.py"), 900_000),
)

# key -> (脚本, 超时)；按目录查表比线性扫元组更直白。
SERVER_TABLE: dict[str, tuple[str, int]] = {key: (script, timeout) for key, script, timeout in SERVERS}

# 语音 server 的脚本位置可被 VOICE_MCP_SCRIPT 覆盖（例如改回 backend/mcp/voice_server.py）。
VOICE_SCRIPT_ENV = "VOICE_MCP_SCRIPT"

# shell server 的确认通道（`POST /internal/questions`，与 ask_server 同一条）：它**必须显式
# 拿到后端 URL**——没配就是 fail closed（非白名单命令一律 shell_denied），而"忘了配"最容易
# 表现成"命令莫名其妙被拒绝"。所以由生成 .mcp.json 的人钉死并写进快照。
SHELL_ASK_ENV = "MCP_ASK_BACKEND_URL"
# 两个 server 各自读取工作目录根的环境变量名（与子进程里的常量一一对应）：
# `backend/mcp/fs_server.py` 的 WRITE_ROOT_ENV、`backend/mcp/shell_server.py` 的 ROOT_ENV。
FS_ROOT_ENV = "FS_WRITE_ROOT"
SHELL_ROOT_ENV = "SHELL_ROOT"
# fs 的写工具开关（§0.21）：read 档 = "0"（只有 fs_read/fs_ls/fs_grep/fs_find），write/full = "1"。
FS_ALLOW_WRITE_ENV = "FS_ALLOW_WRITE"
# comfy server 的五个 env（名字与 `backend/mcp/comfy_server.py` 里的常量一一对应）。
# `COMFYUI_API_KEY` **只注入、不打印**（日志/报错里都没有它）；空值时不写这个键，
# 免得"配了个空串"看起来像配好了。
COMFY_BASE_ENV = "COMFYUI_BASE_URL"
COMFY_KEY_ENV = "COMFYUI_API_KEY"
COMFY_SESSION_ENV = "COMFY_SESSION_ID"
COMFY_OUT_ROOT_ENV = "COMFY_OUT_ROOT"
COMFY_WORKSPACE_ENV = "COMFY_WORKSPACE"
#: ComfyUI 产物目录名：`<workspace>/comfy_out`（后端 `GET /media/{sid}/comfy_out/...` 也只服务它）。
COMFY_OUT_DIRNAME = "comfy_out"
# 后端自己的回环地址：本仓库的约定端口是 8000（与 ask_server 的 DEFAULT_BACKEND 一致）。
DEFAULT_BACKEND_URL = "http://127.0.0.1:8000"


def ask_backend_url() -> str:
    """shell 子进程要 POST 的后端根 URL：`MCP_ASK_BACKEND_URL`（后端跑在别的端口就改它）。"""
    raw = (os.getenv(SHELL_ASK_ENV) or "").strip()
    return (raw or DEFAULT_BACKEND_URL).rstrip("/")


def repo_root(backend_dir: Path | None = None) -> Path:
    """仓库根：`backend/` 的父目录（args 与 MCP 子进程的 cwd 都是相对它写的）。"""
    return Path(backend_dir or BACKEND_DIR).resolve().parent


def mcp_config_path(backend_dir: Path | None = None) -> Path:
    return repo_root(backend_dir) / MCP_FILENAME


def voice_script() -> str:
    """语音 server 的相对脚本路径（`VOICE_MCP_SCRIPT` 覆盖；空值回落默认）。"""
    raw = (os.getenv(VOICE_SCRIPT_ENV) or "").strip()
    return raw or SERVER_TABLE[modes.VOICE_SERVER][0]


def server_names(mode: str | None = None, permission: str | None = None) -> tuple[str, ...]:
    """这个 mode+permission 该挂哪些 server，按契约 §3.9 的表；未知值直接抛（不静默降级）。"""
    return modes.spec_for(mode, permission).mcp_servers


def _script_for(key: str, overrides: dict[str, str]) -> str:
    """脚本路径：显式覆盖 > 语音的环境变量 > 目录里的默认值。"""
    if key in overrides and overrides[key]:
        return overrides[key]
    return voice_script() if key == modes.VOICE_SERVER else SERVER_TABLE[key][0]


def _server_env(
    key: str,
    workspace: Path,
    permission: str = modes.DEFAULT_PERMISSION,
    session_id: str | None = None,
) -> dict[str, str] | None:
    """`fs`/`shell` 的根与确认通道由**生成配置的人**钉死：子进程读到的是绝对路径与 URL，
    而不是靠 cwd 或默认值猜。

    `.mcp.json` 的 `env` 是"额外注入/覆盖"（docs/sdk-notes §20），子进程本来也继承后端环境；
    显式写进来是为了让"根是哪儿 / 确认发到哪儿 / 能不能写"在这份快照里可查——排查
    "为什么写不进去"和"为什么命令被拒"时，第一个要看的就是它。

    **根 = 本会话的工作目录**（docs/plan-ui.md §7.5.2），不是仓库根：会话级 workspace 才是
    fs 与 shell 的边界。两个 server 各用自己已有的那个变量名装同一个目录 —— 多造一个名字就
    多一处能漂的地方。

    两个 server 也都拿到 `MCP_ASK_BACKEND_URL`：读写/执行越出工作目录时要经
    `POST /internal/questions` 向用户申请（§7.5.3），没这个 URL 就是 fail closed。

    `FS_ALLOW_WRITE`：**permission 档位的唯一落地点**（§0.21）。read → "0"（fs 只发 4 个只读
    工具），write/full → "1"（多出 fs_write/fs_edit）。写死成 "0"/"1" 而不是省略，是为了让
    "这台会话能不能写"在快照里可查，也不受后端环境里恰好有个同名变量影响。

    `comfy`（§0.22）拿到 5 个：ComfyUI 地址与令牌（令牌**只写进这份 gitignore 的快照**，
    从不进日志）、本会话 id（拼 `/media/<sid>/comfy_out/...` 用）、产物目录
    `COMFY_OUT_DIRNAME`（= `<workspace>/comfy_out`）、以及 workspace 本身（`image_path` 的解析根）。
    """
    if key == modes.FS_SERVER:
        return {
            FS_ROOT_ENV: str(workspace),
            SHELL_ASK_ENV: ask_backend_url(),
            FS_ALLOW_WRITE_ENV: "1" if permission in (modes.WRITE, modes.FULL) else "0",
        }
    if key == modes.SHELL_SERVER:
        return {SHELL_ROOT_ENV: str(workspace), SHELL_ASK_ENV: ask_backend_url()}
    if key == modes.COMFY_SERVER:
        env = {
            COMFY_BASE_ENV: (os.getenv(COMFY_BASE_ENV) or "").strip().rstrip("/"),
            COMFY_SESSION_ENV: (session_id or "").strip(),
            COMFY_OUT_ROOT_ENV: str(Path(workspace) / COMFY_OUT_DIRNAME),
            COMFY_WORKSPACE_ENV: str(workspace),
        }
        api_key = (os.getenv(COMFY_KEY_ENV) or "").strip()
        if api_key:
            env[COMFY_KEY_ENV] = api_key
        return env
    return None


def render_mcp_config(
    interpreter: str | None = None,
    backend_dir: Path | None = None,
    *,
    mode: str | None = None,
    permission: str | None = None,
    workspace: str | Path | None = None,
    servers: Iterable[str] | None = None,
    voice_override: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """与样例同结构的配置：`command` 是解释器绝对路径，server 集合由 mode/permission 决定。

    `servers` 显式指定时优先于 mode/permission（测试与验收用的窄口子）；都不给 = work + read。
    `workspace` 是本会话的工作目录（省略 = 仓库根），写进 fs/shell 的 `env` 当根。
    `session_id`（§0.22）只用于 comfy 的 `COMFY_SESSION_ID`：它决定工具返回的预览链接是
    `/media/<sid>/comfy_out/...`。省略 = 空串（comfy 工具照样能出图，只是 `url` 为 null）。
    调用方是 `main.py` 的 `_create_session`：只有那一刻才拿得到 session id（`sessions.py` 的
    create 锁里先调 prepare_mcp 再建会话，中间没有 sid）。
    """
    python = str(interpreter or sys.executable)
    root = repo_root(backend_dir)
    ws = Path(workspace).resolve() if workspace else root
    perm = modes.normalize_permission(permission)
    wanted: Sequence[str] = (
        tuple(servers) if servers is not None else server_names(mode, permission)
    )
    overrides = {modes.VOICE_SERVER: voice_override} if voice_override else {}
    rendered: dict[str, Any] = {}
    for key in wanted:
        if key not in SERVER_TABLE:
            raise ValueError(f"unknown mcp server {key!r}: known = {sorted(SERVER_TABLE)}")
        script, timeout_ms = SERVER_TABLE[key]
        target = (root / _script_for(key, overrides)).resolve()
        try:
            relative = target.relative_to(root).as_posix()
        except ValueError:  # 与仓库根无关的路径：原样写，宁可怪也不要静默丢 server
            relative = script
        entry: dict[str, Any] = {
            "command": python,
            "args": [relative],
            "requestTimeoutMs": timeout_ms,
        }
        env = _server_env(key, ws, perm, session_id)
        if env:
            entry["env"] = env
        rendered[key] = entry
    return {"mcpServers": rendered}


def render_mcp_config_text(
    interpreter: str | None = None,
    backend_dir: Path | None = None,
    *,
    mode: str | None = None,
    permission: str | None = None,
    workspace: str | Path | None = None,
    servers: Iterable[str] | None = None,
    voice_override: str | None = None,
    session_id: str | None = None,
) -> str:
    payload = render_mcp_config(
        interpreter,
        backend_dir,
        mode=mode,
        permission=permission,
        workspace=workspace,
        servers=servers,
        voice_override=voice_override,
        session_id=session_id,
    )
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def write_mcp_config(
    path: Path | None = None,
    *,
    interpreter: str | None = None,
    backend_dir: Path | None = None,
    mode: str | None = None,
    permission: str | None = None,
    workspace: str | Path | None = None,
    voice_override: str | None = None,
    session_id: str | None = None,
) -> Path | None:
    """原子写（mkstemp + os.replace）；内容逐字节相同时不动文件。失败返回 None，不抛。

    返回值是写过的路径；`None` 表示仓库根不可写（只读校验/权限问题），此时 MCP 工具起不来，
    由调用方记录一条 error —— 一个能起但 MCP 哑掉的后端比一个起不来的后端更难查。

    `workspace` 进 `env`，所以换工作目录的那一刻文件内容就变了（"逐字节相同就不动文件"这条
    规则照旧：同一个 workspace 的第二次渲染仍然不碰 mtime）。
    """
    target = Path(path) if path is not None else mcp_config_path(backend_dir)
    text = render_mcp_config_text(
        interpreter,
        backend_dir,
        mode=mode,
        permission=permission,
        workspace=workspace,
        voice_override=voice_override,
        session_id=session_id,
    )
    payload = text.encode("utf-8")
    try:
        current = target.read_bytes()
    except OSError:
        current = None
    if current == payload:
        log.info(
            "mcp config unchanged interpreter=%s mode=%s permission=%s workspace=%s path=%s",
            interpreter or sys.executable,
            modes.normalize(mode),
            modes.normalize_permission(permission),
            workspace or "-",
            target,
        )
        return target

    # mkstemp 必须在 try 里：当 `MCP_CONFIG_PATH` 指向一个还不存在的目录时，它会抛
    # FileNotFoundError，而这个函数的契约是"失败返回 None，不抛"。之前它写在 try 外，
    # 直接导致后端启动 `Application startup failed` —— 一个配置路径写错就把整个进程带走。
    temp_path: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_path = tempfile.mkstemp(dir=str(target.parent), prefix=".mcp-config-", suffix=".tmp")
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
        os.replace(temp_path, target)
    except OSError as exc:
        log.warning("mcp config write failed path=%s err=%s", target, exc)
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        return None
    log.info(
        "mcp config written interpreter=%s mode=%s permission=%s workspace=%s path=%s servers=%s",
        interpreter or sys.executable,
        modes.normalize(mode),
        modes.normalize_permission(permission),
        workspace or "-",
        target,
        ",".join(json.loads(text)["mcpServers"]),
    )
    return target
