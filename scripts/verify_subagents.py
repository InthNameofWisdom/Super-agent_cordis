"""End-to-end proof of contract 3.5: the main agent fans out sub-agents (limit 8, no queue).

Boots the backend against the real model, then drives three things that only a live model can
prove:

  (a) three spawns -> three distinct ids, each spawned->running->finished with a real result;
  (b) peak concurrency never exceeds the limit (sampled from agent frames *and* GET /agents);
  (c) ten spawns -> the ninth onward is an isError whose text carries the limit and the live
      roster, and the model neither loops on retries nor leaves a turn hanging;
  (d) a child that cannot finish (2s timeout) lands in state=failed with a stated error, the
      child's real tool set is exactly read,ls,grep,find, and the panel snapshot agrees.

Exit code is non-zero on any failed check.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
TERMINAL = ("done", "error")
CHILD_TOOLS = ["read", "ls", "grep", "find"]

TOOL_HINT = """你要用 MCP 工具派子智能体干活。工具调用形状（必须原样遵守）：
MCP 工具名是 mcp，参数是 {"action":"call","server":"agents","name":"<工具名>","arguments":{...}}
可用工具：
- spawn_agent: arguments {"name":"<名字>","task":"<任务>"}
- check_agents: arguments {"names":["<名字>"]}（names 可省略）
- wait_agents: arguments {"names":["<名字>"],"timeout_seconds":120}（names 可省略）
- send_message: arguments {"name":"<名字>","message":"<话>"}
子智能体只有只读工具，你自己不要替它们干活。"""

TURN_SPAWN3 = TOOL_HINT + """

现在严格按下面三步做，不要跳步：
1. 把三次 spawn_agent 调用放在同一轮里连续发出，名字和任务分别是：
   - name=alpha，task=统计 backend/app 目录下以 .py 结尾的文件数量，并列出这些文件名
   - name=beta，task=统计 docs/sse-contract.md 中以两个井号开头的二级标题数量，并列出这些标题文本
   - name=gamma，task=统计 backend/tests 目录下以 .py 结尾的文件数量，并列出这些文件名
2. 调用 wait_agents（不带 names，timeout_seconds=120）等它们全部结束。
3. 用 check_agents 读结果，最后在回答里分别写出 alpha、beta、gamma 的 id 和各自结果。"""

TURN_SPAWN10 = TOOL_HINT + """

这次请一次性连续发出 10 次 spawn_agent 调用（放在同一轮里，不要等前一个结果再发下一个），
名字依次是 job-1、job-2 … job-10，任务都用同一句：
"数出 backend 目录下以 .py 结尾的文件数量，并列出文件名"。

10 次调用发完后：
- 不要重试任何被拒绝的调用，也不要换成别的名字再试；
- 不要调用 wait_agents，不要等它们跑完；
- 直接在回答里说明：成功派出几个、被拒绝的几个各返回了什么错误文本。"""

TURN_SLOW = """逐节阅读 docs/sse-contract.md，把每一节（包括 3.5）的要点都写出来，总共不少于 1000 字。
不要调用任何工具，直接输出正文。"""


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


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str) -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if not ok:
            self.failures.append(message)
        return ok


class Roster:
    """Everything the checks need, accumulated from agent frames and tool calls."""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.spawn_calls = 0
        self.rejections: list[str] = []
        self.peak = 0
        self.session_id = ""
        self.terminal: list[str] = []
        self.answer = ""
        self.poller_peak = 0
        self.poller_samples = 0

    def feed(self, event: dict) -> None:
        name = event.get("event")
        data = event.get("data") or {}
        if name == "session":
            self.session_id = data.get("session_id", "")
        elif name == "agent":
            self.frames.append(data)
            running = data.get("running")
            if isinstance(running, int):
                self.peak = max(self.peak, running)
        elif name == "tool_start" and data.get("name") == "mcp":
            args = data.get("args") or {}
            if args.get("name") == "spawn_agent":
                self.spawn_calls += 1
        elif name == "tool_end" and data.get("name") == "mcp" and data.get("is_error"):
            preview = data.get("preview") or ""
            if "limit" in preview:
                self.rejections.append(preview)
        elif name == "delta":
            self.answer += data.get("text") or ""
        elif name in TERMINAL:
            self.terminal.append(name)

    def by_id(self) -> dict[str, list[dict]]:
        grouped: dict[str, list[dict]] = {}
        for frame in self.frames:
            grouped.setdefault(frame.get("id", ""), []).append(frame)
        return grouped


class Poller:
    """Samples GET /agents while a turn streams: the second witness for the concurrency peak."""

    def __init__(self, base: str, session_id: str, interval: float = 0.3) -> None:
        self.base = base
        self.session_id = session_id
        self.interval = interval
        self.peak = 0
        self.limit = 0
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="agents-poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                response = httpx.get(f"{self.base}/agent/{self.session_id}/agents", timeout=5.0)
                if response.status_code == 200:
                    body = response.json()
                    self.samples += 1
                    self.peak = max(self.peak, int(body.get("running") or 0))
                    self.limit = int(body.get("limit") or 0)
            except Exception:  # noqa: BLE001 - sampling must never break the turn
                pass
            self._stop.wait(self.interval)


def stream_turn(base: str, prompt: str, timeout: float, roster: Roster) -> None:
    """Consume one turn, feeding every frame into the roster; poll /agents once the sid is known."""
    poller: Poller | None = None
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
                    roster.feed(parsed)
                    if parsed["event"] == "session" and poller is None:
                        poller = Poller(base, roster.session_id)
                        poller.start()
    if poller is not None:
        poller.stop()
        roster.poller_peak = poller.peak
        roster.poller_samples = poller.samples
        roster.peak = max(roster.peak, poller.peak)


def snapshot(base: str, session_id: str) -> dict:
    response = httpx.get(f"{base}/agent/{session_id}/agents", timeout=30.0)
    response.raise_for_status()
    return response.json()


def internal(base: str, payload: dict) -> tuple[int, dict]:
    response = httpx.post(f"{base}/internal/agents", json=payload, timeout=120.0)
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - error pages are plain text
        body = {"detail": response.text[:200]}
    return response.status_code, body


def evaluate_spawn3(roster: Roster, snap: dict, checker: Checker) -> None:
    print("\n--- agent frames (first 6) ---")
    for frame in roster.frames[:6]:
        print("  " + json.dumps(frame, ensure_ascii=False)[:220])
    print(f"\n--- GET /agent/{roster.session_id}/agents ---")
    print("  " + json.dumps(snap, ensure_ascii=False)[:900])

    grouped = roster.by_id()
    ids = list(grouped)
    checker.check(len(ids) >= 3, f"at least 3 distinct sub-agent ids appeared (got {len(ids)})")
    for agent_id, frames in grouped.items():
        states = [frame.get("state") for frame in frames]
        checker.check(
            states[0] == "spawned" and "running" in states and states[-1] == "finished",
            f"{agent_id}: {states[0]} -> running -> {states[-1]} ({len(frames)} snapshots)",
        )
    finished = [agent for agent in snap.get("agents", []) if agent.get("state") == "finished"]
    checker.check(len(finished) >= 3, f"three children finished on the snapshot ({len(finished)})")
    checker.check(
        all((agent.get("result") or "").strip() for agent in finished),
        "every finished child carries a non-empty result",
    )
    checker.check(
        all(len(agent.get("result") or "") <= 300 for agent in finished),
        "results respect the 300-character contract cap",
    )
    checker.check(snap.get("limit") == 8, f"snapshot limit is 8 ({snap.get('limit')})")
    checker.check(snap.get("running") == 0, f"nothing is running after the turn ({snap.get('running')})")
    checker.check(snap.get("tokens_included") is True, "tokens_included=true (child usage aggregated)")
    checker.check(
        int((snap.get("tokens") or {}).get("total") or 0) > 0,
        f"aggregated child tokens > 0 (total={(snap.get('tokens') or {}).get('total')})",
    )
    checker.check(
        all(agent.get("tools") == CHILD_TOOLS for agent in snap.get("agents", [])),
        f"every child session's real tool set is exactly {CHILD_TOOLS}",
    )
    checker.check(len(roster.terminal) == 1, f"turn had exactly one terminal event ({roster.terminal})")


def evaluate_limit(roster: Roster, snap: dict, checker: Checker) -> None:
    print(f"\n--- spawn attempts this turn: {roster.spawn_calls} ---")
    print(f"--- rejections ({len(roster.rejections)}) ---")
    for text in roster.rejections:
        print("  " + text.replace("\n", " ")[:320])
    print(f"\n--- peak concurrency: frames={roster.peak} GET /agents={roster.poller_peak} "
          f"over {roster.poller_samples} samples ---")

    checker.check(roster.spawn_calls >= 10, f"the model really attempted 10 spawns ({roster.spawn_calls})")
    checker.check(bool(roster.rejections), "at least one spawn was refused as a tool error")
    checker.check(
        all("limit" in text and "running:" in text for text in roster.rejections),
        "the refusal text names the limit and the live roster",
    )
    checker.check(roster.peak <= 8, f"peak running never exceeded 8 (peak={roster.peak})")
    checker.check(
        roster.poller_peak <= 8,
        f"GET /agents sampling also stayed <= 8 (peak={roster.poller_peak})",
    )
    checker.check(
        roster.spawn_calls <= 16,
        f"the refusal did not trigger a retry loop ({roster.spawn_calls} spawn calls for 10 asks)",
    )
    checker.check(len(roster.terminal) == 1, f"the turn still ended normally ({roster.terminal})")
    checker.check(snap.get("running") == 0, f"no child left running after the turn ({snap.get('running')})")
    leftover = [
        agent
        for agent in snap.get("agents", [])
        if agent.get("state") not in ("finished", "failed")
    ]
    checker.check(not leftover, f"every agent is terminal after the turn ({len(leftover)} open)")
    parent_ended = [
        agent for agent in snap.get("agents", []) if agent.get("error") == "parent turn ended"
    ]
    print(f"  (info) children failed by the parent-turn rule: {len(parent_ended)}")


def run_failed_child(base: str, timeout: float) -> dict:
    """A turn streams (so the parent exists) while we spawn a child that must time out in 2s."""
    holder: dict = {}

    def spawn_and_wait() -> None:
        time.sleep(1.0)
        status, body = internal(
            base,
            {
                "action": "spawn",
                "name": "fail-1",
                "task": "仔细读完 backend 目录下所有 .py 文件，逐个说明它们的作用，不少于 600 字",
                "timeout_seconds": 2,
            },
        )
        holder["spawn_status"] = status
        holder["spawn_body"] = body
        wait_status, waited = internal(
            base, {"action": "wait", "names": ["fail-1"], "timeout_seconds": 60}
        )
        holder["wait_status"] = wait_status
        holder["wait_body"] = waited
        try:
            holder["snapshot"] = snapshot(base, holder["session_id"])
        except Exception as exc:  # noqa: BLE001 - reported as a failed check
            holder["snapshot_error"] = str(exc)

    thread: threading.Thread | None = None
    roster = Roster()
    buffer = ""
    with httpx.Client(timeout=timeout) as client:
        with client.stream("POST", f"{base}/agent/stream", json={"prompt": TURN_SLOW}) as response:
            for chunk in response.iter_raw():
                buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed is None:
                        continue
                    roster.feed(parsed)
                    if parsed["event"] == "session" and thread is None:
                        holder["session_id"] = roster.session_id
                        thread = threading.Thread(
                            target=spawn_and_wait, name="failed-child", daemon=True
                        )
                        thread.start()
    if thread is not None:
        thread.join(timeout=180)
    holder["turn_terminal"] = roster.terminal
    return holder


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=420.0, help="per-turn stream timeout")
    parser.add_argument(
        "--skip-limit-turn",
        action="store_true",
        help="skip the 10-spawn turn (slow: one extra model turn)",
    )
    args = parser.parse_args()

    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    checker = Checker()

    env = dict(
        os.environ,
        AGENT_MODE="real",
        AGENTS_BACKEND_URL=base,
        SUBAGENT_LIMIT="8",
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    env.pop("AGENT_TOOLS", None)  # take the .env tool list, which includes mcp
    print(f"starting backend: mode=real on {base} (AGENTS_BACKEND_URL passed to the MCP server)")
    process = subprocess.Popen(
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
    try:
        health = wait_health(base)
        print(f"/health -> {json.dumps(health, ensure_ascii=False)}")
        checker.check(health.get("ok") is True, "/health ok=true")

        print("\n===== turn 1: spawn three sub-agents =====")
        roster = Roster()
        stream_turn(base, TURN_SPAWN3, args.timeout, roster)
        print("--- final assistant text ---")
        print(roster.answer[:900])
        snap = snapshot(base, roster.session_id)
        evaluate_spawn3(roster, snap, checker)

        if args.skip_limit_turn:
            print("\n===== turn 2: spawn ten sub-agents (SKIPPED) =====")
        else:
            print("\n===== turn 2: spawn ten sub-agents vs the limit =====")
            limit_roster = Roster()
            stream_turn(base, TURN_SPAWN10, args.timeout, limit_roster)
            print("--- final assistant text ---")
            print(limit_roster.answer[:900])
            limit_snap = snapshot(base, limit_roster.session_id)
            evaluate_limit(limit_roster, limit_snap, checker)

        print("\n===== turn 3: a child that cannot finish (2s timeout) =====")
        holder = run_failed_child(base, args.timeout)
        print(
            f"  spawn -> {holder.get('spawn_status')} "
            f"{json.dumps(holder.get('spawn_body'), ensure_ascii=False)[:300]}"
        )
        waited = holder.get("wait_body") or {}
        print(f"  wait  -> {holder.get('wait_status')} status={waited.get('status')}")
        spawned_id = ((holder.get("spawn_body") or {}).get("agent") or {}).get("id")
        failed = [
            agent
            for agent in (holder.get("snapshot") or {}).get("agents", [])
            if agent.get("id") == spawned_id
        ]
        print("  snapshot agent -> " + json.dumps(failed, ensure_ascii=False)[:400])
        checker.check(holder.get("spawn_status") == 200, "spawn with an explicit timeout returned 200")
        checker.check(bool(failed), "the failing child is in the snapshot")
        if failed:
            agent = failed[0]
            checker.check(agent.get("state") == "failed", f"state=failed ({agent.get('state')})")
            checker.check(bool(agent.get("error")), f"error is non-empty ({agent.get('error')!r})")
            checker.check("timeout" in (agent.get("error") or ""), "the error names the timeout")
            checker.check(
                agent.get("tools") == CHILD_TOOLS,
                f"its real tool set is {CHILD_TOOLS} ({agent.get('tools')})",
            )
        checker.check(waited.get("status") in ("finished", "timeout"), "wait_agents returned a status")
        checker.check(len(holder.get("turn_terminal") or []) == 1, "the hosting turn ended normally")
    finally:
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()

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
