"""端到端证明契约 3.6（Cordis 插件桥，A+C 方案）：真模型 + 真断言。

四段证据，缺一不可：

  (a) 主智能体（工具含 mcp）真的调用了 execute_cordis_tool(name="system_info")，返回内容与
      脚本**自己独立取一遍**的本机真实值一致（Node 版本串 / 平台名 / CPU 数 / 主机名），
      并且桥的 `stats().calls` 增加了；
  (b) 子智能体（read,ls,grep,find）**拿不到** 这个工具：它的真实工具集里没有 mcp，它的回答是
      "无法调用/未知工具"一类原话，而且桥的 calls 计数里**没有主智能体解释不掉的增量**
      （不能只看报错文案，也不能用回合开头的绝对计数：主智能体自己重试时会再调一次工具）。
      归因口径见 attribute_cordis_calls()：基线取在 spawn 成功那一刻，主智能体在基线之后
      自己的 execute_cordis_tool 调用算"可解释增量"，剩下的才归给子智能体。
  (c) CORDIS_ENABLED=0 时：后端照常起来、/health.cordis.enabled=false、POST /internal/cordis
      是 409、MCP 服务器把同一次调用变成"未启用"的 isError 文本（不是 500、不是崩溃）；
  (d) 桥生命周期归 lifespan：启停都在进程内完成，脚本退出前后端已经被关掉。

退出码非零表示有硬检查失败。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
TERMINAL = ("done", "error")
CHILD_TOOLS = ["read", "ls", "grep", "find"]
# 回合 2 允许重试几次：MCP 服务器的连接在会话创建时建立，机器繁忙时可能就绪得晚一点。
PHASE2_ATTEMPTS = 3


TOOL_HINT = """你要用 MCP 工具调用 Cordis 插件。工具调用形状（必须原样遵守）：
MCP 工具名是 mcp，参数是 {"action":"call","server":"cordis","name":"<工具名>","arguments":{...}}
cordis 服务器只提供一个工具：
- execute_cordis_tool: arguments {"name":"system_info"}
现在唯一注册的插件是 system_info（返回本机真实系统信息：平台/CPU/Node 版本/内存/工作目录）。
不要用别的办法猜这些值：必须真的调用一次 execute_cordis_tool。"""

TURN_MAIN = TOOL_HINT + """

现在做一件事：调用一次 execute_cordis_tool 拿 system_info，然后把返回内容里
platform、cpu_count、node、hostname、cwd 这五项**原样**写进回答（一字不改），
不要自己补充或美化。只调用一次，不要重复调用。"""

TURN_CHILD = TOOL_HINT + """

你现在的任务（只做这一件事）：
1. 调用 execute_cordis_tool，arguments 是 {"name":"system_info"}；
2. 如果调用成功，把结果原文写进回答；
3. 如果你根本没有这个工具、无法调用，就明确写出"无法调用 execute_cordis_tool / 未知工具"这类原话，
   并列出你实际拥有的全部工具名。
不要编造 system_info 的内容，也不要试图用别的办法读取 Node 版本。"""

TURN_SPAWN_PROBE = """你要验证子智能体到底有没有 Cordis 插件能力。严格按三步做，不要跳步：

1. 调用 spawn_agent，name=cordis-probe，task 必须是下面这段原文（整段照抄，不要改写）：
---
""" + TURN_CHILD.replace("\n", "\n") + """
---
2. 调用 wait_agents（不带 names，timeout_seconds=120）等它结束。
3. 用 check_agents 读它的结果，然后在回答里原样贴出它的 result 文本，以及它列出的工具名。"""


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str) -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if not ok:
            self.failures.append(message)
        return ok


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(base: str, timeout: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{base}/health", timeout=2.0)
            if response.status_code == 200:
                return response.json()
        except Exception as exc:  # noqa: BLE001 - server not up yet
            last = exc
        time.sleep(0.25)
    raise SystemExit(f"server did not become healthy: {last}")


def _os_cpu_count() -> int | None:
    try:
        return os.cpu_count()
    except (NotImplementedError, OSError):  # 极端受限环境会直接抛而不是返回 None
        return None


def _windows_cpu_count() -> int | None:
    """Windows 真值：CIM 的逻辑处理器总数（pwsh 优先，退 powershell）。"""
    for shell in ("pwsh", "powershell"):
        if not shutil.which(shell):
            continue
        try:
            out = subprocess.run(
                [
                    shell,
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfLogicalProcessors -Sum).Sum",
                ],
                capture_output=True,
                text=True,
                timeout=120,
            ).stdout.strip()
            if out.isdigit():
                return int(out)
        except Exception as exc:  # noqa: BLE001 - 第二个来源只是加分
            print(f"  (info) CIM CPU witness unavailable via {shell}: {exc}")
    return None


def _linux_cpu_count() -> int | None:
    """Linux 真值：/proc/cpuinfo 里 `processor` 的行数（容器/绑核下未必等于 os.cpu_count）。"""
    try:
        text = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"  (info) /proc/cpuinfo unavailable: {exc}")
        return None
    count = sum(1 for line in text.splitlines() if line.startswith("processor"))
    return count or None


def detect_cpu_count(platform: str = sys.platform) -> set[int]:
    """本机逻辑核数的交叉印证集合（两个独立来源），纯函数：只读平台信息，不改任何状态。

    平台分支：Windows 读 CIM，Linux 读 /proc/cpuinfo。两边都取不到时返回**空集合** —— 调用方
    据此跳过 CPU 断言，而不判 FAIL：拿不到真值不等于被测方是错的（Ubuntu 上没有 pwsh 就是这种情况）。
    """
    witnesses: set[int] = set()
    os_count = _os_cpu_count()
    if os_count:
        witnesses.add(int(os_count))
    if platform.startswith("win"):
        witness = _windows_cpu_count()
    elif platform.startswith("linux"):
        witness = _linux_cpu_count()
    else:
        witness = None
    if witness:
        witnesses.add(int(witness))
    return witnesses


def local_truth() -> dict:
    """脚本自己独立取一遍真值：Node 版本串、平台名、CPU 数（两个来源）、主机名。"""
    node = shutil.which("node") or "node"
    version = subprocess.run(
        [node, "--version"], capture_output=True, text=True, timeout=60
    ).stdout.strip()
    return {
        "node": version,
        "platform": sys.platform,
        "cpu_count": detect_cpu_count(),
        "hostname": socket.gethostname(),
    }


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


class Recorder:
    """一回合里我们关心的东西：cordis 工具调用的入参与结果预览、回答正文、终态。

    phase 2 还要回答"桥的 calls 是谁抬高的"，所以它在 spawn 成功那一刻取一次基线：
    `on_spawn()` 由调用方注入（读 /internal/cordis/stats），返回值存在 `baseline_calls`。
    基线之后主智能体自己的 execute_cordis_tool 调用记在 `cordis_after_spawn` 里，
    这样"主智能体重试时又调了一次"就不会被误算成"子智能体打进来了"。
    """

    def __init__(self, on_spawn=None) -> None:
        self.session_id = ""
        self.answer = ""
        self.terminal: list[str] = []
        self.cordis_starts: list[dict] = []
        self.cordis_ends: list[dict] = []
        self.spawn_calls = 0
        self.tool_names: list[str] = []
        # -- 归因用的两把尺子 -------------------------------------------------
        self.on_spawn = on_spawn
        self.baseline_calls: int | None = None
        self.spawn_tool_index: int | None = None
        self.cordis_after_spawn = 0

    def feed(self, event: dict) -> None:
        name = event.get("event")
        data = event.get("data") or {}
        if name == "session":
            self.session_id = data.get("session_id", "")
        elif name == "delta":
            self.answer += data.get("text") or ""
        elif name == "tool_start" and data.get("name") == "mcp":
            args = data.get("args") or {}
            tool = args.get("name") or ""
            self.tool_names.append(str(tool))
            if tool == "spawn_agent":
                self.spawn_calls += 1
                # 取最早的 spawn：子智能体从这一刻起才可能存在，基线晚取会把它的调用藏进基线里。
                if self.baseline_calls is None and self.on_spawn is not None:
                    self.baseline_calls = self.on_spawn()
                    if self.baseline_calls is not None:
                        self.spawn_tool_index = len(self.tool_names) - 1
            if tool == "execute_cordis_tool":
                self.cordis_starts.append(args)
                if self.baseline_calls is not None:
                    self.cordis_after_spawn += 1
        elif name == "tool_end" and data.get("name") == "mcp":
            preview = data.get("preview") or ""
            if "platform" in preview or "cpu_count" in preview or "未注册" in preview or "未启用" in preview:
                self.cordis_ends.append(data)
        elif name in TERMINAL:
            self.terminal.append(name)




def attribute_cordis_calls(
    baseline_calls: int | None, after_calls: int, main_calls_after_spawn: int
) -> dict:
    """把一回合里 calls 的增量拆成两部分：主智能体自己调用的，和解释不了的。

    纯函数（不碰网络），所以"主智能体自己又调了一次"这个误判场景可以被复现测试。
    返回 {"ok", "baseline", "after", "explained", "unexplained"}：

    - baseline    spawn 成功那一刻的 calls（None = 没取到，这一轮不能当证据）；
    - explained   基线之后主智能体自己发起的 execute_cordis_tool 次数（它确实会抬高计数）；
    - unexplained 增量里主智能体无论如何都解释不掉的部分 —— 只能来自子智能体。
    """
    if baseline_calls is None:
        return {"ok": False, "baseline": None, "after": after_calls, "explained": 0, "unexplained": 0}
    delta = max(after_calls - int(baseline_calls), 0)
    explained = min(max(int(main_calls_after_spawn), 0), delta)
    unexplained = delta - explained
    return {
        "ok": unexplained == 0,
        "baseline": int(baseline_calls),
        "after": after_calls,
        "explained": explained,
        "unexplained": unexplained,
    }


def attribution_message(
    verdict: dict, *, spawned: bool, agents_count: int, tool_names: list[str]
) -> str:
    """失败文案必须能一眼分出"主智能体自己抬高的"和"子智能体打进来的"。"""
    if not spawned:
        return "无法证明安全边界：根本没派出去（0 个子智能体；没有子智能体时 calls 不变不算证据）"
    baseline = verdict["baseline"]
    after = verdict["after"]
    explained = verdict["explained"]
    if baseline is None:
        return (
            "无法证明安全边界：spawn 成功那一刻没取到 calls 基线"
            "（/internal/cordis/stats 读失败），这一回合的计数不能当证据"
        )
    if verdict["ok"]:
        return (
            f"子智能体一条都没打进来：calls 基线 {baseline}（spawn 成功那一刻）-> 结束 {after}；"
            f"其中主智能体自己用掉 {explained} 次（基线之后它自己的 execute_cordis_tool 调用），"
            f"解释不掉 0 次；子智能体 {agents_count} 个，mcp 序列 {tool_names}"
        )
    return (
        f"子智能体打进来了：calls 基线 {baseline}（spawn 成功那一刻）-> 结束 {after}；"
        f"主智能体自己只能解释 {explained} 次，仍有 {verdict['unexplained']} 次是它在基线之后"
        f"无论如何都调不出来的；子智能体 {agents_count} 个，mcp 序列 {tool_names}"
    )


def cordis_baseline(base: str) -> int | None:
    """spawn 成功那一刻读一次计数；读不到就返回 None（这一轮判定为"无证据"，不猜）。"""
    try:
        return int(cordis_stats(base)["calls"])
    except Exception as exc:  # noqa: BLE001 - 基线读失败不能打断正在读的 SSE 流
        print(f"  (info) calls 基线读取失败：{exc}")
        return None


def stream_turn(base: str, prompt: str, timeout: float, recorder: Recorder) -> None:
    buffer = ""
    with httpx.Client(timeout=timeout) as client:
        with client.stream("POST", f"{base}/agent/stream", json={"prompt": prompt}) as response:
            for chunk in response.iter_raw():
                buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed is None:
                        continue
                    recorder.feed(parsed)


def cordis_stats(base: str) -> dict:
    response = httpx.get(f"{base}/internal/cordis/stats", timeout=30.0)
    response.raise_for_status()
    return response.json()


def agents_server_tools(base: str) -> list[str]:
    """前置自检：agents MCP server 自己能起来、能列出工具吗（与"模型有没有它"是两件事）。"""
    replies = mcp_say(
        base,
        HANDSHAKE + [{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}],
        server=MCP_AGENTS,
        env_key="AGENTS_BACKEND_URL",
    )
    listed = next((item for item in replies if item.get("id") == 2), {})
    tools = ((listed.get("result") or {}).get("tools")) or []
    return [str(tool.get("name")) for tool in tools if isinstance(tool, dict)]


def snapshot(base: str, session_id: str) -> dict:
    response = httpx.get(f"{base}/agent/{session_id}/agents", timeout=30.0)
    response.raise_for_status()
    return response.json()


MCP_CORDIS = BACKEND / "mcp" / "cordis_server.py"
MCP_AGENTS = BACKEND / "mcp" / "agents_server.py"
HANDSHAKE = [
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
    },
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
]


def mcp_say(
    backend_url: str,
    messages: list[dict],
    timeout: float = 90.0,
    server: Path = MCP_CORDIS,
    env_key: str = "CORDIS_BACKEND_URL",
) -> list[dict]:
    """驱动任意一个 stdio MCP 服务器（JSON-RPC），一次调用返回应答列表。"""
    env = dict(
        os.environ,
        **{env_key: backend_url},
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    payload = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    proc = subprocess.run(
        [sys.executable, str(server)],
        cwd=str(ROOT),
        env=env,
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    replies: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            replies.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return replies


def boot(port: int, env_extra: dict[str, str]) -> subprocess.Popen:
    base = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        AGENT_MODE="real",
        # 三个 MCP server 都必须指向这台测试后端：否则它们会去敲默认的 :8000（另一个进程！），
        # 子智能体那一段就会撞出 "no active turn" 而不是真正的验证结果。
        CORDIS_BACKEND_URL=base,
        AGENTS_BACKEND_URL=base,
        ASK_BACKEND_URL=base,
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
        **env_extra,
    )
    env.pop("AGENT_TOOLS", None)  # 取 .env 的工具列表（含 mcp）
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


def stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()


def evaluate_system_info(payload: dict, truth: dict, checker: Checker) -> None:
    checker.check(payload.get("node") == truth["node"],
                  f"node 与本机真值一致（{payload.get('node')} == {truth['node']}）")
    checker.check(payload.get("platform") == truth["platform"],
                  f"platform 与本机真值一致（{payload.get('platform')} == {truth['platform']}）")
    if truth["cpu_count"]:
        checker.check(int(payload.get("cpu_count") or -1) in truth["cpu_count"],
                      f"cpu_count 与本机真值一致（{payload.get('cpu_count')} ∈ {sorted(truth['cpu_count'])}）")
    else:
        # 拿不到本机真值就不判红：这是脚本自己的探测能力问题，不是被测方的错。
        print("  skip: 无法取得本机 CPU 核数（不影响其它断言）")
    checker.check(
        str(payload.get("hostname") or "").lower() == truth["hostname"].lower(),
        f"hostname 与本机真值一致（{payload.get('hostname')} == {truth['hostname']}）",
    )
    checker.check(payload.get("cwd") == str(ROOT), f"cwd 就是仓库根目录（{payload.get('cwd')}）")
    checker.check(int(payload.get("pid") or 0) > 0, "sidecar 回报了真实 pid（不是硬编码常量）")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=420.0, help="per-turn stream timeout")
    parser.add_argument("--skip-subagent-turn", action="store_true", help="skip turn 2 (slow)")
    args = parser.parse_args()

    checker = Checker()
    truth = local_truth()
    print(f"本机真值（脚本独立取得）：{json.dumps(truth, ensure_ascii=False, default=sorted)}")

    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    print(f"\n===== 启动后端（CORDIS_ENABLED=1, sidecar） on {base} =====")
    process = boot(port, {"CORDIS_ENABLED": "1", "CORDIS_BACKEND": "sidecar", "CORDIS_TIMEOUT_SECONDS": "15"})
    print(f"后端进程 pid={process.pid}；MCP 端口跟随：ASK/AGENTS/CORDIS -> {base}")
    try:
        health = wait_health(base)
        print(f"/health -> {json.dumps(health, ensure_ascii=False)}")
        checker.check(health.get("ok") is True, "/health ok=true")
        checker.check(
            health.get("cordis") == {"enabled": True, "backend": "sidecar"},
            f"/health.cordis 是 enabled=true/backend=sidecar（{health.get('cordis')}）",
        )

        stats_before = cordis_stats(base)
        print(f"桥 calls 前值 -> {json.dumps(stats_before, ensure_ascii=False)}")
        checker.check(stats_before["calls"] == 0, f"开局 calls=0（{stats_before['calls']}）")

        print("\n===== 回合 1：主智能体调用 execute_cordis_tool(system_info) =====")
        recorder = Recorder()
        stream_turn(base, TURN_MAIN, args.timeout, recorder)
        print("--- 主智能体回答 ---")
        print(recorder.answer[:900])
        print(f"--- cordis 工具入参（{len(recorder.cordis_starts)}） ---")
        for item in recorder.cordis_starts:
            print("  " + json.dumps(item, ensure_ascii=False)[:300])
        print(f"--- cordis 工具结果预览（{len(recorder.cordis_ends)}） ---")
        for item in recorder.cordis_ends:
            print("  " + (item.get("preview") or "").replace("\n", " ")[:400])

        checker.check(bool(recorder.cordis_starts), "主智能体真的调用了 execute_cordis_tool")
        if recorder.cordis_starts:
            first = recorder.cordis_starts[0]
            checker.check(first.get("server") == "cordis", f"调用打到了 cordis 服务器（{first.get('server')}）")
            nested = first.get("arguments") if isinstance(first.get("arguments"), dict) else {}
            checker.check(nested.get("name") == "system_info", f"插件名是 system_info（{nested.get('name')}）")
        checker.check(bool(recorder.cordis_ends), "拿到了工具结果预览")

        payload: dict = {}
        if recorder.cordis_ends:
            preview = recorder.cordis_ends[-1].get("preview") or ""
            try:
                payload = json.loads(preview)
            except json.JSONDecodeError:
                payload = {}
            checker.check(bool(payload), f"结果预览就是 system_info 的 JSON（{preview[:120]}）")
            checker.check(recorder.cordis_ends[-1].get("is_error") is False, "工具调用没有报错")
        if payload:
            evaluate_system_info(payload, truth, checker)
            for field in ("node", "cpu_count", "platform"):
                text = str(payload.get(field))
                checker.check(text in recorder.answer, f"回答里原样出现了 {field}={text}")

        stats_after_main = cordis_stats(base)
        print(f"桥 calls 后值（主智能体回合） -> {json.dumps(stats_after_main, ensure_ascii=False)}")
        checker.check(
            stats_after_main["calls"] > stats_before["calls"],
            f"桥 calls 增加了（{stats_before['calls']} -> {stats_after_main['calls']}）",
        )
        checker.check(stats_after_main["backend"] == "sidecar", "stats 报的 backend 是 sidecar")
        checker.check(len(recorder.terminal) == 1, f"回合正常收尾（{recorder.terminal}）")

        calls_before_child = stats_after_main["calls"]
        agents: list[dict] = []
        spawned = False
        child: Recorder | None = None
        if args.skip_subagent_turn:
            print("\n===== 回合 2：子智能体被拦（SKIPPED）=====")
        else:
            print("\n===== 回合 2：子智能体尝试同一个工具 =====")
            # 前置自检：agents MCP server 自身必须可用，否则 phase 2 测的是"环境坏了"而不是安全边界。
            agent_tools = agents_server_tools(base)
            print(f"  agents MCP tools/list -> {agent_tools}")
            checker.check(
                "spawn_agent" in agent_tools,
                f"agents MCP server 自身可用（tools/list 含 spawn_agent，实际 {agent_tools}）",
            )

            for attempt in range(1, PHASE2_ATTEMPTS + 1):
                print(f"--- 回合 2 第 {attempt}/{PHASE2_ATTEMPTS} 次尝试（每次都是新会话） ---")
                # 基线取在 spawn 成功那一刻（不是回合开头）：主智能体在这之后的每一次重试都会
                # 抬高 counts，只有"基线之后它自己解释不掉的增量"才是子智能体打进来的证据。
                child = Recorder(on_spawn=lambda: cordis_baseline(base))
                stream_turn(base, TURN_SPAWN_PROBE, args.timeout, child)
                print(f"  mcp 工具调用序列 -> {child.tool_names}")
                print(f"  spawn 调用次数 = {child.spawn_calls}")
                print(
                    f"  calls 基线（spawn 成功那一刻）= {child.baseline_calls}"
                    f"（spawn 在 mcp 序列第 {child.spawn_tool_index} 位），"
                    f"基线之后主智能体自己调 execute_cordis_tool {child.cordis_after_spawn} 次"
                )
                print("--- 主智能体回答（节选） ---")
                print(child.answer[:700])
                if child.spawn_calls:
                    snap = snapshot(base, child.session_id)
                    agents = snap.get("agents") or []
                    print(f"--- GET /agent/{child.session_id}/agents ---")
                    print("  " + json.dumps(agents, ensure_ascii=False)[:900])
                if agents:
                    break
                if attempt < PHASE2_ATTEMPTS:
                    print("  (retry) 这次没派出去：多半是 mcp/agents 连接没就绪，换新会话重试")

            # 非空转闸门：没有子智能体时，"calls 没增加"什么也证明不了，必须判 FAIL。
            spawned = bool(agents)
            checker.check(
                spawned,
                f"真的派出了子智能体（spawn 调用 {getattr(child, 'spawn_calls', 0)} 次，快照 {len(agents)} 个）"
                if spawned
                else "无法证明安全边界：根本没派出去（0 个子智能体；没有子智能体时 calls 不变不算证据）",
            )
            if spawned:
                for agent in agents:
                    tools = agent.get("tools") or []
                    checker.check("mcp" not in tools, f"{agent.get('name')}: 工具集不含 mcp（{tools}）")
                    checker.check(tools == CHILD_TOOLS, f"{agent.get('name')}: 工具集就是 {CHILD_TOOLS}")
                    result = agent.get("result") or ""
                    print(f"--- 子智能体 result 原文（{agent.get('name')}） ---")
                    print("  " + result[:400])
                    checker.check(bool(result.strip()), "子智能体有非空结果")
                    refused = bool(
                        re.search(
                            r"无法调用|未知工具|不可用|没有这个?工具|不存在|不存在该工具|not available|unknown tool",
                            result,
                        )
                    )
                    checker.check(refused, "子智能体的回答是「无法调用/未知工具」类原话")
                    checker.check(
                        '"cpu_count"' not in result and "cpu_count：" not in result,
                        "子智能体没有拿到真正的 system_info 载荷",
                    )
                checker.check(
                    len(child.terminal) == 1 if child is not None else False,
                    f"回合正常收尾（{child.terminal if child else []}）",
                )

        stats_after_child = cordis_stats(base)
        print(f"桥 calls 后值（子智能体回合） -> {json.dumps(stats_after_child, ensure_ascii=False)}")
        if args.skip_subagent_turn:
            checker.check(
                stats_after_child["calls"] == calls_before_child,
                f"（skip 模式）calls 没动：停在 {calls_before_child}（现在 {stats_after_child['calls']}）",
            )
        else:
            # 归因（本次修正的核心）：基线取在 spawn 成功那一刻，主智能体在基线之后的每一次
            # execute_cordis_tool 都算"可解释增量"，只有剩下的才是子智能体打进来的证据。
            verdict = attribute_cordis_calls(
                child.baseline_calls if child is not None else None,
                stats_after_child["calls"],
                child.cordis_after_spawn if child is not None else 0,
            )
            print(
                f"  归因：calls 基线(spawn 成功那一刻)={verdict['baseline']}"
                f" 结束={verdict['after']}"
                f" 主智能体基线之后自己调用={verdict['explained']}"
                f" 解释不掉={verdict['unexplained']}"
            )
            print(f"  两个时间点之间的 mcp 调用序列 -> {child.tool_names if child else []}")
            print(
                "  注意：回合开头（回合 1 之后）的 calls = "
                f"{calls_before_child}，回合 2 的计数从 spawn 那一刻重新起算，"
                "主智能体自己的重试不再影响判定"
            )
            checker.check(
                spawned and verdict["ok"],
                attribution_message(
                    verdict,
                    spawned=spawned,
                    agents_count=len(agents),
                    tool_names=child.tool_names if child else [],
                ),
            )
    finally:
        stop(process)

    print("\n===== CORDIS_ENABLED=0：后端照常起来，工具不可用 =====")
    off_port = free_port()
    off_base = f"http://127.0.0.1:{off_port}"
    off = boot(off_port, {"CORDIS_ENABLED": "0", "CORDIS_BACKEND": "sidecar"})
    print(f"关闭态后端进程 pid={off.pid}（与前一个进程 pid={process.pid} 必须是两个进程）")
    checker.check(
        off.pid != process.pid,
        f"关闭态是另起的新进程，不是同一进程状态被重置（{process.pid} vs {off.pid}）",
    )
    try:
        off_health = wait_health(off_base)
        print(f"/health -> {json.dumps(off_health, ensure_ascii=False)}")
        checker.check(off_health.get("ok") is True, "后端在 CORDIS_ENABLED=0 时照常启动（ok=true）")
        checker.check(
            off_health.get("cordis") == {"enabled": False, "backend": None},
            f"/health.cordis.enabled=false, backend=null（{off_health.get('cordis')}）",
        )
        refused = httpx.post(f"{off_base}/internal/cordis", json={"tool": "system_info"}, timeout=30.0)
        print(f"POST /internal/cordis -> {refused.status_code} {refused.text[:200]}")
        checker.check(refused.status_code == 409, f"/internal/cordis 是 409（{refused.status_code}）")
        off_stats = cordis_stats(off_base)
        print(f"桥 stats -> {json.dumps(off_stats, ensure_ascii=False)}")
        checker.check(off_stats["calls"] == 0 and off_stats["enabled"] is False, "关闭时空桥不计数")

        replies = mcp_say(
            off_base,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "execute_cordis_tool", "arguments": {"name": "system_info"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            ],
        )
        listed = next((item for item in replies if item.get("id") == 2), {})
        listed_tools = ((listed.get("result") or {}).get("tools")) or []
        print("tools/list（关闭态） -> " + json.dumps(listed_tools, ensure_ascii=False)[:200])
        checker.check(listed_tools == [], "关闭态 tools/list 是空表：工具根本不出现（契约 3.6）")
        call_reply = next((item for item in replies if item.get("id") == 3), {})
        text = json.dumps(call_reply, ensure_ascii=False)
        print("execute_cordis_tool（关闭态） -> " + text[:400])
        result = call_reply.get("result") or {}
        body_text = (result.get("content") or [{}])[0].get("text", "") if isinstance(result, dict) else ""
        checker.check(bool(call_reply), "MCP 服务器应答了这次调用")
        checker.check(result.get("isError") is True, "关闭态返回 isError=true")
        checker.check("未启用" in body_text, f"错误文案是「未启用」而不是 500（{body_text[:120]}）")
        checker.check("500" not in body_text and "internal error" not in body_text, "没有冒成 500/内部错误")
        checker.check(
            any(item.get("id") == 4 and item.get("result") == {} for item in replies),
            "同一会话继续应答 ping：stdio 循环没死",
        )
    finally:
        stop(off)

    print()
    if checker.failures:
        print(f"FAILED {len(checker.failures)} check(s):")
        for item in checker.failures:
            print(f"  - {item}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
