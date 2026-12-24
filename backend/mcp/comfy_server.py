#!/usr/bin/env python3
"""ComfyUI 生图 / 视频（`comfy_*` 工具）—— 纯标准库的 MCP stdio 服务器。

为什么单独一个 server 而不是复用插件：本仓库的会话只挂自己渲染的 `.mcp.json`
（`backend/app/mcp_config.py`），外挂插件目录不在快照里、也不由我们控制（见 docs/plan-subagents.md
§0.22）。所以三件事必须自备：**工作流**（`backend/mcp/comfy_workflows/*.json`）、**产物落盘**
（`<workspace>/comfy_out/`）、**异步作业**。

四个设计要点（缺一个就出问题）：

1. **异步作业**：`POST /prompt` 只是入队，`comfy_generate_video` 默认 `wait_seconds=0` 立刻返回
   `job_id`；视频可能 20+ 分钟（quality 档 r2v 实测 21 分钟），远超 MCP 的 requestTimeoutMs。
   轮询用 `comfy_job`，**状态源是 ComfyUI 的 `/history` 与 `/queue`**，所以子进程重启后照样能查
   （本进程内存只记一条 trace，不是事实来源）。
2. **产物落在 workspace**：`GET /view` 下载后写进 `COMFY_OUT_ROOT`（= `<workspace>/comfy_out`），
   返回 `path`（相对 workspace）与 `url` = `/media/<session_id>/comfy_out/<file>`（后端端点见
   `backend/app/main.py`），对话里能直接预览。
3. **权重名写死在 workflow JSON 里**，且都是 `/object_info` 实测存在的文件（来源与替换见
   `comfy_workflows/README.md`）。不要凭记忆改模型名：服务器对不存在的文件名在**校验阶段**
   直接 `value_not_in_list`。
4. **失败也要结构化**：所有错误都是 `isError:true` + `{"ok":false,"error":{code,message}}`
   （与 `fs_server` / `search_server` 同口径）。模型靠 code 区分"没连上"（`comfy_unreachable`）、
   "参数错"（`comfy_bad_args`）、"作业挂了"（`comfy_job_failed`）。

环境变量（由 `mcp_config` 渲染进 `.mcp.json` 的 `env`，见 `app/mcp_config.py`）：

| 变量 | 含义 |
|---|---|
| `COMFYUI_BASE_URL` | ComfyUI 根地址（如 `http://10.138.50.151:8288`） |
| `COMFYUI_API_KEY` | Bearer 令牌（**不要打印**；缺失时服务端会回 401） |
| `COMFY_SESSION_ID` | 本会话 id，只用来拼 `/media/<sid>/comfy_out/...` |
| `COMFY_OUT_ROOT` | 产物落盘目录（`<workspace>/comfy_out`） |
| `COMFY_WORKSPACE` | 会话工作目录（`image_path` 的解析根；省略时用 `COMFY_OUT_ROOT` 的父目录） |
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "comfy", "version": "1.0.0"}

BASE_URL_ENV = "COMFYUI_BASE_URL"
API_KEY_ENV = "COMFYUI_API_KEY"
SESSION_ENV = "COMFY_SESSION_ID"
OUT_ROOT_ENV = "COMFY_OUT_ROOT"
WORKSPACE_ENV = "COMFY_WORKSPACE"
POLL_ENV = "COMFY_POLL_SECONDS"
DEBUG_LOG_ENV = "COMFY_DEBUG_LOG"

TOOL_STATUS = "comfy_status"
TOOL_GENERATE_IMAGE = "comfy_generate_image"
TOOL_GENERATE_VIDEO = "comfy_generate_video"
TOOL_JOB = "comfy_job"
TOOL_CANCEL = "comfy_cancel"

# 错误码 -> 模型的下一步动作。comfy_unreachable 是环境问题（别重试参数），
# comfy_bad_args 是参数错（改参数重试），comfy_job_failed 是这次作业本身挂了（换 prompt/重提）。
E_UNREACHABLE = "comfy_unreachable"
E_BAD_ARGS = "comfy_bad_args"
E_OUTSIDE_ROOT = "comfy_outside_root"
E_NOT_FOUND = "comfy_not_found"
E_HTTP = "comfy_http_error"
E_GRAPH = "comfy_graph_rejected"
E_JOB_FAILED = "comfy_job_failed"
E_IO = "comfy_io_error"

DEFAULT_TIMEOUT = 30.0
STATUS_TIMEOUT = 15.0
SUBMIT_TIMEOUT = 60.0
UPLOAD_TIMEOUT = 120.0
DOWNLOAD_TIMEOUT = 300.0
DEFAULT_POLL_SECONDS = 2.0

# 图：默认 1344×768（16 的倍数；EmptySD3LatentImage 要求 16 的倍数）、8 步、实测 ~112s。
DEFAULT_IMAGE_WIDTH = 1344
DEFAULT_IMAGE_HEIGHT = 768
DEFAULT_IMAGE_STEPS = 8
MAX_IMAGE_SIDE = 2048
MIN_IMAGE_SIDE = 64
MAX_IMAGE_STEPS = 50
# 默认等这么久还没出结果就返回 running，让模型再轮询（SDK 的 requestTimeoutMs 是 600s）。
DEFAULT_WAIT_IMAGE = 180.0
DEFAULT_WAIT_VIDEO = 0.0
MAX_WAIT_SECONDS = 540.0

# ---- H3 视频约束 -------------------------------------------------------------------
# `lengthGrid = [步长, 偏移]`：合法采样帧数 = 步长 * k + 偏移（与插件 `snapLengthToGrid` 同一算法，
# 非网格值**向上取整**到网格）。124 = 17*7 + 5 —— 5 秒 @24fps 恰好落在网格上。
LENGTH_GRID_STEP = 17
LENGTH_GRID_OFFSET = 5
MAX_VIDEO_FRAMES = 310
DEFAULT_VIDEO_LENGTH = 124

# kind:tier -> (workflow 文件, 宽, 高, 步数)。权重名都在 workflow JSON 里。
WORKFLOWS: dict[str, tuple[str, int, int, int]] = {
    "i2v:balanced": ("h3_i2v_balanced.json", 1344, 768, 8),
    "r2v:fast": ("h3_r2v_fast.json", 832, 480, 4),
    "r2v:quality": ("h3_r2v_quality.json", 1344, 768, 20),
}
# 每个 kind 收哪些 tier；默认档在 DEFAULT_TIERS 里。
TIERS: dict[str, tuple[str, ...]] = {"i2v": ("balanced",), "r2v": ("fast", "quality")}
DEFAULT_TIERS: dict[str, str] = {"i2v": "balanced", "r2v": "fast"}

WORKFLOW_DIR = Path(__file__).resolve().parent / "comfy_workflows"
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
VIDEO_SUFFIXES = (".mp4", ".webm", ".mov", ".mkv")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ComfyError(Exception):
    """一次工具调用的可预期失败：code + 人/模型能读懂的 message。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


def trace(event: str, **fields: Any) -> None:
    """可选 JSONL 追踪（`COMFY_DEBUG_LOG=<path>`）；永不抛异常，永不打断 MCP 会话。"""
    path = os.getenv(DEBUG_LOG_ENV)
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


# -- 环境 ---------------------------------------------------------------------------


def base_url() -> str:
    return (os.getenv(BASE_URL_ENV) or "").strip().rstrip("/")


def api_key() -> str:
    return (os.getenv(API_KEY_ENV) or "").strip()


def session_id() -> str:
    return (os.getenv(SESSION_ENV) or "").strip()


def out_root() -> Path:
    """产物落盘根（`COMFY_OUT_ROOT`，缺省 = `COMFY_WORKSPACE/comfy_out`，再缺省 = 仓库根/comfy_out）。"""
    raw = (os.getenv(OUT_ROOT_ENV) or "").strip()
    if raw:
        return Path(raw).resolve()
    return (workspace_root() / "comfy_out").resolve()


def workspace_root() -> Path:
    """`image_path` 的解析根：`COMFY_WORKSPACE` → `COMFY_OUT_ROOT` 的父目录 → 仓库根。"""
    raw = (os.getenv(WORKSPACE_ENV) or "").strip()
    if raw:
        return Path(raw).resolve()
    out = (os.getenv(OUT_ROOT_ENV) or "").strip()
    if out:
        return Path(out).resolve().parent
    return Path(__file__).resolve().parents[2]


def poll_seconds() -> float:
    raw = (os.getenv(POLL_ENV) or "").strip()
    try:
        return max(0.05, float(raw)) if raw else DEFAULT_POLL_SECONDS
    except ValueError:
        return DEFAULT_POLL_SECONDS


# -- HTTP 传输（测试只替换这一个函数）-----------------------------------------------


def _send(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, bytes]:
    """一次 HTTP 往返 -> (status, body)。**连接层面的失败一律 `comfy_unreachable`**。

    只在这一层碰网络：测试把 `_send` 换掉就完全不联网（tests/test_comfy.py）。
    """
    base = base_url()
    if not base:
        raise ComfyError(
            E_UNREACHABLE,
            f"{BASE_URL_ENV} 未配置：这个会话没有 ComfyUI 地址，先让用户在后端 .env 里配置并重开会话。",
        )
    url = base + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    request_headers = {"Accept": "application/json"}
    key = api_key()
    if key:
        # 头里带令牌但**永不进日志/错误文本**（这是本文件唯一接触 key 的地方）。
        request_headers["Authorization"] = f"Bearer {key}"
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            payload = b""
        return int(exc.code), payload
    except ComfyError:
        raise
    except Exception as exc:  # noqa: BLE001 - 连不上/超时/DNS 都是"不可达"
        raise ComfyError(
            E_UNREACHABLE,
            f"连接 ComfyUI 失败（{base}{path}）：{exc}。"
            "服务可能正在重启或掉线（交接文档里 8288 会抖 1–3 分钟），稍后再试一次 comfy_status。",
        ) from None


def _detail(body: bytes) -> str:
    text = body.decode("utf-8", "replace").strip()
    return text[:400] if text else "(empty body)"


def json_request(
    method: str,
    path: str,
    *,
    payload: Any = None,
    query: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> Any:
    """JSON 往返：2xx 解析 body；其余抛 `comfy_http_error`（401 单独提示"key 不对"）。"""
    body = None
    headers: dict[str, str] = {}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, raw = _send(method, path, query=query, body=body, headers=headers, timeout=timeout)
    if status == 401:
        raise ComfyError(
            E_HTTP,
            f"ComfyUI 回了 401（{method} {path}）：Bearer 令牌不匹配。"
            f"检查后端 .env 的 {API_KEY_ENV} 是否与服务端一致（本工具不打印令牌）。",
        )
    if not 200 <= status < 300:
        raise ComfyError(E_HTTP, f"ComfyUI {method} {path} -> HTTP {status}: {_detail(raw)}")
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"detail": text[:400]}


def download(path: str, query: dict[str, str], *, timeout: float = DOWNLOAD_TIMEOUT) -> bytes:
    status, raw = _send("GET", path, query=query, headers={"Accept": "*/*"}, timeout=timeout)
    if status == 401:
        raise ComfyError(E_HTTP, f"ComfyUI 回了 401（GET {path}）：Bearer 令牌不匹配。")
    if not 200 <= status < 300:
        raise ComfyError(E_HTTP, f"ComfyUI GET {path} -> HTTP {status}: {_detail(raw)}")
    return raw


def upload_image(source: Path) -> str:
    """`POST /upload/image`（multipart）-> LoadImage 要用的 `image` 值（含 subfolder）。"""
    boundary = "----comfy" + uuid.uuid4().hex
    name = _SAFE_NAME.sub("_", source.name) or "upload.png"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    tail = (
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue"
        f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\ninput"
        f"\r\n--{boundary}--\r\n"
    ).encode("utf-8")
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise ComfyError(E_IO, f"读取待上传的图片失败：{source}（{exc}）") from None
    status, raw = _send(
        "POST",
        "/upload/image",
        body=head + data + tail,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        timeout=UPLOAD_TIMEOUT,
    )
    if not 200 <= status < 300:
        raise ComfyError(E_HTTP, f"上传图片失败：POST /upload/image -> HTTP {status}: {_detail(raw)}")
    try:
        info = json.loads(raw.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        raise ComfyError(E_HTTP, f"上传图片的返回不是 JSON：{_detail(raw)}") from None
    uploaded = str(info.get("name") or "").strip()
    if not uploaded:
        raise ComfyError(E_HTTP, f"上传后没拿到文件名：{_detail(raw)}")
    subfolder = str(info.get("subfolder") or "").strip().strip("/")
    return f"{subfolder}/{uploaded}" if subfolder else uploaded


# -- ComfyUI 状态 -------------------------------------------------------------------


def system_stats() -> dict[str, Any]:
    data = json_request("GET", "/system_stats", timeout=STATUS_TIMEOUT)
    return data if isinstance(data, dict) else {}


def queue_state() -> tuple[list[str], list[str]]:
    """`/queue` -> (running ids, pending ids)。条目形如 [number, prompt_id, …]。"""
    data = json_request("GET", "/queue", timeout=STATUS_TIMEOUT)
    data = data if isinstance(data, dict) else {}

    def ids(key: str) -> list[str]:
        out: list[str] = []
        for item in data.get(key) or []:
            if isinstance(item, (list, tuple)) and len(item) > 1:
                out.append(str(item[1]))
            elif isinstance(item, str):
                out.append(item)
        return out

    return ids("queue_running"), ids("queue_pending")


def history_entry(prompt_id: str) -> dict[str, Any] | None:
    data = json_request("GET", f"/history/{urllib.parse.quote(prompt_id, safe='')}", timeout=STATUS_TIMEOUT)
    if not isinstance(data, dict):
        return None
    entry = data.get(prompt_id)
    return entry if isinstance(entry, dict) else None


def _entry_error(entry: dict[str, Any]) -> str | None:
    """history 条目里的执行错误（`status.status_str == "error"`）-> 可读原因；没出错是 None。"""
    status = entry.get("status")
    status = status if isinstance(status, dict) else {}
    if str(status.get("status_str") or "").lower() != "error":
        return None
    for message in status.get("messages") or []:
        if not isinstance(message, (list, tuple)) or len(message) < 2:
            continue
        kind, body = message[0], message[1]
        if str(kind).lower() in ("execution_error", "execution_interrupted") and isinstance(body, dict):
            node = body.get("node_type") or body.get("node_id") or "?"
            text = body.get("exception_message") or body.get("exception_type") or kind
            return f"{kind} @ {node}: {str(text).strip()[:400]}"
    return "ComfyUI 报告该作业执行失败（status_str=error，未给出细节）"


def resolve_state(prompt_id: str) -> tuple[str, Any]:
    """(状态, 附加) —— done->history 条目 / error->原因 / running|queued / unknown（查不到）。"""
    entry = history_entry(prompt_id)
    if entry is not None:
        failure = _entry_error(entry)
        if failure is not None:
            return "error", failure
        if entry.get("outputs"):
            return "done", entry
        # 有 history 但没 outputs：还在收尾（或这个作业本来就不产文件）
        status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
        if status.get("completed") is False:
            return "running", None
        return "error", "作业出现在 /history 里但没有产出任何文件（outputs 为空）"
    running, pending = queue_state()
    if prompt_id in running:
        return "running", None
    if prompt_id in pending:
        return "queued", None
    return "unknown", None


def submit(graph: dict[str, Any]) -> str:
    """`POST /prompt` -> prompt_id。图被拒时把 ComfyUI 的 node_errors 原样带出来。"""
    payload = {"prompt": graph, "client_id": CLIENT_ID}
    data = json_request("POST", "/prompt", payload=payload, timeout=SUBMIT_TIMEOUT)
    data = data if isinstance(data, dict) else {}
    prompt_id = str(data.get("prompt_id") or "").strip()
    node_errors = data.get("node_errors")
    if node_errors:
        raise ComfyError(
            E_GRAPH,
            "ComfyUI 拒绝了这个工作流（node_errors）："
            + json.dumps(node_errors, ensure_ascii=False)[:600],
        )
    if not prompt_id:
        raise ComfyError(E_GRAPH, f"/prompt 没有返回 prompt_id：{json.dumps(data, ensure_ascii=False)[:400]}")
    return prompt_id


CLIENT_ID = "dsh-" + uuid.uuid4().hex[:12]
# 本进程见过的作业（纯 trace 用途，不是事实来源；重启后 /history 照样能查）。
_JOBS: dict[str, dict[str, Any]] = {}


# -- 工作流 -------------------------------------------------------------------------


def load_workflow(filename: str) -> dict[str, Any]:
    """读 `comfy_workflows/<filename>` 并深拷贝（每次提交都要一份干净的图）。"""
    path = WORKFLOW_DIR / filename
    try:
        graph = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ComfyError(E_IO, f"读不到工作流文件 {path}：{exc}") from None
    except json.JSONDecodeError as exc:
        raise ComfyError(E_IO, f"工作流文件 {path} 不是合法 JSON：{exc}") from None
    if not isinstance(graph, dict):
        raise ComfyError(E_IO, f"工作流文件 {path} 不是一个 graph 对象")
    return json.loads(json.dumps(graph))


def _set(graph: dict[str, Any], node: str, field: str, value: Any) -> None:
    target = graph.get(node)
    if not isinstance(target, dict) or not isinstance(target.get("inputs"), dict):
        raise ComfyError(E_IO, f"工作流缺少节点 {node}（{field} 无法回填）—— workflow JSON 被改坏了")
    target["inputs"][field] = value


# -- 产物落盘 -----------------------------------------------------------------------


def _timestamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def kind_of(filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix in VIDEO_SUFFIXES:
        return "video"
    if suffix in IMAGE_SUFFIXES:
        return "image"
    return "file"


def save_output(filename: str, data: bytes) -> dict[str, Any]:
    """把下载到的字节写进 `COMFY_OUT_ROOT`，返回 `{path, url, name, bytes}`。

    文件名前缀加时间戳（`20261217-101112_zimage_00001_.png`）：ComfyUI 的 filename 自带
    `_00001_` 序号，不同作业会重名 —— 不带时间戳就会互相覆盖。写到一半不留残片（`.part` + replace）。
    """
    root = out_root()
    stem = _SAFE_NAME.sub("_", Path(filename).name) or "output.bin"
    stamp = _timestamp()
    target = root / f"{stamp}_{stem}"
    index = 1
    while target.exists():
        target = root / f"{stamp}-{index}_{stem}"
        index += 1
    try:
        root.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        with open(part, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, target)
    except OSError as exc:
        raise ComfyError(E_IO, f"写入产物 {target} 失败：{exc}") from None
    return {"path": display_path(target), "url": media_url(target.name), "name": target.name, "bytes": len(data)}


def display_path(target: Path) -> str:
    """相对 workspace 的路径（拿不到相对路径就给绝对路径，不谎报）。"""
    try:
        return target.resolve().relative_to(workspace_root()).as_posix()
    except (ValueError, OSError):
        return str(target)


def media_url(name: str) -> str | None:
    """`/media/<sid>/comfy_out/<name>`；没有 session id 时返回 None（前端就没法预览，如实说）。"""
    sid = session_id()
    if not sid:
        return None
    if out_root() == (workspace_root() / "comfy_out").resolve():
        return f"/media/{urllib.parse.quote(sid, safe='')}/comfy_out/{urllib.parse.quote(name)}"
    # 产物目录被改到 workspace 之外的别处：后端的 /media 只服务 workspace/comfy_out，给不出链接。
    return None


def collect_outputs(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """history 条目里的产出 -> 下载 -> 落盘 -> `[{path, url, kind, bytes, filename}]`。

    ComfyUI 的输出形状随节点而变（`images` / `gifs` / `videos` …）：所以**不认键名**，只要
    `outputs.<node>.<any>` 是 `[{filename, subfolder, type}]` 就取。同一条产出可能出现在多个
    节点下（SaveVideo + 别的收尾节点），按 filename 去重。
    """
    outputs: list[dict[str, Any]] = []
    seen: set[str] = set()
    nodes = entry.get("outputs")
    nodes = nodes if isinstance(nodes, dict) else {}
    for node_id, node_out in nodes.items():
        if not isinstance(node_out, dict):
            continue
        for items in node_out.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                filename = str(item.get("filename") or "").strip()
                if not filename or filename in seen:
                    continue
                seen.add(filename)
                subfolder = str(item.get("subfolder") or "").strip()
                type_ = str(item.get("type") or "output").strip() or "output"
                blob = download(
                    "/view", {"filename": filename, "subfolder": subfolder, "type": type_}
                )
                saved = save_output(filename, blob)
                outputs.append(
                    {
                        "path": saved["path"],
                        "url": saved["url"],
                        "kind": kind_of(filename),
                        "bytes": saved["bytes"],
                        "filename": filename,
                        "node": str(node_id),
                    }
                )
    return outputs


# -- 参数解析 -----------------------------------------------------------------------


def _int_arg(
    args: dict[str, Any], key: str, *, minimum: int, maximum: int, default: int | None = None
) -> int | None:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ComfyError(E_BAD_ARGS, f"{key} 必须是整数（{minimum}..{maximum}），收到 {raw!r}。")
    if raw < minimum or raw > maximum:
        raise ComfyError(E_BAD_ARGS, f"{key} 必须在 {minimum}..{maximum} 之间，收到 {raw}。")
    return raw


def _float_arg(args: dict[str, Any], key: str, *, minimum: float, maximum: float, default: float) -> float:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ComfyError(E_BAD_ARGS, f"{key} 必须是数字，收到 {raw!r}。")
    value = float(raw)
    if value < minimum or value > maximum:
        raise ComfyError(E_BAD_ARGS, f"{key} 必须在 {minimum}..{maximum} 秒之间，收到 {raw!r}。")
    return value


def _str_arg(args: dict[str, Any], key: str, *, required: bool = True) -> str:
    raw = args.get(key)
    if raw is None:
        if not required:
            return ""
        raise ComfyError(E_BAD_ARGS, f"缺少必填参数 {key}。")
    if not isinstance(raw, str):
        raise ComfyError(E_BAD_ARGS, f"{key} 必须是字符串，收到 {raw!r}。")
    return raw.strip()


def _seed_arg(args: dict[str, Any]) -> int:
    raw = args.get("seed")
    if raw is None:
        return random.randrange(0, 2**31 - 1)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ComfyError(E_BAD_ARGS, f"seed 必须是整数，收到 {raw!r}。")
    if raw < 0:
        raise ComfyError(E_BAD_ARGS, f"seed 必须 >= 0，收到 {raw}。")
    return raw


def _multiple_of_16(value: int, key: str) -> int:
    if value % 16 != 0:
        raise ComfyError(
            E_BAD_ARGS,
            f"{key}={value} 不是 16 的倍数：EmptySD3LatentImage 与 H3 都要求 16 的倍数"
            f"（例如 1344×768、1024×1024、768×1024）。",
        )
    return value


def resolve_image_path(raw: str) -> Path:
    """`image_path` -> workspace 内的绝对路径；越界/不存在都拒（不做越界申请，直接拒）。"""
    text = (raw or "").strip()
    if not text:
        raise ComfyError(E_BAD_ARGS, "image_path 不能为空：必须给出本会话工作目录内的图片路径。")
    if "\x00" in text:
        raise ComfyError(E_BAD_ARGS, "image_path 里含 NUL 字节，无法解析。")
    root = workspace_root()
    candidate = Path(text)
    target = candidate if (candidate.is_absolute() or candidate.drive) else root / candidate
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise ComfyError(E_BAD_ARGS, f"image_path 无法解析：{text!r}（{exc}）") from None
    if not resolved.is_relative_to(root):
        raise ComfyError(
            E_OUTSIDE_ROOT,
            f"image_path={text!r} 解析为 {resolved}，在会话工作目录 {root} 之外；"
            "本工具只上传工作目录内的图片（先把图放进工作目录再调用）。",
        )
    if not resolved.is_file():
        raise ComfyError(E_NOT_FOUND, f"image_path={text!r} 指向的 {resolved} 不是已存在的文件。")
    return resolved


def snap_length(want: int) -> int:
    """lengthGrid=[17,5]：合法帧数 = 17k+5；非网格值**向上取整**到网格（与插件一致）。"""
    if want <= LENGTH_GRID_OFFSET:
        return LENGTH_GRID_OFFSET
    steps = -(-(want - LENGTH_GRID_OFFSET) // LENGTH_GRID_STEP)  # ceil
    return LENGTH_GRID_OFFSET + steps * LENGTH_GRID_STEP


# -- 等待 ---------------------------------------------------------------------------


def wait_for(prompt_id: str, wait_seconds: float) -> tuple[str, Any]:
    """轮询到出结果 / 出错 / 超时。超时返回 `("running", None)` —— 调用方把 job_id 交回去。"""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        state, extra = resolve_state(prompt_id)
        if state in ("done", "error"):
            return state, extra
        if state == "unknown":
            # 刚提交时可能两边都还没影（队列很快被消费）—— 按"还在排队"继续等，
            # 到点仍未出结果就交回 job_id，由 comfy_job 去判（那里 unknown 才算失败）。
            state = "queued"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return state, None
        time.sleep(min(poll_seconds(), remaining))


def finish(prompt_id: str, state: str, extra: Any, started: float, meta: dict[str, Any]) -> dict[str, Any]:
    """一次提交的收尾：done -> 下载落盘；error -> comfy_job_failed；否则 running/queued。"""
    elapsed = round(time.monotonic() - started, 1)
    if state == "error":
        raise ComfyError(E_JOB_FAILED, f"作业 {prompt_id} 失败：{extra}")
    if state != "done":
        return {"ok": True, "job_id": prompt_id, "status": state, "waited_seconds": elapsed, **meta}
    outputs = collect_outputs(extra)
    if not outputs:
        raise ComfyError(E_JOB_FAILED, f"作业 {prompt_id} 完成了但没有产出文件（outputs 为空）。")
    return {
        "ok": True,
        "job_id": prompt_id,
        "status": "done",
        "seconds": elapsed,
        "outputs": outputs,
        **meta,
    }


# -- 工具实现 -----------------------------------------------------------------------


def do_status(root: Path, arguments: Any) -> dict[str, Any]:
    """`comfy_status`：/system_stats + /queue。不可达 -> comfy_unreachable（由 json_request 抛）。"""
    stats = system_stats()
    running, pending = queue_state()
    system = stats.get("system") if isinstance(stats.get("system"), dict) else {}
    devices = stats.get("devices") if isinstance(stats.get("devices"), list) else []
    device = devices[0] if devices and isinstance(devices[0], dict) else {}
    free = device.get("vram_free")
    payload: dict[str, Any] = {
        "ok": True,
        "reachable": True,
        "version": system.get("comfyui_version"),
        "vram_total_gb": round(device["vram_total"] / 1024**3, 1) if isinstance(device.get("vram_total"), (int, float)) else None,
        "vram_free_gb": round(free / 1024**3, 1) if isinstance(free, (int, float)) else None,
        "device": device.get("name"),
        "queue_running": len(running),
        "queue_pending": len(pending),
        "running_job_ids": running[:5],
    }
    return payload


def do_generate_image(root: Path, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    prompt = _str_arg(args, "prompt")
    if not prompt:
        raise ComfyError(E_BAD_ARGS, "prompt 不能为空。")
    negative = _str_arg(args, "negative", required=False)
    width = _multiple_of_16(
        _int_arg(args, "width", minimum=MIN_IMAGE_SIDE, maximum=MAX_IMAGE_SIDE, default=DEFAULT_IMAGE_WIDTH)
        or DEFAULT_IMAGE_WIDTH,
        "width",
    )
    height = _multiple_of_16(
        _int_arg(args, "height", minimum=MIN_IMAGE_SIDE, maximum=MAX_IMAGE_SIDE, default=DEFAULT_IMAGE_HEIGHT)
        or DEFAULT_IMAGE_HEIGHT,
        "height",
    )
    steps = _int_arg(args, "steps", minimum=1, maximum=MAX_IMAGE_STEPS, default=DEFAULT_IMAGE_STEPS) or DEFAULT_IMAGE_STEPS
    seed = _seed_arg(args)
    wait = _float_arg(
        args, "wait_seconds", minimum=0.0, maximum=MAX_WAIT_SECONDS, default=DEFAULT_WAIT_IMAGE
    )

    graph = load_workflow("zimage_t2i.json")
    _set(graph, "5", "text", prompt)
    _set(graph, "6", "text", negative)
    _set(graph, "7", "width", width)
    _set(graph, "7", "height", height)
    _set(graph, "8", "seed", seed)
    _set(graph, "8", "steps", steps)
    _set(graph, "10", "filename_prefix", f"zimage_{_timestamp()}")

    started = time.monotonic()
    prompt_id = submit(graph)
    _JOBS[prompt_id] = {
        "kind": "image",
        "width": width,
        "height": height,
        "steps": steps,
        "seed": seed,
        "at": time.time(),
    }
    trace("submitted", tool=TOOL_GENERATE_IMAGE, job_id=prompt_id, width=width, height=height, steps=steps)
    state, extra = wait_for(prompt_id, wait)
    meta = {"width": width, "height": height, "steps": steps, "seed": seed}
    return finish(prompt_id, state, extra, started, meta)


def do_generate_video(root: Path, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    kind = _str_arg(args, "kind").lower()
    if kind not in TIERS:
        raise ComfyError(E_BAD_ARGS, f'kind 必须是 "i2v" 或 "r2v"，收到 {kind!r}。')
    prompt = _str_arg(args, "prompt")
    if not prompt:
        raise ComfyError(E_BAD_ARGS, "prompt 不能为空：请写清画面内容 / 动作 / 镜头（prompt 原文交给模型）。")
    tier = (_str_arg(args, "tier", required=False) or DEFAULT_TIERS[kind]).lower()
    if tier not in TIERS[kind]:
        raise ComfyError(
            E_BAD_ARGS,
            f"{kind} 不支持 tier={tier!r}：只有 {'/'.join(TIERS[kind])}（权重必须是在服务器上真实存在的文件）。",
        )
    key = f"{kind}:{tier}"
    filename, width, height, steps = WORKFLOWS[key]
    length = _int_arg(
        args,
        "length",
        minimum=1,
        maximum=MAX_VIDEO_FRAMES,
        default=DEFAULT_VIDEO_LENGTH,
    ) or DEFAULT_VIDEO_LENGTH
    frames = snap_length(length)
    if frames > MAX_VIDEO_FRAMES:
        raise ComfyError(
            E_BAD_ARGS,
            f"length={length} 吸附到 lengthGrid[{LENGTH_GRID_STEP},{LENGTH_GRID_OFFSET}] 后是 {frames} 帧，"
            f"超过上限 {MAX_VIDEO_FRAMES}（合法的网格帧数 = {LENGTH_GRID_STEP}k+{LENGTH_GRID_OFFSET}，"
            "上限内最大 294）。",
        )
    seed = _seed_arg(args)
    wait = _float_arg(args, "wait_seconds", minimum=0.0, maximum=MAX_WAIT_SECONDS, default=DEFAULT_WAIT_VIDEO)
    source = resolve_image_path(_str_arg(args, "image_path"))

    uploaded = upload_image(source)
    graph = load_workflow(filename)
    _set(graph, "5", "prompt", prompt)
    _set(graph, "5", "length", frames)
    _set(graph, "6", "noise_seed", seed)
    _set(graph, "13", "filename_prefix", f"h3_{kind}_{tier}_{_timestamp()}")
    if kind == "i2v":
        # 首帧：LoadImage -> ImageScale(width,height) -> first_frame；尺寸写死按 tier 的分辨率。
        _set(graph, "5", "width", width)
        _set(graph, "5", "height", height)
        _set(graph, "5a", "width", width)
        _set(graph, "5a", "height", height)
        _set(graph, "5b", "image", uploaded)
    else:
        _set(graph, "5a", "image", uploaded)

    started = time.monotonic()
    prompt_id = submit(graph)
    _JOBS[prompt_id] = {
        "kind": key,
        "length": frames,
        "seed": seed,
        "at": time.time(),
    }
    trace("submitted", tool=TOOL_GENERATE_VIDEO, job_id=prompt_id, kind=key, length=frames)
    state, extra = wait_for(prompt_id, wait)
    meta = {
        "kind": kind,
        "tier": tier,
        "length": frames,
        "width": width,
        "height": height,
        "steps": steps,
        "seed": seed,
        "uploaded": uploaded,
    }
    return finish(prompt_id, state, extra, started, meta)


def do_job(root: Path, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    prompt_id = _str_arg(args, "job_id")
    if not prompt_id:
        raise ComfyError(E_BAD_ARGS, "job_id 不能为空（就是 comfy_generate_* 返回的那个 prompt_id）。")
    state, extra = resolve_state(prompt_id)
    known = _JOBS.get(prompt_id)
    payload: dict[str, Any] = {"ok": True, "job_id": prompt_id, "status": state}
    if known:
        payload["submitted"] = known.get("kind")
    if state == "done":
        payload["outputs"] = collect_outputs(extra)
    elif state == "error":
        payload["error"] = {"code": E_JOB_FAILED, "message": str(extra)}
    elif state == "unknown":
        payload["error"] = {
            "code": E_JOB_FAILED,
            "message": (
                f"{prompt_id} 既不在 /queue 也不在 /history 里：ComfyUI 可能重启过，或这个 id 不对。"
                "重新提交一次作业（comfy_generate_*）比继续轮询更快。"
            ),
        }
    return payload


def do_cancel(root: Path, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    prompt_id = _str_arg(args, "job_id")
    if not prompt_id:
        raise ComfyError(E_BAD_ARGS, "job_id 不能为空。")
    running, pending = queue_state()
    delete_sent = False
    interrupt_sent = False
    if prompt_id in pending:
        # 还在排队：`/queue` 的 delete 直接把它从队列摘掉（这一条是立即生效的）。
        try:
            json_request("POST", "/queue", payload={"delete": [prompt_id]}, timeout=STATUS_TIMEOUT)
            delete_sent = True
        except ComfyError as exc:
            trace("cancel_delete_failed", job_id=prompt_id, error=exc.message[:200])
    if prompt_id in running:
        # 正在跑：`/interrupt` 只置一个标志，**要等采样循环到下一个检查点才真的停**
        # （实测：正在加载权重时 /interrupt 回 200，队列里还会挂一会儿）。
        try:
            json_request("POST", "/interrupt", payload={"prompt_id": prompt_id}, timeout=STATUS_TIMEOUT)
            interrupt_sent = True
        except ComfyError as exc:
            trace("cancel_interrupt_failed", job_id=prompt_id, error=exc.message[:200])
    after_running, after_pending = queue_state()
    still = prompt_id in after_running or prompt_id in after_pending
    deadline = time.monotonic() + 2.0
    while still and time.monotonic() < deadline:
        time.sleep(0.4)
        after_running, after_pending = queue_state()
        still = prompt_id in after_running or prompt_id in after_pending
    payload: dict[str, Any] = {
        "ok": True,
        "job_id": prompt_id,
        "cancelled": still is False and (delete_sent or interrupt_sent),
        "still_queued": still,
        "delete_sent": delete_sent,
        "interrupt_sent": interrupt_sent,
    }
    if still:
        payload["note"] = (
            "请求已发给 ComfyUI，但它还没从队列里消失（正在加载权重时 interrupt 要等下一个采样"
            "检查点才生效）。稍后再调一次 comfy_job 看最终状态。"
        )
    elif not (delete_sent or interrupt_sent):
        payload["note"] = "这个 job_id 既不在队列里也不在 history 里：它可能早就跑完了，用 comfy_job 确认。"
    return payload


_HANDLERS = {
    TOOL_STATUS: do_status,
    TOOL_GENERATE_IMAGE: do_generate_image,
    TOOL_GENERATE_VIDEO: do_generate_video,
    TOOL_JOB: do_job,
    TOOL_CANCEL: do_cancel,
}

_TOOL_DESCRIPTION_COMMON = (
    "ComfyUI 生图 / 生视频（本会话经 mcp 网关调用，调用形状 "
    '{"action":"call","server":"comfy","name":<tool>,"arguments":{...}}）。'
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": TOOL_STATUS,
        "description": (
            _TOOL_DESCRIPTION_COMMON
            + " comfy_status 探活 + 看队列：返回 {ok, reachable, version, vram_free_gb, device,"
            " queue_running, queue_pending}。**生成前先调它**：不可达时返回 comfy_unreachable"
            "（不要接着提交，也不要假装生成了）。"
        ),
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": TOOL_GENERATE_IMAGE,
        "description": (
            _TOOL_DESCRIPTION_COMMON
            + " comfy_generate_image 文生图（Z-image Turbo，默认 1344×768、8 步，实测 ~112 秒）。"
            "参数 {prompt, negative?, width?, height?, steps?, seed?, wait_seconds?}；"
            "width/height 必须是 16 的倍数（否则 comfy_bad_args）。"
            f"wait_seconds 默认 {int(DEFAULT_WAIT_IMAGE)}：等这么久还没出结果就返回 "
            '{ok:true, job_id, status:"queued"|"running"}（还在排队就是 queued，正在跑就是 running），'
            "此时用 comfy_job 轮询（别重复提交同一个 prompt，"
            "那会白烧一张卡的时间）。产物落在本会话工作目录的 comfy_out/，"
            "返回的 outputs[].url 是 /media/<session_id>/comfy_out/<file>，可直接给用户预览。"
            "**用户没要求生成图片时不要调用**。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "正向提示词（画面内容、风格、光线）"},
                "negative": {"type": "string", "description": "负向提示词（可选，默认空）"},
                "width": {
                    "type": "integer",
                    "description": f"宽（16 的倍数，{MIN_IMAGE_SIDE}..{MAX_IMAGE_SIDE}，默认 {DEFAULT_IMAGE_WIDTH}）",
                },
                "height": {
                    "type": "integer",
                    "description": f"高（16 的倍数，{MIN_IMAGE_SIDE}..{MAX_IMAGE_SIDE}，默认 {DEFAULT_IMAGE_HEIGHT}）",
                },
                "steps": {
                    "type": "integer",
                    "description": f"采样步数（1..{MAX_IMAGE_STEPS}，默认 {DEFAULT_IMAGE_STEPS}）",
                },
                "seed": {"type": "integer", "description": "随机种子（省略 = 随机）"},
                "wait_seconds": {
                    "type": "number",
                    "description": (
                        f"最多等多少秒（0..{int(MAX_WAIT_SECONDS)}，默认 {int(DEFAULT_WAIT_IMAGE)}）；"
                        "超时返回 job_id + status=running，再用 comfy_job 取结果"
                    ),
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": TOOL_GENERATE_VIDEO,
        "description": (
            _TOOL_DESCRIPTION_COMMON
            + " comfy_generate_video 生成带音频的视频（MiniMax H3）。参数 {kind, prompt, image_path,"
            " tier?, length?, seed?, wait_seconds?}；"
            'kind="i2v"（首帧生成视频，tier 只支持 balanced；1344×768、8 步、实测 ~177 秒）或 '
            'kind="r2v"（参考图生成视频，tier=fast 默认 4 步 / tier=quality 20 步且极慢，'
            "实测 20+ 分钟）。"
            "image_path 必填：**本会话工作目录内**的图片路径（越界直接拒，code=comfy_outside_root），"
            "工具会先把它上传到 ComfyUI 再提交。"
            "length 是帧数（24fps：124 帧 ≈ 5 秒），必须落在 lengthGrid [17,5] 的网格上"
            "（合法帧数 = 17k+5；非网格值向上吸附），上限 310 帧。"
            "**prompt 就是交给模型的原文**（本工具不做 H3 分段校验）——所以 prompt 要写清画面内容、"
            "动作与镜头（主体 + 在做什么 + 镜头怎么动 + 光线/氛围）；写「一只猫」这种一句话很难出好片。"
            f"wait_seconds 默认 {int(DEFAULT_WAIT_VIDEO)}（**提交即返回 job_id，不等待**）：视频要几分钟到几十分钟，"
            "必须用 comfy_job 轮询到 status=done 再取 outputs。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["i2v", "r2v"], "description": "i2v=首帧生成视频 / r2v=参考图生成视频"},
                "prompt": {
                    "type": "string",
                    "description": "提示词原文（写清画面内容/动作/镜头；本工具不做 H3 分段校验）",
                },
                "image_path": {
                    "type": "string",
                    "description": "工作目录内的图片路径（相对工作目录，如 comfy_out/xxx.png）",
                },
                "tier": {
                    "type": "string",
                    "description": "i2v 只有 balanced；r2v 有 fast（默认）与 quality（20 步，20+ 分钟）",
                },
                "length": {
                    "type": "integer",
                    "description": (
                        f"帧数（24fps），默认 {DEFAULT_VIDEO_LENGTH}；合法 = {LENGTH_GRID_STEP}k+"
                        f"{LENGTH_GRID_OFFSET}，上限 {MAX_VIDEO_FRAMES}"
                    ),
                },
                "seed": {"type": "integer", "description": "随机种子（省略 = 随机）"},
                "wait_seconds": {
                    "type": "number",
                    "description": f"最多等多少秒（0..{int(MAX_WAIT_SECONDS)}，默认 {int(DEFAULT_WAIT_VIDEO)} = 不等）",
                },
            },
            "required": ["kind", "prompt", "image_path"],
        },
    },
    {
        "name": TOOL_JOB,
        "description": (
            _TOOL_DESCRIPTION_COMMON
            + " comfy_job 查作业：{job_id}（= comfy_generate_* 返回的 job_id / prompt_id）-> "
            '{ok, job_id, status: "queued"|"running"|"done"|"error", outputs?: [{path, url, kind}], error?}。'
            "status=done 时产物已经下载到本会话工作目录的 comfy_out/，outputs[].url 是 "
            "/media/<session_id>/comfy_out/<file>，可以直接给用户预览；"
            'status="error" 时 error.code=comfy_job_failed 且 error.message 是服务端给的原因。'
            "状态来自 ComfyUI 的 /history 与 /queue，所以隔了很久、甚至换了一台后端进程也能查。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "comfy_generate_* 返回的 job_id"}},
            "required": ["job_id"],
        },
    },
    {
        "name": TOOL_CANCEL,
        "description": (
            _TOOL_DESCRIPTION_COMMON
            + " comfy_cancel 取消作业：{job_id}。还在队列里就从 /queue 摘掉（立即生效），"
            "正在跑就 /interrupt（要等采样循环的下一个检查点才真的停，可能延迟几十秒）。"
            "返回 {ok, job_id, cancelled, still_queued, delete_sent, interrupt_sent}；"
            "cancelled=false 且 still_queued=true 表示请求已受理但服务端还没停下，稍后再 comfy_job 确认；"
            "两者都 false 表示这个 id 已经不在队列里（可能早跑完了）。"
            "**取消是不可撤销的**：只在用户明确要求时调用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "要取消的 job_id"}},
            "required": ["job_id"],
        },
    },
]


# -- MCP 管道 -----------------------------------------------------------------------


def tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    """成功和失败都是 JSON 文本；`isError` 就是 `ok` 取反（与 fs_server 同口径）。"""
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": payload.get("ok") is not True,
    }


def call_tool(name: Any, arguments: Any, root: Path | None = None) -> dict[str, Any]:
    """一次工具调用 -> MCP 结果；任何异常都收敛成结构化错误，绝不冒泡到 stdio 循环。"""
    base = root if root is not None else workspace_root()
    key = str(name)
    handler = _HANDLERS.get(key)
    if handler is None:
        names = " / ".join(sorted(_HANDLERS))
        return tool_result(ComfyError(E_BAD_ARGS, f"未知工具：{name}（本服务器提供 {names}）").payload())
    try:
        payload = handler(base, arguments)
    except ComfyError as exc:
        trace("failed", tool=name, code=exc.code, message=exc.message[:200])
        return tool_result(exc.payload())
    except Exception as exc:  # noqa: BLE001 - 解释器/网络的意外不能杀死会话
        trace("error", tool=name, error=str(exc)[:200])
        return tool_result(ComfyError(E_IO, f"{name} 内部错误：{exc}").payload())
    trace("ok", tool=name, job_id=payload.get("job_id"), status=payload.get("status"))
    return tool_result(payload)


def handle(message: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """一条请求 -> 一条响应信封（通知不回包，返回 None）。"""
    method = message.get("method")
    message_id = message.get("id")
    if method is None:
        return None
    if message_id is None:
        return None
    if method == "initialize":
        result: Any = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        result = call_tool(params.get("name"), params.get("arguments"), root)
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _reconfigure_streams() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def serve(stdin: Any = None, stdout: Any = None, root: Path | None = None) -> int:
    source = stdin if stdin is not None else sys.stdin
    sink = stdout if stdout is not None else sys.stdout
    base = root if root is not None else workspace_root()
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        try:
            reply = handle(message, base)
        except Exception as exc:  # noqa: BLE001 - 一次调用永远不能杀死会话
            message_id = message.get("id")
            reply = (
                None
                if message_id is None
                else {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "error": {"code": -32603, "message": f"internal error: {exc}"},
                }
            )
        if reply is None:
            continue
        try:
            sink.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sink.flush()
        except Exception:
            return 1
    return 0


def main() -> int:
    _reconfigure_streams()
    trace(
        "start",
        cwd=os.getcwd(),
        base=base_url(),
        has_key=bool(api_key()),
        session=session_id(),
        out_root=str(out_root()),
        workspace=str(workspace_root()),
    )
    try:
        code = serve()
    except KeyboardInterrupt:
        code = 0
    finally:
        trace("exit", code=code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
