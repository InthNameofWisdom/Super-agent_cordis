"""End-to-end SSE contract check: boots uvicorn, streams a real turn, asserts the contract."""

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


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(base: str, timeout: float = 90.0) -> dict:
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


def iter_live(response, stats: dict | None = None):
    """Yield parsed events from a streaming response, remembering the raw bytes."""
    buffer = ""
    raw = b""
    for chunk in response.iter_raw():
        raw += chunk
        if stats is not None:
            stats["raw"] = raw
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

    def check(self, ok: bool, message: str) -> None:
        print(f"  [{'PASS' if ok else 'FAIL'}] {message}")
        if not ok:
            self.failures.append(message)


def stream_turn(client: httpx.Client, base: str, prompt: str, session_id: str | None = None):
    payload: dict = {"prompt": prompt}
    if session_id:
        payload["session_id"] = session_id
    events: list[dict] = []
    stats: dict = {}
    started = time.monotonic()
    with client.stream("POST", f"{base}/agent/stream", json=payload, timeout=120.0) as response:
        headers = {
            "status": response.status_code,
            "content_type": response.headers.get("content-type", ""),
            "cache_control": response.headers.get("cache-control", ""),
            "x_accel_buffering": response.headers.get("x-accel-buffering", ""),
        }
        for event in iter_live(response, stats):
            event["t"] = round(time.monotonic() - started, 3)
            events.append(event)
    headers["raw"] = stats.get("raw", b"")
    return events, headers


def report(events: list[dict], headers: dict, checker: Checker, label: str, expect_tools: bool = True) -> None:
    print(f"\n--- {label}: {len(events)} events ---")
    for event in events:
        data = json.dumps(event["data"], ensure_ascii=False)
        print(f"  +{event['t']:>7.3f}s {event['event']:<9} {data[:110]}")

    checker.check(bool(events), f"{label}: stream produced events")
    if not events:
        return
    checker.check(events[0]["event"] == "session", f"{label}: first event is session")
    checker.check(isinstance(events[0]["data"].get("session_id"), str), f"{label}: session event carries session_id")
    terminals = [event for event in events if event["event"] in TERMINAL]
    checker.check(len(terminals) == 1, f"{label}: exactly one terminal event (got {len(terminals)})")
    checker.check(events[-1]["event"] in TERMINAL, f"{label}: last event is done|error (got {events[-1]['event']})")
    if terminals:
        last = terminals[-1]
        checker.check(last is events[-1], f"{label}: terminal event is the final event")
        if last["event"] == "done":
            checker.check(
                last["data"].get("stop_reason") in ("settled", "aborted", "timeout"),
                f"{label}: stop_reason valid ({last['data'].get('stop_reason')})",
            )
        else:
            checker.check(
                last["data"].get("code") in ("sdk_error", "busy", "internal"),
                f"{label}: error code valid ({last['data'].get('code')})",
            )
        tail = events[events.index(last) + 1 :]
        checker.check(not tail, f"{label}: nothing follows the terminal event ({len(tail)} trailing)")

    deltas = [event["data"]["text"] for event in events if event["event"] == "delta"]
    checker.check(any(text.strip() for text in deltas), f"{label}: at least one non-empty delta ({len(deltas)} deltas)")

    starts = [event["data"] for event in events if event["event"] == "tool_start"]
    ends = [event["data"] for event in events if event["event"] == "tool_end"]
    if expect_tools:
        checker.check(bool(starts) and bool(ends), f"{label}: tool_start/tool_end present ({len(starts)}/{len(ends)})")
    if starts and ends:
        # A real model may run tool calls in parallel, so end order need not match start order.
        start_ids = [item["id"] for item in starts]
        end_ids = [item["id"] for item in ends]
        orphan = [item for item in end_ids if item not in start_ids]
        unclosed = [item for item in start_ids if item not in end_ids]
        aborted = any(
            event["event"] == "done" and event["data"].get("stop_reason") == "aborted" for event in events
        )
        checker.check(not orphan, f"{label}: every tool_end id has its tool_start (orphan={orphan})")
        checker.check(
            aborted or not unclosed,
            f"{label}: every tool_start is closed (unclosed={unclosed})",
        )
        checker.check(all(item["id"] for item in starts), f"{label}: tool_start ids are non-empty")
        checker.check(all(len(item["preview"]) <= 500 for item in ends), f"{label}: tool_end preview <= 500 chars")

    if headers.get("raw"):
        raw = headers["raw"]
        checker.check(b"\r\n" not in raw, f"{label}: stream body uses LF only (no CRLF)")
        checker.check(raw.startswith(b"event: session\ndata: "), f"{label}: first frame is 'event: session' + one data line")

    bad_format = [
        event["event"]
        for event in events
        if len([line for line in event["raw"].split("\n") if line.startswith("data:")]) != 1
        or "\\u" in event["raw"]
    ]
    checker.check(not bad_format, f"{label}: every event is one data line of unescaped JSON (bad={bad_format})")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default=os.getenv("AGENT_MODE", "mock"), choices=["mock", "fake", "real"])
    parser.add_argument("--reuse", action="store_true", help="reuse a server already listening on --port")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--expect-tools",
        choices=["auto", "yes", "no"],
        default="auto",
        help="auto = yes for mock/fake, no for real (a real model may answer without calling a tool)",
    )
    args = parser.parse_args()

    expect_tools = args.mode != "real" if args.expect_tools == "auto" else args.expect_tools == "yes"
    checker = Checker()
    port = args.port or free_port()
    base = f"http://127.0.0.1:{port}"
    process: subprocess.Popen | None = None

    if not args.reuse:
        env = dict(
            os.environ,
            AGENT_MODE=args.mode,
            PYTHONIOENCODING="utf-8",
            PYTHONUNBUFFERED="1",
            MOCK_CHUNK_DELAY_SECONDS=os.getenv("MOCK_CHUNK_DELAY_SECONDS", "0.12"),
        )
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
        print(f"started uvicorn pid={process.pid} mode={args.mode} on {base}")

    try:
        health = wait_health(base)
        print(f"/health -> {json.dumps(health, ensure_ascii=False)}")
        checker.check(health.get("ok") is True, "/health ok=true")
        # Contract v1.5 §3.6: /health also carries the Cordis bridge state (off by default).
        checker.check(
            set(health) == {"ok", "sdk_version", "provider", "cordis"},
            f"/health keys == {sorted(health)}",
        )
        checker.check(
            health.get("cordis") == {"enabled": False, "backend": None},
            f"/health cordis off by default == {health.get('cordis')}",
        )

        with httpx.Client() as client:
            models = client.get(f"{base}/models", timeout=60.0)
            print(f"/models -> {models.status_code} {models.text[:160]}")
            checker.check(models.status_code == 200, "/models returns 200")

            events, headers = stream_turn(client, base, "列出当前目录的文件")
            report(events, headers, checker, "turn 1", expect_tools)
            checker.check("text/event-stream" in headers["content_type"], "content-type is text/event-stream")
            checker.check(headers["cache_control"] == "no-cache", "cache-control is no-cache")
            checker.check(headers["x_accel_buffering"] == "no", "x-accel-buffering is no")
            checker.check(headers["status"] == 200, "stream status is 200")
            session_id = events[0]["data"]["session_id"]

            events2, headers2 = stream_turn(client, base, "继续", session_id)
            report(events2, headers2, checker, "turn 2 (same session)", expect_tools)
            checker.check(
                events2[0]["data"] == {"session_id": session_id, "created": False},
                "turn 2 reports created=false for the reused session",
            )

            busy_events: list[dict] = []
            busy_started = threading.Event()

            def consume_foreground() -> None:
                with httpx.Client() as stream_client:
                    with stream_client.stream(
                        "POST",
                        f"{base}/agent/stream",
                        json={"prompt": "并发", "session_id": session_id},
                        timeout=120.0,
                    ) as response:
                        for event in iter_live(response):
                            busy_events.append(event)
                            busy_started.set()

            worker = threading.Thread(target=consume_foreground, name="sse-consumer")
            worker.start()
            busy_started.wait(timeout=30.0)
            time.sleep(0.3)
            state = client.get(f"{base}/agent/{session_id}/state", timeout=30.0)
            second = client.post(f"{base}/agent/stream", json={"prompt": "并发", "session_id": session_id}, timeout=30.0)
            print("\n--- concurrency ---")
            print(f"  second POST while streaming -> {second.status_code} {second.text[:90]}")
            print(f"  state while streaming -> {state.status_code} busy={state.json().get('busy')}")
            checker.check(second.status_code == 409, f"second POST while streaming returns 409 (got {second.status_code})")
            checker.check(
                second.headers.get("content-type", "").startswith("application/json"),
                "409 is JSON, not SSE",
            )
            checker.check(second.json() == {"detail": "session busy"}, '409 body is {"detail":"session busy"}')
            checker.check(state.json().get("busy") is True, "state reports busy=true while streaming")
            abort = client.post(f"{base}/agent/{session_id}/abort", timeout=30.0)
            print(f"  abort -> {abort.status_code} {abort.text[:80]}")
            checker.check(abort.status_code == 200, "abort returns 200")
            worker.join(timeout=60.0)
            checker.check(not worker.is_alive(), "aborted stream closed")

            terminals = [event for event in busy_events if event["event"] in TERMINAL]
            print(
                f"  aborted stream: {len(busy_events)} events, terminal="
                f"{terminals[-1]['event'] if terminals else None} {terminals[-1]['data'] if terminals else ''}"
            )
            checker.check(len(terminals) == 1, "aborted stream has exactly one terminal event")
            checker.check(busy_events[-1]["event"] in TERMINAL, "aborted stream ends with a terminal event")
            if terminals and terminals[-1]["event"] == "done":
                checker.check(
                    terminals[-1]["data"].get("stop_reason") in ("aborted", "settled"),
                    f"aborted stream stop_reason={terminals[-1]['data'].get('stop_reason')}",
                )

            after_events, after_headers = stream_turn(client, base, "恢复", session_id)
            report(after_events, after_headers, checker, "turn 3 (after abort)", expect_tools)
            checker.check(after_events[-1]["event"] == "done", "session still usable after abort")

            deleted = client.delete(f"{base}/agent/{session_id}", timeout=30.0)
            gone = client.get(f"{base}/agent/{session_id}/state", timeout=30.0)
            print(f"\n--- DELETE /agent/{session_id} -> {deleted.status_code}; state after delete -> {gone.status_code} ---")
            checker.check(deleted.status_code == 200, "DELETE closes the session")
            checker.check(gone.status_code == 404, "state after delete is 404")
    finally:
        if process is not None:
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