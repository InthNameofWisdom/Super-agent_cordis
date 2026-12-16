"""End-to-end proof of contract §3.3 (AI asks the user, the same turn continues).

Boots the backend against a real model, asks a turn whose prompt *requires* the `ask_user` MCP
tool, plays the frontend (answer the `question` SSE frame over HTTP), then asserts:

  (a) the tool result the model saw carries the chosen option text,
  (b) the final answer of the *same* turn reflects that choice,
  (c) the turn has exactly one terminal event.

Exit code is non-zero on any failed check.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
TERMINAL = ("done", "error")

ASK_PROMPT = """请立刻调用 ask_user 工具向我提一个问题，然后等我的回答，不要自己编造答案。

工具名是 mcp，参数形状是：
{"action":"call","server":"ask","name":"ask_user","arguments":{"question":"...","header":"...","options":[{"label":"..."}]}}

这次必须提问的内容（原样使用）：
- header: 重启方式
- question: 需要重启应用，您希望怎么重启？
- options: [{"label":"我从 IDE 重启","description":"推荐"},{"label":"你来停旧进程并起新实例","description":"需要本地 MySQL"}]

拿到工具结果后，在回答的最后用一句话明确写出我选的是哪个选项。"""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(base: str, timeout: float = 120.0) -> dict:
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
    return {"event": name, "data": json.loads(body) if body else None, "raw": block}


def iter_live(response):
    buffer = ""
    for chunk in response.iter_raw():
        buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            parsed = parse_block(block)
            if parsed is not None:
                yield parsed
    if buffer.strip():
        parsed = parse_block(buffer)
        if parsed is not None:
            yield parsed


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str) -> bool:
        print(f"  [{'PASS' if ok else 'FAIL'}] {message}")
        if not ok:
            self.failures.append(message)
        return ok


def pick_label(question: dict, wanted: str) -> str:
    labels = [item.get("label") for item in (question.get("options") or []) if isinstance(item, dict)]
    if wanted and wanted in labels:
        return wanted
    return labels[0] if labels else ""


def run_turn(base: str, prompt: str, wanted_label: str, timeout: float) -> dict:
    """Stream one turn and act as the frontend: answer the question frame when it arrives."""
    events: list[dict] = []
    question_seen: dict = {}
    answer_result: dict = {}
    raw = b""
    buffer = ""
    session_id = ""
    with httpx.Client(timeout=timeout) as stream_client, httpx.Client(timeout=30.0) as answer_client:
        with stream_client.stream("POST", f"{base}/agent/stream", json={"prompt": prompt}) as response:
            for chunk in response.iter_raw():
                raw += chunk
                # Parse incrementally: we must answer the moment the question frame lands.
                buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed is None:
                        continue
                    events.append(parsed)
                    if parsed["event"] == "session":
                        session_id = parsed["data"]["session_id"]
                    elif parsed["event"] == "question" and not question_seen:
                        question_seen = parsed["data"]
                        chosen = pick_label(question_seen, wanted_label)
                        reply = answer_client.post(
                            f"{base}/agent/{session_id}/answer",
                            json={"question_id": question_seen["question_id"], "labels": [chosen], "custom": None},
                        )
                        answer_result = {"status": reply.status_code, "body": reply.json(), "chosen": chosen}
    return {
        "events": events,
        "question": question_seen,
        "answer": answer_result,
        "session_id": session_id,
        "raw": raw,
    }


def report_turn(turn: dict) -> None:
    for event in turn["events"]:
        data = json.dumps(event["data"], ensure_ascii=False)
        print(f"  {event['event']:<10} {data[:200]}")


def evaluate(turn: dict, checker: Checker) -> None:
    events = turn["events"]
    question = turn["question"]
    answer = turn["answer"]

    print("\n--- question frame (raw SSE) ---")
    raw_frames = [event["raw"] for event in events if event["event"] == "question"]
    for frame in raw_frames:
        print(frame)
    print(f"\n--- frontend answer -> {answer.get('status')} {json.dumps(answer.get('body'), ensure_ascii=False)}")

    checker.check(bool(question), "a question event arrived mid-turn")
    if question:
        checker.check(
            set(question) == {"question_id", "header", "question", "options", "multi_select", "allow_custom"},
            f"question frame carries exactly the contract fields ({sorted(question)})",
        )
        checker.check(str(question.get("question_id", "")).startswith("q-"), "question_id looks like q-…")
        checker.check(
            bool(question.get("options")) and "我从 IDE 重启" in [item["label"] for item in question["options"]],
            "question offers the options the model was told to use",
        )
    checker.check(answer.get("status") == 200, "POST /agent/{sid}/answer returned 200")
    if answer.get("body"):
        checker.check(answer["body"].get("ok") is True, "answer body ok=true")
        checker.check(
            answer["body"].get("answer", {}).get("labels") == [answer.get("chosen")],
            "answer body echoes the chosen label",
        )

    terminals = [event for event in events if event["event"] in TERMINAL]
    checker.check(len(terminals) == 1, f"turn has exactly one terminal event (got {len(terminals)})")
    checker.check(bool(events) and events[-1]["event"] in TERMINAL, "terminal event is the last frame")

    ends = [event["data"] for event in events if event["event"] == "tool_end"]
    mcp_ends = [item for item in ends if item.get("name") == "mcp"]
    checker.check(bool(mcp_ends), f"a tool_end for the mcp tool exists ({len(ends)} tool_end total)")
    chosen = answer.get("chosen") or ""
    if mcp_ends:
        print("\n--- tool result preview the model received ---")
        print(mcp_ends[0].get("preview", "")[:400])
        checker.check(
            chosen in (mcp_ends[0].get("preview") or ""),
            f"tool result carries the chosen option text ({chosen!r})",
        )
        checker.check(mcp_ends[0].get("is_error") is False, "tool result is not an error")

    deltas = [event["data"]["text"] for event in events if event["event"] == "delta"]
    final_text = "".join(deltas)
    # 「模型是否真的用了答案」只能看**工具结果之后**的增量：前半段很可能只是它回显提问内容
    # （含选项原文），拿它当证据会把"回显"误判成"确认"，反之按"后半段"切又会误判"说了但不在后半段"。
    after_tool: list[str] = []
    tool_returned = False
    for event in events:
        if event["event"] == "tool_end":
            tool_returned = True
            continue
        if tool_returned and event["event"] == "delta":
            after_tool.append(event["data"]["text"])
    after_text = "".join(after_tool)
    print("\n--- final assistant text ---")
    print(final_text[:900])
    print("--- text after the tool result ---")
    print(after_text[:600])
    checker.check(chosen in final_text, f"final answer mentions the choice ({chosen!r})")
    checker.check(
        chosen in after_text,
        "the answer produced after the tool result names the choice",
    )

    raw = turn["raw"]
    if raw:
        checker.check(b"\r\n" not in raw, "stream body uses LF only (no CRLF)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=300.0, help="per-turn stream timeout (seconds)")
    parser.add_argument("--attempts", type=int, default=2, help="retries when the model skips the tool")
    parser.add_argument("--label", default="我从 IDE 重启", help="option label to answer with")
    args = parser.parse_args()

    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    checker = Checker()

    # Real model only: mock/fake session stand-ins never call the MCP tool.
    env = dict(
        os.environ,
        AGENT_MODE="real",
        ASK_BACKEND_URL=base,
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    env.pop("AGENT_TOOLS", None)  # take the .env tool list, which includes `mcp`
    print(f"starting backend: mode=real on {base} (ASK_BACKEND_URL passed to the MCP server)")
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

        turn: dict = {}
        for attempt in range(1, args.attempts + 1):
            print(f"\n===== attempt {attempt}/{args.attempts} =====")
            turn = run_turn(base, ASK_PROMPT, args.label, args.timeout)
            report_turn(turn)
            if turn["question"]:
                break
            print("  (model did not call ask_user this attempt; retrying)")

        evaluate(turn, checker)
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
