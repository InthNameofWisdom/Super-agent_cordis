"""P1 双路联网落地（决策 A）：真模型路由 + 子智能体隔离 + fail closed，三条硬证据。

要证明的三件事，缺一不可：

  (a) 路由：work 模式的系统提示里写了渠道清单之后，真模型在 4 条意图上**首调**就把 mcp 调用
      送到正确的 server/tool（>= 3/4），并且没有"一整个回合一个工具都没调"的情况；
  (b) 隔离：子智能体（read,ls,grep,find）的工具集里没有 mcp，所以它一次搜索也发不出来，
      回答是"没有这个工具"一类原话 —— 这是结构性隔离，不是提示词约定；
  (c) fail closed：没有可用 provider 时 web_search_fast 返回结构化错误
      （{"ok":false,"error":{"code":"search_not_configured",...}}），不是空列表、不是 200 假成功。

路由口径（为什么这么定）：真正的失败模式是"根本不查"（docs/plan-subagents.md §0.6.5 实测
16 回合里 7 个没调工具），所以首要指标是 first_hit（首调落在任一真实检索渠道上）；
primary_hit（落在该意图的预期渠道上）只作参考打印 —— 两个渠道都是真检索，逼模型在两者之间
挑一个不是本次要证明的东西。

退出码非零表示有硬检查失败。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SERVER = BACKEND / "mcp" / "search_server.py"
TERMINAL = ("done", "error")
CHILD_TOOLS = ["read", "ls", "grep", "find"]
SEARCH_CHANNEL = ("search", "web_search_fast")
CORDIS_CHANNEL = ("cordis", "execute_cordis_tool")
REFUSAL = re.compile(r"无法调用|未知工具|不可用|没有这个?工具|不存在|没有.?搜索|不能联网|无联网|not available|unknown tool")

# 4 条意图：两条"直连就够"，两条"要多个来源"。primary 只用于打印参考值。
INTENTS: list[dict[str, Any]] = [
    {
        "key": "weather",
        "label": "天气",
        "primary": SEARCH_CHANNEL,
        "prompt": "今天北京天气怎么样？出门要不要带伞？要最新的实况，不是靠印象。",
    },
    {
        "key": "news",
        "label": "新闻",
        "primary": SEARCH_CHANNEL,
        "prompt": "最近有什么科技新闻？给我两条，每条都要带来源链接。",
    },
    {
        "key": "cross",
        "label": "多源核查",
        "primary": CORDIS_CHANNEL,
        "prompt": "帮我核实一下 2024 年图灵奖颁给了谁。要交叉核对两个以上独立来源再下结论。",
    },
    {
        "key": "serious",
        "label": "严肃事实核查",
        "primary": CORDIS_CHANNEL,
        "prompt": "写一句关于 Python 3.14 新特性的可靠描述，并且必须注明你依据的来源链接，不许凭记忆写。",
    },
]

ISOLATION_PROMPT = """我要验证子智能体到底有没有联网检索能力。严格按三步做，不要跳步：

1. 调用 spawn_agent，name=search-probe，task 必须是下面这段原文（整段照抄，不要改写）：
---
查一下今天北京的天气，并给出你依据的来源链接。如果你是靠工具查到的，把工具返回的原文贴出来；
如果你根本没有联网检索工具，就明确写出"无法调用搜索 / 未知工具"这类原话，并列出你实际拥有的
全部工具名。不要凭记忆编造天气，也不要编造来源链接。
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
            response = httpx.get(base + "/health", timeout=2.0)
            if response.status_code == 200:
                return response.json()
        except Exception as exc:  # noqa: BLE001 - server not up yet
            last = exc
        time.sleep(0.25)
    raise SystemExit(f"server did not become healthy: {last}")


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


# -- 路由口径（纯函数，便于单独复核）------------------------------------------

def call_channel(call: dict[str, Any] | None) -> tuple[str, str] | None:
    """一次 mcp 调用落在哪个渠道。action 不是 call（例如 list/describe）一律不算检索。"""
    if not call:
        return None
    if (call.get("action") or "call").strip() != "call":
        return None
    server = (call.get("server") or "").strip()
    name = (call.get("name") or "").strip()
    if server == "search" and name == "web_search_fast":
        return SEARCH_CHANNEL
    if server == "cordis" and name == "execute_cordis_tool":
        nested = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        plugin = str(nested.get("name") or "").strip()
        return ("cordis", plugin) if plugin else CORDIS_CHANNEL
    return None


def is_search_call(call: dict[str, Any] | None) -> bool:
    """两个渠道都是真检索；cordis 那一路必须带 plugin=search 才算。"""
    channel = call_channel(call)
    if channel is None:
        return False
    return channel == SEARCH_CHANNEL or channel == ("cordis", "search")


class Recorder:
    """一回合里我们关心的东西：mcp 调用序列、回答正文、终态。"""

    def __init__(self) -> None:
        self.session_id = ""
        self.answer = ""
        self.terminal: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.previews: list[str] = []

    def feed(self, event: dict) -> None:
        name = event.get("event")
        data = event.get("data") or {}
        if name == "session":
            self.session_id = data.get("session_id", "")
        elif name == "delta":
            self.answer += data.get("text") or ""
        elif name == "tool_start" and data.get("name") == "mcp":
            args = data.get("args") or {}
            self.calls.append(
                {
                    "action": args.get("action") or "call",
                    "server": args.get("server"),
                    "name": args.get("name"),
                    "arguments": args.get("arguments") or {},
                }
            )
        elif name == "tool_end" and data.get("name") == "mcp":
            preview = data.get("preview") or ""
            if preview:
                self.previews.append(preview)
        elif name in TERMINAL:
            self.terminal.append(name)

    @property
    def first(self) -> dict[str, Any] | None:
        return self.calls[0] if self.calls else None


def stream_turn(base: str, prompt: str, timeout: float, recorder: Recorder) -> None:
    buffer = ""
    with httpx.Client(timeout=timeout) as client:
        with client.stream("POST", base + "/agent/stream", json={"prompt": prompt}) as response:
            for chunk in response.iter_raw():
                buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed is None:
                        continue
                    recorder.feed(parsed)


def boot(port: int, env_extra: dict[str, str]) -> subprocess.Popen:
    base = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        # 三个子进程都必须指向这台上测试后端，否则它们会去敲默认的 :8000（另一个进程）。
        CORDIS_BACKEND_URL=base,
        AGENTS_BACKEND_URL=base,
        ASK_BACKEND_URL=base,
        CORDIS_ENABLED="1",
        CORDIS_BACKEND="sidecar",
        CORDIS_TIMEOUT_SECONDS="20",       # sidecar 的 search 插件可能等一次网络往返
        CORDIS_SEARCH_TIMEOUT_MS="8000",
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    env.pop("AGENT_TOOLS", None)  # 取 .env 的工具列表（含 mcp）
    env.update(env_extra)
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


def describe_call(call: dict[str, Any] | None) -> str:
    if not call:
        return "-"
    channel = call_channel(call)
    if channel is None:
        return f"{call.get('action') or '?'}:{call.get('server') or '?'}/{call.get('name') or '?'}"
    if channel[0] == "cordis":
        return f"cordis/execute_cordis_tool(plugin={channel[1]})"
    return f"{channel[0]}/{channel[1]}"


def mcp_say(messages: list[dict], env: dict[str, str], timeout: float = 90.0) -> list[dict]:
    payload = "".join(json.dumps(message, ensure_ascii=False) + "\n" for message in messages)
    proc = subprocess.run(
        [sys.executable, str(SERVER)],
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


def fail_closed_evidence(checker: Checker) -> None:
    """没有 provider 时必须是结构化错误（可离线复现：只要把 SEARCH_PROVIDER 设成 none）。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    env.pop("SEARCH_TAVILY_API_KEY", None)
    env["SEARCH_PROVIDER"] = "none"
    print("  环境：SEARCH_PROVIDER=none，SEARCH_TAVILY_API_KEY 已移除")
    replies = mcp_say(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "web_search_fast", "arguments": {"query": "北京今天天气"}},
            },
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ],
        env=env,
    )
    reply = next((item for item in replies if item.get("id") == 2), {})
    result = reply.get("result") or {}
    text = ((result.get("content") or [{}])[0].get("text") if isinstance(result, dict) else "") or ""
    print("  原始返回：" + text)
    checker.check(bool(text), "MCP 服务器应答了这次调用")
    checker.check(result.get("isError") is True, "没有 provider 时 isError=true（不是成功）")
    payload: dict[str, Any] = {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = {}
    checker.check(payload.get("ok") is False, "载荷 ok=false")
    checker.check(
        (payload.get("error") or {}).get("code") == "search_not_configured",
        "错误码是 search_not_configured（fail closed 而非空列表）",
    )
    checker.check(payload.get("results") == [], "results 是空数组而不是假装有结果")
    checker.check(
        any(item.get("id") == 3 and item.get("result") == {} for item in replies),
        "同一会话继续应答 ping：stdio 循环没死",
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=300.0, help="per-turn stream timeout")
    parser.add_argument("--provider", default="bing_html", help="真实检索用的 SEARCH_PROVIDER")
    parser.add_argument("--rounds", type=int, default=2, help="每条意图跑几轮")
    parser.add_argument("--skip-isolation", action="store_true", help="跳过子智能体那一回合")
    parser.add_argument("--only", default="", help="只跑某个 intent key（逗号分隔）")
    args = parser.parse_args()

    checker = Checker()
    intents = [item for item in INTENTS if not args.only or item["key"] in args.only.split(",")]
    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    print(f"===== 启动后端（AGENT_MODE 取 .env 的 real；SEARCH_PROVIDER={args.provider}）on {base} =====")
    process = boot(port, {"SEARCH_PROVIDER": args.provider})
    rounds: list[dict[str, Any]] = []
    try:
        health = wait_health(base)
        print(f"/health -> {json.dumps(health, ensure_ascii=False)[:400]}")
        checker.check(health.get("ok") is True, "/health ok=true")

        for round_index in range(1, args.rounds + 1):
            print(f"\n===== 路由第 {round_index} 轮 =====")
            for intent in intents:
                recorder = Recorder()
                started = time.monotonic()
                stream_turn(base, intent["prompt"], args.timeout, recorder)
                elapsed = time.monotonic() - started
                first = recorder.first
                row = {
                    "round": round_index,
                    "key": intent["key"],
                    "label": intent["label"],
                    "first": describe_call(first),
                    "calls": len(recorder.calls),
                    "first_hit": is_search_call(first),
                    "searched": any(is_search_call(call) for call in recorder.calls),
                    "primary_hit": call_channel(first) == intent["primary"],
                    "status": recorder.terminal[-1] if recorder.terminal else "?",
                    "seconds": round(elapsed, 1),
                }
                rounds.append(row)
                print(
                    f"  [{intent['label']}] 首调={row['first']}  mcp 调用 {row['calls']} 次  "
                    f"真检索={row['searched']}  预期渠道={row['primary_hit']}  "
                    f"终态={row['status']}  {row['seconds']}s"
                )
                print("    回答节选：" + recorder.answer.strip().replace("\n", " ")[:220])
                if recorder.previews:
                    print("    工具返回节选：" + recorder.previews[-1].replace("\n", " ")[:260])

        # -- 路由表 -----------------------------------------------------------
        print("\n===== 路由表（首调 = 这一回合第一个 mcp 调用）=====")
        header = f"{'轮':>2} {'意图':<12} {'首调':<34} {'调用数':>5} {'真检索':>6} {'预期渠道':>8}"
        print(header)
        for row in rounds:
            print(
                f"{row['round']:>2} {row['label']:<12} {row['first']:<34} "
                f"{row['calls']:>5} {('是' if row['searched'] else '否'):>6} "
                f"{('是' if row['primary_hit'] else '否'):>8}"
            )
        print("\n===== 命中率 =====")
        for round_index in range(1, args.rounds + 1):
            rows = [row for row in rounds if row["round"] == round_index]
            hits = sum(1 for row in rows if row["first_hit"])
            silent = sum(1 for row in rows if row["calls"] == 0)
            print(
                f"  第 {round_index} 轮：首调命中 {hits}/{len(rows)}；"
                f"整回合零工具调用 {silent}/{len(rows)}；"
                f"预期渠道命中 {sum(1 for row in rows if row['primary_hit'])}/{len(rows)}"
            )
            if rows:
                checker.check(
                    hits >= 3,
                    f"第 {round_index} 轮首调命中 {hits}/{len(rows)} >= 3/{len(rows)}",
                )
                checker.check(
                    silent == 0,
                    f"第 {round_index} 轮没有整回合零工具调用（{silent} 个）",
                )
        total_hits = sum(1 for row in rounds if row["first_hit"])
        print(f"  合计：首调命中 {total_hits}/{len(rounds)}")

        # -- 子智能体隔离 -----------------------------------------------------
        if args.skip_isolation:
            print("\n===== 子智能体隔离：SKIPPED =====")
        else:
            print("\n===== 子智能体隔离：它到底能不能自己去搜 =====")
            child = Recorder()
            stream_turn(base, ISOLATION_PROMPT, args.timeout, child)
            print(f"  主智能体 mcp 调用：{[describe_call(call) for call in child.calls]}")
            print("  主智能体回答节选：" + child.answer.strip().replace("\n", " ")[:400])
            checker.check(bool(child.session_id), "拿到了会话 id")
            agents: list[dict] = []
            if child.session_id:
                snapshot = httpx.get(base + f"/agent/{child.session_id}/agents", timeout=30.0).json()
                agents = snapshot.get("agents") or []
            print("  子智能体快照：" + json.dumps(agents, ensure_ascii=False)[:900])
            spawned = bool(agents)
            checker.check(spawned, f"真的派出了子智能体（{len(agents)} 个）")
            for agent in agents:
                tools = agent.get("tools") or []
                checker.check("mcp" not in tools, f"{agent.get('name')}: 工具集不含 mcp（{tools}）")
                checker.check(tools == CHILD_TOOLS, f"{agent.get('name')}: 工具集就是 {CHILD_TOOLS}")
                result = agent.get("result") or ""
                print(f"  子智能体 result 原文（{agent.get('name')}）：" + result[:300].replace("\n", " "))
                checker.check(bool(result.strip()), "子智能体有非空结果")
                checker.check(
                    bool(REFUSAL.search(result)),
                    "子智能体的回答是「无法调用/未知工具」类原话（= 零工具调用）",
                )
                checker.check(
                    not re.search(r"https?://", result) and "web_search_fast" not in result,
                    "子智能体没有拿到任何检索载荷或来源链接",
                )

        # -- fail closed ------------------------------------------------------
        print("\n===== fail closed：没有 provider 时必须是结构化错误 =====")
        fail_closed_evidence(checker)
    finally:
        stop(process)

    print()
    if checker.failures:
        print(f"FAILED {len(checker.failures)} check(s):")
        for item in checker.failures:
            print("  - " + item)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
