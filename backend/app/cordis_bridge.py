"""Cordis 插件桥：同一层抽象背后的两种传输实现（契约 §3.6，A+C 方案）。

平台事实决定了这个模块的形状：

* 生产 Linux 用 `pycordis`（PyPI 1.0.1）——它的 `_bridge.py` 用 `os.pipe() + pass_fds`，
  是 POSIX 专有 API，在 Windows 上直接 `AssertionError: pass_fds not supported on Windows`；
* 本机/Windows 用我们自己的 Node sidecar（NDJSON over stdio，实测往返 0.224 ms/次）。

**换实现只换传输层**：上面的调用方只看到 `start/close/call/stats`。

异步约束（契约 §3.6 硬性）：跨运行时调用是**同步阻塞**的（pycordis 文档原文 "Every
cross-runtime call blocks"；sidecar 的 read/write 同样是阻塞 IO），因此 `call()` 是唯一入口，
并且总是把阻塞体丢进 `asyncio.to_thread`——事件循环永远不会是那个在等管道的人。

白名单制（契约 §3.6 硬性第 4 条）：只有 `PLUGIN_ALLOWLIST` 里的只读插件会被放行；涉及写权限、
删除、起进程的插件一律不注册，与它下面接的是哪个运行时无关。

`search` 是唯一的联网插件，"只读"的口径写在这里：一次 outbound GET、无凭据、无写入、无子进程，
结果由归一化层裁剪。它不是"能上网就什么都能做"的开口——白名单仍只认这两个名字。

**插件返回体一律原样透传（P1 起是硬要求）**：`_as_text` 对结构体只做一次 `json.dumps`，不裁剪、
不挑选字段、不改写 ok/error。search 插件现在返回多引擎聚合体
`{ok, engines, results[], skipped[], attempts[], latency_ms}`，其中 `skipped` 正好是"哪个引擎没成、
为什么"的证据——桥这一层如果把字段吃掉，模型看到的就是一个"凭空出现的结果列表"，
而它真正需要的是"这两个来源被不同索引都命中了 / 那个引擎超时了"这种可判定的信息。
裁剪只发生在 provider → 模型那一侧（app/tools/search/normalize.py），不在这里。

同样地，`call()` 已经是 async 且内部用 `asyncio.to_thread` 包住阻塞 IO，调用方**不要再套一层**
`to_thread`/`run_in_executor`（多套一层只是多一次线程切换，还会让超时归属变得说不清）。
"""

from __future__ import annotations

import asyncio
import collections
import importlib
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

log = logging.getLogger("app.cordis")

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = BACKEND_DIR.parent
SIDECAR_SCRIPT = BACKEND_DIR / "cordis" / "sidecar.mjs"

# 只读白名单。新增插件必须先在这里登记；不在这里的一切都在到达任何运行时之前被拒绝。
PLUGIN_ALLOWLIST: tuple[str, ...] = ("system_info", "search")

BACKEND_SIDECAR = "sidecar"
BACKEND_PYCORDIS = "pycordis"


class CordisError(RuntimeError):
    """调用失败——调用方必须把它当工具错误看（MCP isError），不能让它炸掉 SSE 循环。"""


class CordisToolNotAllowed(CordisError):
    """插件不在白名单里。"""


class CordisUnavailable(CordisError):
    """桥起不来（例如 Windows 上的 pycordis）。后端必须照常运行，只是 `/health` 报 enabled=false。"""


def _as_text(value: Any) -> str:
    """把插件返回值压成契约要求的字符串（文本原样，结构体转 JSON，且**只转这一次**）。

    不做字段挑选：search 插件的聚合体里 `skipped`/`engines`/`cross_engine_hits` 是"多源核查"
    能不能被模型用上的关键证据，桥这一层不许替它裁剪。
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


class CordisBridge(ABC):
    """传输层接口：`start/close` 管生命周期，`call` 是唯一的调用口，`stats` 供验收取证。"""

    backend_name: str = ""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = float(timeout)
        self.calls = 0
        self.failures = 0
        self._closed = False

    async def start(self) -> None:
        if self._closed:
            raise CordisError("桥已关闭，不能重新 start")
        await asyncio.to_thread(self._start_blocking)

    async def close(self) -> None:
        self._closed = True
        await asyncio.to_thread(self._close_blocking)

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> str:
        """白名单检查 -> 计数 -> 在工作线程里做阻塞调用。"""
        name = (tool or "").strip()
        if name not in PLUGIN_ALLOWLIST:
            self.failures += 1
            raise CordisToolNotAllowed(
                f"plugin 未注册：{name or '(空)'}（白名单：{', '.join(PLUGIN_ALLOWLIST)}）"
            )
        if self._closed:
            self.failures += 1
            raise CordisError("cordis 桥已关闭（CORDIS_ENABLED=0 或后端正在退出）")
        self.calls += 1
        try:
            return await asyncio.to_thread(self._call_blocking, name, arguments)
        except CordisError:
            self.failures += 1
            raise
        except Exception as exc:  # noqa: BLE001 - 任何异常都转成工具错误，绝不外抛成 500
            self.failures += 1
            raise CordisError(f"cordis 调用失败：{exc}") from exc

    def stats(self) -> dict[str, Any]:
        return {"calls": int(self.calls), "failures": int(self.failures), "backend": self.backend_name}

    @abstractmethod
    def _start_blocking(self) -> None:
        """在工作线程里启动传输层。"""

    @abstractmethod
    def _close_blocking(self) -> None:
        """在工作线程里关闭传输层。"""

    @abstractmethod
    def _call_blocking(self, tool: str, arguments: dict[str, Any] | None) -> str:
        """在工作线程里完成一次同步阻塞调用。"""


class SidecarBridge(CordisBridge):
    """默认后端：自研 Node sidecar，NDJSON over stdio，Windows/Linux 都能跑。

    README 之外的约定：
    * 一次一个调用（`_io_lock`），因为管道是单进单出；
    * stdout 由一条后台线程搬进队列，调用方用 `queue.get(timeout=...)` 拿应答——
      这样超时能真的超时，而不是把一个线程永久卡在 `readline()` 上；
    * stderr 也由后台线程抽干（否则管道写满会把 sidecar 顶住），失败时用于报错。
    """

    backend_name = BACKEND_SIDECAR

    def __init__(
        self,
        timeout: float = 10.0,
        node: str | None = None,
        script: Path | str | None = None,
    ) -> None:
        super().__init__(timeout)
        self._node = node or os.getenv("CORDIS_NODE") or ""
        self._script = Path(script) if script is not None else SIDECAR_SCRIPT
        self._proc: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: collections.deque[str] = collections.deque(maxlen=40)
        self._io_lock = threading.Lock()
        self._seq = 0

    # -- 生命周期 ---------------------------------------------------------

    def _start_blocking(self) -> None:
        with self._io_lock:
            self._ensure_process()

    def _close_blocking(self) -> None:
        with self._io_lock:
            proc, self._proc = self._proc, None
            if proc is None:
                return
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()  # sidecar 侧 stdin EOF -> process.exit(0)
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            log.info("cordis sidecar stopped pid=%s code=%s", proc.pid, proc.returncode)

    def _ensure_process(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        node = self._node or shutil.which("node") or ""
        if not node:
            raise CordisUnavailable(
                "找不到 node：sidecar 后端需要 Node.js（用 CORDIS_NODE 指定绝对路径）"
            )
        if not self._script.is_file():
            raise CordisUnavailable(f"sidecar 脚本不存在：{self._script}")
        try:
            proc = subprocess.Popen(
                [node, str(self._script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                cwd=str(ROOT_DIR),
            )
        except OSError as exc:
            raise CordisUnavailable(f"sidecar 启动失败：{exc}") from exc
        lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(
            target=_drain_lines, args=(proc.stdout, lines), name="cordis-sidecar-out", daemon=True
        ).start()
        threading.Thread(
            target=_drain_stderr, args=(proc.stderr, self._stderr), name="cordis-sidecar-err", daemon=True
        ).start()
        self._lines = lines
        self._proc = proc
        log.info("cordis sidecar started pid=%s node=%s script=%s", proc.pid, node, self._script)

    # -- 一次调用 ---------------------------------------------------------

    def _call_blocking(self, tool: str, arguments: dict[str, Any] | None) -> str:
        with self._io_lock:
            self._ensure_process()
            proc = self._proc
            if proc is None or proc.stdin is None:
                raise CordisError("sidecar 没有可用的 stdin")
            self._seq += 1
            request_id = self._seq
            payload = {"id": request_id, "tool": tool, "arguments": arguments or {}}
            try:
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                self._kill("write-failed")
                raise CordisError(f"sidecar 写入失败：{exc}") from exc
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._kill("timeout")
                    raise CordisError(f"sidecar 在 {self.timeout:.1f}s 内没有响应，已重启 sidecar")
                try:
                    line = self._lines.get(timeout=remaining)
                except queue.Empty:
                    self._kill("timeout")
                    raise CordisError(
                        f"sidecar 在 {self.timeout:.1f}s 内没有响应，已重启 sidecar"
                    ) from None
                if line is None:
                    code = proc.poll()
                    self._kill("eof")
                    raise CordisError(f"sidecar 已退出（exit={code}）：{self._stderr_tail()}")
                text = line.strip()
                if not text:
                    continue
                try:
                    reply = json.loads(text)
                except json.JSONDecodeError:
                    continue  # 不是协议输出就忽略，绝不因此打断一次调用
                if not isinstance(reply, dict) or reply.get("id") != request_id:
                    continue
                if reply.get("ok"):
                    return _as_text(reply.get("result"))
                raise CordisError(str(reply.get("error") or "插件执行失败"))

    def _kill(self, reason: str) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:  # noqa: BLE001 - 收尾失败不影响错误上抛
            pass
        log.warning("cordis sidecar killed (%s)", reason)

    def _stderr_tail(self) -> str:
        return " | ".join(list(self._stderr)[-4:])[-400:] or "(no stderr)"


def _drain_lines(stream: Any, sink: "queue.Queue[str | None]") -> None:
    """把 sidecar 的 stdout 搬进队列；EOF 处投一个 None 作为哨兵。"""
    try:
        for line in stream:
            sink.put(line)
    except (OSError, ValueError):
        pass
    finally:
        sink.put(None)


def _drain_stderr(stream: Any, sink: "collections.deque[str]") -> None:
    try:
        for line in stream:
            text = line.strip()
            if text:
                sink.append(text)
    except (OSError, ValueError):
        pass


class PycordisBridge(CordisBridge):
    """生产 Linux 后端：`pycordis`（可选依赖，缺了就报清楚，绝不让整个后端崩）。

    本沙箱/Windows 上 `pycordis` 起不来（pass_fds），所以这里只保证两件事：
    1. import 或连接失败 -> `CordisUnavailable`（`/health` 于是 `enabled=false, backend=null`）；
    2. 连接成功后，调用仍然在工作线程里阻塞执行。
    """

    backend_name = BACKEND_PYCORDIS

    def __init__(self, timeout: float = 10.0, module_name: str = "pycordis") -> None:
        super().__init__(timeout)
        self._module_name = module_name
        self._client: Any = None
        self._invoke: Any = None
        self._io_lock = threading.Lock()

    def _start_blocking(self) -> None:
        try:
            module = importlib.import_module(self._module_name)
        except Exception as exc:  # noqa: BLE001 - ImportError / 任何平台兼容性炸裂
            raise CordisUnavailable(
                f"pycordis 不可用（import 失败）：{exc}。"
                "Windows 上请用 CORDIS_BACKEND=sidecar；Linux 上请先安装 pycordis-sdk"
            ) from exc
        factory = getattr(module, "connect", None) or getattr(module, "Client", None)
        if factory is None:
            raise CordisUnavailable(
                f"{self._module_name} 没有 connect/Client 入口（版本 {getattr(module, '__version__', '?')}）"
            )
        try:
            try:
                client = factory(plugins=list(PLUGIN_ALLOWLIST))
            except TypeError:
                client = factory()
        except Exception as exc:  # noqa: BLE001 - 典型就是 Windows 上的 pass_fds
            raise CordisUnavailable(f"pycordis 连接失败：{exc}") from exc
        invoke = None
        for attribute in ("call_tool", "call", "invoke"):
            candidate = getattr(client, attribute, None)
            if callable(candidate):
                invoke = candidate
                break
        if invoke is None:
            raise CordisUnavailable("pycordis 客户端没有 call_tool/call/invoke，无法调用插件")
        self._client = client
        self._invoke = invoke
        log.info("cordis pycordis bridge ready plugins=%s", list(PLUGIN_ALLOWLIST))

    def _close_blocking(self) -> None:
        with self._io_lock:
            client, self._client = self._client, None
            self._invoke = None
        closer = getattr(client, "close", None) if client is not None else None
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001 - 关闭失败不该影响退出
                log.debug("pycordis close failed", exc_info=True)

    def _call_blocking(self, tool: str, arguments: dict[str, Any] | None) -> str:
        with self._io_lock:
            invoke = self._invoke
        if invoke is None:
            raise CordisError("pycordis 桥未就绪")
        return _as_text(invoke(tool, arguments or {}))


def create_bridge(*, backend: str, timeout: float = 10.0) -> CordisBridge:
    """按开关构造传输层；未知名字也只是一个 CordisUnavailable，不是启动失败。"""
    name = (backend or BACKEND_SIDECAR).strip().lower()
    if name == BACKEND_SIDECAR:
        return SidecarBridge(timeout=timeout)
    if name == BACKEND_PYCORDIS:
        return PycordisBridge(timeout=timeout)
    raise CordisUnavailable(f"未知 CORDIS_BACKEND={backend!r}（可选 {BACKEND_SIDECAR} / {BACKEND_PYCORDIS}）")
