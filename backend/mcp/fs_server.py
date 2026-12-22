#!/usr/bin/env python3
"""工作区内写工具（契约 v1.8.3 §3.9「工作权限」）：`fs_write` / `fs_edit`。

为什么不用 SDK 自带的 `write`/`edit`：实测（2026-12，docs/plan-subagents.md §0.17）SDK 对
`write`/`edit`/`read` **完全不做 cwd 约束**——写到 `%TEMP%`、改 `%TEMP%` 下的文件全部成功且零报错。
所以"工作区内修改"必须由我们自己的进程实现路径约束，`permission=write` 时只挂这个 server。

路径规则（**这是本文件的全部价值**，逐条有测试）：

1. 根 = `FS_WRITE_ROOT`（后端渲染 `.mcp.json` 时注入，值 = **本会话的工作目录**，即 workspace；
   docs/plan-ui.md §7.5.2）；没注入时按本文件位置反推 `backend/mcp/fs_server.py` → `parents[2]`，
   即仓库根。两条路都不依赖 cwd。
2. 先 `root.resolve()`，再 `(root / path).resolve()`，最后必须 `is_relative_to(root)`。
   `resolve()` 会跟随符号链接/Windows junction，所以"根内软链指向根外"和 `..` 逃逸在
   同一步里就被解出来，然后被同一条判定拒绝。
2b. **越界不再直接拒**（docs/plan-ui.md §7.5.3）：先问后端"这个会话已经批准过哪些根外路径"
   （`GET /internal/grants`），命中就放行；没命中就经 `POST /internal/questions` 弹一张提问卡
   请用户当场批准（`允许 / 拒绝`，带 `grant` 块，用户答「允许」后由后端记进本会话）。答「拒绝」、
   超时、或没有 `MCP_ASK_BACKEND_URL`（没有确认通道）→ 仍然是 `fs_outside_root`，message 写明
   "未获授权"。**写操作只有 permission=write/full 才会走到这里**：read 档根本不挂这个 server
   （见 app/modes.py），所以只读档天然没有落盘能力，也不需要在这里判档位。
3. 写盘用 `.part` + `os.replace` 原子替换：模型只可能看到旧内容或新内容，不会读到半个文件。
   `fs_write` 的父目录不存在时**自动建目录**（返回体里的 `created` 只描述目标文件）。
4. `fs_edit` 的匹配**对换行符宽容**：查找前把文件内容与 oldText/newText 都归一成 `\\n`，
   写回时按文件原有的主换行风格还原（细则见 `do_edit` 的 docstring）。

错误口径与 `search_server.py` 一致：**所有**失败都是 `isError:true` + JSON 文本
`{"ok":false,"error":{"code":…,"message":…}}`，绝不用一行裸字符串糊过去——模型要靠 code 判断
是"路径越界"（改路径重试）还是"参数错"（改参数重试）。

纯标准库；stdio 一行一条 JSON-RPC，任何异常都不许杀死会话。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "fs", "version": "1.0.0"}

WRITE_ROOT_ENV = "FS_WRITE_ROOT"
# 单次写入上限：超过就结构化报错，**绝不静默截断**（截断等于悄悄改坏用户的文件）。
MAX_CONTENT_BYTES = 1024 * 1024

FS_WRITE = "fs_write"
FS_EDIT = "fs_edit"

# 越界申请的通道（与 shell_server 的确认、ask_server 的提问是同一条 `POST /internal/questions`）。
# `MCP_ASK_BACKEND_URL` 由生成 `.mcp.json` 的人钉死：没配 = 没有确认通道 = 越界一律拒绝
# （fail closed，不是"配忘了就默认放行"）。
ASK_BACKEND_ENV = "MCP_ASK_BACKEND_URL"
ASK_HTTP_TIMEOUT_ENV = "FS_ASK_HTTP_TIMEOUT_SECONDS"
DEFAULT_ASK_TIMEOUT_SECONDS = 540.0
ASK_HEADER = "访问工作目录外的路径？"
ALLOW_LABEL = "允许"
DENY_LABEL = "拒绝"
GRANT_KIND = "outside_path"

# 错误码 -> 模型的下一步动作。fs_outside_root 是路径错，fs_bad_args 是参数错，其余是状态错。
E_INVALID_PATH = "fs_invalid_path"
E_OUTSIDE_ROOT = "fs_outside_root"
E_IS_DIRECTORY = "fs_is_directory"
E_TOO_LARGE = "fs_too_large"
E_EXISTS = "fs_exists"
E_NOT_FOUND = "fs_not_found"
E_NO_MATCH = "fs_no_match"
E_BAD_ARGS = "fs_bad_args"
E_IO = "fs_io_error"

_TOOL_DESCRIPTION = (
    "在本会话的**工作目录**之内写入或修改文件（工作目录默认是仓库根，创建会话时选定）。"
    "路径越界（绝对路径指向工作目录外、含 `..` 逃逸、符号链接指向工作目录外）不会直接落盘："
    "会先请用户当场批准（用户答「允许」后本会话内记住这个路径）。用户拒绝、超时或没有确认通道时"
    "返回 fs_outside_root 且什么都没写 —— 被拒之后不要换写法重试。"
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": FS_WRITE,
        "description": (
            _TOOL_DESCRIPTION
            + " fs_write 写整个文件（新建或覆盖）；**父目录不存在会自动建目录**。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相对工作目录（默认仓库根）的路径，例如 scripts/foo.py；也可给工作目录内的绝对路径",
                },
                "content": {
                    "type": "string",
                    "description": f"完整的文件内容（UTF-8），单次上限 {MAX_CONTENT_BYTES} 字节",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "文件已存在时是否覆盖，默认 true；给 false 且已存在则返回 fs_exists",
                },
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": FS_EDIT,
        "description": (
            _TOOL_DESCRIPTION
            + " fs_edit 按 oldText/newText 精确替换（编辑已有文件）。"
            "匹配前会按 CRLF/LF 归一，写回时保持文件原有的换行风格，所以 oldText 用 `\\n` 写也能匹配 CRLF 文件。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对工作目录（默认仓库根）的路径"},
                "edits": {
                    "type": "array",
                    "description": "按顺序执行的替换；每条的 oldText 必须在（执行到该条时的）文件里存在",
                    "items": {
                        "type": "object",
                        "properties": {
                            "oldText": {"type": "string", "description": "要被替换的原文（不能为空）"},
                            "newText": {"type": "string", "description": "替换成的文本，可为空串"},
                        },
                        "required": ["oldText", "newText"],
                    },
                },
            },
            "required": ["path", "edits"],
        },
    },
]


class FsError(Exception):
    """一次工具调用的可预期失败：code + 人/模型能读懂的 message（不是异常栈）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def payload(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message}}


def trace(event: str, **fields: Any) -> None:
    """可选的 JSONL 追踪（FS_DEBUG_LOG=<path>）；永不抛异常，永不打断 MCP 会话。"""
    path = os.getenv("FS_DEBUG_LOG")
    if not path:
        return
    record = {"ts": round(time.time(), 3), "pid": os.getpid(), "event": event, **fields}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def default_root() -> Path:
    """`backend/mcp/fs_server.py` -> parents[2] = 仓库根（不依赖 cwd，后端从哪儿起都一样）。"""
    return Path(__file__).resolve().parents[2]


def write_root() -> Path:
    """写入根：`FS_WRITE_ROOT`（后端注入的仓库根）优先，缺省按脚本位置反推。"""
    raw = (os.getenv(WRITE_ROOT_ENV) or "").strip()
    return Path(raw).resolve() if raw else default_root().resolve()


def _outside(root: Path, resolved: Path) -> bool:
    try:
        return not resolved.is_relative_to(root)
    except ValueError:  # pragma: no cover - is_relative_to 不抛 ValueError，防御性保留
        return True


# -- 越界申请（docs/plan-ui.md §7.5.3） ------------------------------------------------
# 这一版只有**我们自己的工具**受工作目录约束（fs_write / fs_edit / shell_run）。SDK 自带的
# read / ls / grep / find 不受 workspace 限制，也不由本进程控制 —— 见 docs/plan-subagents.md §0.20。

def ask_backend() -> str:
    """越界申请的后端根 URL；没配 = 没有通道（越界直接拒，fail closed）。"""
    return (os.getenv(ASK_BACKEND_ENV) or "").strip().rstrip("/")


def _ask_http_timeout() -> float:
    """一次申请的最长等待：后端问题 TTL（默认 300s）< 这里 540s < `.mcp.json` 的 600s。"""
    raw = (os.getenv(ASK_HTTP_TIMEOUT_ENV) or "").strip()
    try:
        return float(raw) if raw else DEFAULT_ASK_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_ASK_TIMEOUT_SECONDS


def _json_or_text(body: bytes) -> Any:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"detail": text[:400]}


def _urlopen(request: urllib.request.Request, timeout: float) -> tuple[int, Any]:
    """一次 HTTP 往返 -> (status, body)。连不上也是 (0, {})：调用方只看"有没有拿到允许"。"""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), _json_or_text(response.read())
    except urllib.error.HTTPError as exc:  # 403/409/422 也带 JSON body
        try:
            return int(exc.code), _json_or_text(exc.read())
        except Exception:
            return int(exc.code), {}
    except Exception as exc:  # noqa: BLE001 - 通道不可用只意味着"没有授权"
        trace("ask_unavailable", error=str(exc)[:200])
        return 0, {}


def granted_paths() -> list[str]:
    """本会话已被批准的根外路径（`GET /internal/grants`）；拿不到就是空表（= 没有授权）。"""
    base = ask_backend()
    if not base:
        return []
    request = urllib.request.Request(
        base + "/internal/grants", headers={"Accept": "application/json"}, method="GET"
    )
    status, body = _urlopen(request, timeout=min(30.0, _ask_http_timeout()))
    if status != 200 or not isinstance(body, dict):
        return []
    grants = body.get("grants")
    return [str(item) for item in grants] if isinstance(grants, (list, tuple)) else []


def _covered_by_grant(resolved: Path) -> str | None:
    """`resolved` 落在某个已批准路径之下吗？返回命中的那条（供日志），没命中是 None。"""
    for granted in granted_paths():
        try:
            if resolved == Path(granted) or resolved.is_relative_to(granted):
                return granted
        except (OSError, ValueError):
            continue
    return None


def _answered_allow(body: Any) -> bool:
    """只有**明确答了「允许」**才算批准；超时/拒绝/别的答案一律不是。"""
    if not isinstance(body, dict) or body.get("status") != "answered":
        return False
    answer = body.get("answer")
    if not isinstance(answer, dict):
        return False
    labels = answer.get("labels")
    if isinstance(labels, (list, tuple)):
        return any(str(item).strip() == ALLOW_LABEL for item in labels)
    return False


def request_outside_access(action: str, text: str, resolved: Path, root: Path) -> bool:
    """弹一张提问卡请用户批准访问 `resolved`（本会话记住由后端在收到答案时落账）。

    返回 True 仅当用户点了「允许」。任何异常、任何别的答案、没有后端 URL —— 全部 False：
    这个函数的唯一失败方向是"不写"。
    """
    base = ask_backend()
    if not base:
        trace("grant_unavailable", reason="no_backend_url", path=str(resolved))
        return False
    payload = {
        "header": ASK_HEADER,
        "question": (
            f"{action}工作目录之外的路径：{resolved}（本会话的工作目录是 {root}）。"
            f"请求来自工具参数 path={text!r}。允许后本会话内记住这个路径。"
        ),
        "options": [{"label": ALLOW_LABEL}, {"label": DENY_LABEL}],
        "multi_select": False,
        "allow_custom": False,
        # 授权粒度 = 被请求的那个路径本身（最小权限）：同一个目标再写一次直接放行，
        # 换一个目标要再问一次。
        "grant": {"kind": GRANT_KIND, "path": str(resolved)},
    }
    request = urllib.request.Request(
        base + "/internal/questions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    trace("grant_ask", path=str(resolved), action=action)
    status, body = _urlopen(request, timeout=_ask_http_timeout())
    allowed = _answered_allow(body)
    trace(
        "grant_answer",
        status=status,
        allowed=allowed,
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    return allowed


def resolve_target(root: Path, raw: Any, action: str = "写入") -> Path:
    """请求里的 path -> 绝对路径；越界先申请授权，未获授权才抛 FsError（写盘一步都还没发生）。

    三种越界在这里汇成同一个出口，因为它们本来就是同一件事：
    绝对路径指向根外 / 含 `..` / 根内符号链接指向根外 —— `resolve()` 之后都只是"不在根内"。

    越界的处理顺序（docs/plan-ui.md §7.5.3）：
    1. `GET /internal/grants` 里已有覆盖它的授权 -> 直接放行；
    2. 否则 `POST /internal/questions` 问用户（允许/拒绝），答「允许」-> 放行（后端同时把这条
       授权记进本会话，下次同类访问走第 1 条）；
    3. 拒绝 / 超时 / 没有确认通道 -> `fs_outside_root`，message 写明**未获授权**。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise FsError(E_INVALID_PATH, "path 不能为空：必须给出工作目录内的路径。")
    text = raw.strip()
    if "\x00" in text:
        raise FsError(E_INVALID_PATH, "path 里含 NUL 字节，无法解析。")
    candidate = Path(text)
    target = candidate if (candidate.is_absolute() or candidate.drive) else root / candidate
    try:
        resolved = target.resolve()
    except OSError as exc:  # 极少数：路径里有非法字符/权限问题导致无法解析
        raise FsError(E_INVALID_PATH, f"path 无法解析：{text!r}（{exc}）") from None
    if _outside(root, resolved):
        granted = _covered_by_grant(resolved)
        if granted is None and not request_outside_access(action, text, resolved, root):
            raise FsError(
                E_OUTSIDE_ROOT,
                f"未获授权：{text!r} 解析为 {resolved}，在工作目录 {root} 之外，"
                "而用户没有批准这次越界访问（拒绝、超时或没有确认通道）。"
                "不要换写法重试同一条；请如实告诉用户这个路径需要他批准。",
            )
        trace("grant_used", path=str(resolved), granted=granted or str(resolved))
    if resolved == root:
        raise FsError(E_IS_DIRECTORY, f"{text!r} 指向工作目录本身，不能当作文件写入。")
    return resolved


def _display(root: Path, target: Path) -> str:
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return str(target)


def _guard_not_a_directory(target: Path, shown: str) -> None:
    if target.is_dir():
        raise FsError(E_IS_DIRECTORY, f"{shown} 是目录，不是文件；本工具不写目录。")


def atomic_write(target: Path, data: bytes) -> None:
    """同目录 `.part` + `os.replace`：读者永远看不到半截文件。"""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise FsError(E_IO, f"无法创建上级目录 {target.parent}：{exc}") from None
    part = target.with_name(f"{target.name}.{os.getpid()}.part")
    try:
        with open(part, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, target)
    except OSError as exc:
        try:
            part.unlink()
        except OSError:
            pass
        raise FsError(E_IO, f"写入 {target} 失败：{exc}") from None


def do_write(root: Path, arguments: Any) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    content = args.get("content")
    if not isinstance(content, str):
        raise FsError(E_BAD_ARGS, "fs_write 缺少必填参数 content（必须是字符串）。")
    payload_bytes = content.encode("utf-8")
    if len(payload_bytes) > MAX_CONTENT_BYTES:
        raise FsError(
            E_TOO_LARGE,
            f"content 有 {len(payload_bytes)} 字节，超过单次上限 {MAX_CONTENT_BYTES} 字节；"
            "没有写入任何内容（不会截断）。请拆成多次写入或用 fs_edit 局部修改。",
        )
    overwrite = args.get("overwrite", True)
    if not isinstance(overwrite, bool):
        raise FsError(E_BAD_ARGS, "overwrite 必须是布尔值。")

    target = resolve_target(root, args.get("path"), action="写入")
    shown = _display(root, target)
    _guard_not_a_directory(target, shown)
    exists = target.exists()
    if exists and not overwrite:
        raise FsError(E_EXISTS, f"{shown} 已存在，且本次 overwrite=false；没有覆盖它。")

    atomic_write(target, payload_bytes)
    return {"ok": True, "path": shown, "bytes": len(payload_bytes), "created": not exists, "root": str(root)}


def _normalize_edits(raw: Any) -> list[tuple[str, str]]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise FsError(E_BAD_ARGS, "fs_edit 需要非空的 edits 数组，每条形如 {oldText, newText}。")
    edits: list[tuple[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise FsError(E_BAD_ARGS, f"edits[{index}] 不是对象。")
        old = item.get("oldText")
        new = item.get("newText")
        if not isinstance(old, str) or not old:
            raise FsError(E_BAD_ARGS, f"edits[{index}].oldText 必须是非空字符串。")
        if not isinstance(new, str):
            raise FsError(E_BAD_ARGS, f"edits[{index}].newText 必须是字符串（可以是空串）。")
        edits.append((old, new))
    return edits


def _newline_split(text: str) -> tuple[str, str]:
    """把文件内容拆成「归一成 `\\n` 的文本」+「该文件的主换行风格」。

    主风格 = CRLF 数 **严格多于** 裸 LF 数才算 CRLF，否则算 LF（打平时按 LF）。
    只认 `\\r\\n`：孤立的 `\\r`（老 Mac 换行）原样保留，不参与归一——它在本仓库里不存在，
    而为它做归一反而会把真正的 `\\r` 字符吃掉。
    """
    crlf = text.count("\r\n")
    bare_lf = text.count("\n") - crlf
    style = "crlf" if crlf > bare_lf else "lf"
    return text.replace("\r\n", "\n"), style


def _newline_join(text: str, style: str) -> str:
    return text.replace("\n", "\r\n") if style == "crlf" else text


def do_edit(root: Path, arguments: Any) -> dict[str, Any]:
    """按 oldText/newText 精确替换，**换行符宽容**。

    为什么宽容：Windows 上文件常是 CRLF，而模型写 `\\n`。字节级精确匹配会变成
    "看起来一字不差却 no_match" 的高频坑，模型还理解不了为什么。

    规则（实现就这三步，别过度设计）：

    1. 查找阶段：文件内容与每一条 `oldText`/`newText` 都先归一成 `\\n` 再匹配；
    2. 写回阶段：按**文件原有的主换行风格**还原（CRLF 为主 → 结果转回 CRLF；否则保持 LF）；
    3. 混合换行文件（同一文件里既有 CRLF 又有裸 LF）：归一后按主风格**统一**回写——
       也就是说未被编辑的行也可能被换成主风格。选"统一"而不是"逐行沿用原风格"，
       是因为后者要在编辑后重新对齐逐行风格，错位一次就把整个文件的换行搞乱；
       统一到主风格至少是幂等且可预测的。
    """
    args = arguments if isinstance(arguments, dict) else {}
    edits = _normalize_edits(args.get("edits"))
    target = resolve_target(root, args.get("path"), action="编辑")
    shown = _display(root, target)
    _guard_not_a_directory(target, shown)
    if not target.exists():
        raise FsError(E_NOT_FOUND, f"{shown} 不存在，fs_edit 只能改已有文件（新建请用 fs_write）。")
    try:
        original = target.read_bytes()
    except OSError as exc:
        raise FsError(E_IO, f"读取 {shown} 失败：{exc}") from None
    try:
        text, style = _newline_split(original.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise FsError(E_IO, f"{shown} 不是 UTF-8 文本（{exc}），本工具只改文本文件。") from None

    applied: list[dict[str, Any]] = []
    for index, (old, new) in enumerate(edits):
        old_norm, new_norm = _newline_split(old)[0], _newline_split(new)[0]
        occurrences = text.count(old_norm)
        if occurrences == 0:
            raise FsError(
                E_NO_MATCH,
                f"edits[{index}].oldText 在 {shown} 里找不到（已按 CRLF/LF 归一后仍找不到；"
                "请确认 oldText 与文件内容逐字一致——除换行符以外，含缩进与空格）；文件没有被修改。",
            )
        text = text.replace(old_norm, new_norm, 1)
        applied.append({"index": index, "occurrences": occurrences})

    data = _newline_join(text, style).encode("utf-8")
    atomic_write(target, data)
    return {"ok": True, "path": shown, "bytes": len(data), "edits": applied, "root": str(root)}


_HANDLERS = {FS_WRITE: do_write, FS_EDIT: do_edit}


def tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    """成功和失败都是 JSON 文本；`isError` 就是 `ok` 取反（与 search_server 同口径）。"""
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "isError": payload.get("ok") is not True,
    }


def call_tool(name: Any, arguments: Any, root: Path | None = None) -> dict[str, Any]:
    """一次工具调用 -> MCP 结果；任何异常都收敛成结构化错误，绝不冒泡到 stdio 循环。"""
    base = root if root is not None else write_root()
    handler = _HANDLERS.get(str(name))
    if handler is None:
        return tool_result(
            FsError(E_BAD_ARGS, f"未知工具：{name}（本服务器只提供 {FS_WRITE} / {FS_EDIT}）").payload()
        )
    try:
        payload = handler(base, arguments)
    except FsError as exc:
        trace("denied", tool=name, code=exc.code, message=exc.message[:200])
        return tool_result(exc.payload())
    except Exception as exc:  # noqa: BLE001 - 解释器/文件系统的意外不能杀死会话
        trace("failed", tool=name, error=str(exc)[:200])
        return tool_result(FsError(E_IO, f"{name} 内部错误：{exc}").payload())
    trace("ok", tool=name, path=payload.get("path"), bytes=payload.get("bytes"))
    return tool_result(payload)


def handle(message: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    """一条请求 -> 一条响应信封（通知不回包，返回 None）。"""
    method = message.get("method")
    message_id = message.get("id")
    trace("recv", method=method, id=message_id)
    if method is None:
        return None
    if message_id is None:  # notifications/initialized 等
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
    base = root if root is not None else write_root()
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
        argv=sys.argv,
        root=str(write_root()),
        root_env=os.getenv(WRITE_ROOT_ENV),
        max_bytes=MAX_CONTENT_BYTES,
        debug_log=os.getenv("FS_DEBUG_LOG"),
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
