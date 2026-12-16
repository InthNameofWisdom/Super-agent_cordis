"""End-to-end proof of contract §3.7 (v1.6) + §3.8 (v1.7): session history, deletion, retention.

Boots the backend against the real model and proves, with a live model, that:

  (a) a turn creates a session whose title is the truncated first user message;
  (b) a second session lands on top of the list (updated_at descending);
  (c) killing and restarting the backend keeps BOTH sessions listed (real persistence);
  (d) reopening one of them with the same session_id answers GET /state with
      resumed_from_file=true AND the model still knows what it was told before the restart;
  (e) PATCH renames it and GET /sessions follows;
  (f) GET /agent/{id}/messages hands back the whole history, even when it comes from the file;
  (g) DELETE /sessions/{id} drops the ledger row AND the jsonl, and a second DELETE is a 404;
  (h) POST /sessions/prune refuses 0 with a 422, keeps the fresh sessions, and sweeps an old
      orphan jsonl (a file on disk that no ledger row claims).

Exit code is non-zero on any failed check.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import subprocess
import sys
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
    raise SystemExit("server did not become healthy: " + str(last))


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


class Turn:
    """One streamed turn: the session id it ran on and the assistant text it produced."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.created: bool | None = None
        self.text = ""
        self.terminal: list[dict] = []

    def feed(self, parsed: dict) -> None:
        if parsed["event"] == "session":
            self.session_id = parsed["data"]["session_id"]
            self.created = parsed["data"].get("created")
        elif parsed["event"] == "delta":
            self.text += parsed["data"].get("text") or ""
        elif parsed["event"] in TERMINAL:
            self.terminal.append(parsed)


def stream_turn(base: str, prompt: str, timeout: float, session_id: str | None = None) -> Turn:
    turn = Turn()
    payload: dict = {"prompt": prompt}
    if session_id:
        payload["session_id"] = session_id
    buffer = ""
    with httpx.Client(timeout=timeout) as client:
        with client.stream("POST", base + "/agent/stream", json=payload) as response:
            if response.status_code != 200:
                response.read()
                raise SystemExit("stream failed: " + str(response.status_code) + " " + response.text[:400])
            for chunk in response.iter_raw():
                buffer = (buffer + chunk.decode("utf-8")).replace("\r\n", "\n")
                while "\n\n" in buffer:
                    block, buffer = buffer.split("\n\n", 1)
                    parsed = parse_block(block)
                    if parsed is not None:
                        turn.feed(parsed)
    return turn


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, message: str) -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if not ok:
            self.failures.append(message)
        return ok


def expected_title(prompt: str, limit: int = 40) -> str:
    cleaned = " ".join(prompt.split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


def sessions(base: str) -> dict:
    return httpx.get(base + "/sessions", timeout=20.0).json()


def brief(body: dict) -> str:
    rows = [
        {
            "session_id": item["session_id"],
            "title": item["title"],
            "message_count": item["message_count"],
            "active": item["active"],
            "updated_at": item["updated_at"],
            "session_file": Path(item["session_file"]).name if item.get("session_file") else None,
        }
        for item in body.get("sessions", [])
    ]
    return json.dumps(
        {
            "sessions": rows,
            "session_dir": body.get("session_dir"),
            "dir_exists": body.get("dir_exists"),
            # Contract §3.8: the UI needs both to render "N 条 · x MB · 30 天后自动清理".
            "retention_days": body.get("retention_days"),
            "total_bytes": body.get("total_bytes"),
        },
        ensure_ascii=False,
    )


def start_backend(port: int, env: dict) -> subprocess.Popen:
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


def stop_backend(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=float, default=420.0, help="per-turn stream timeout")
    args = parser.parse_args()

    port = args.port or free_port()
    base = "http://127.0.0.1:" + str(port)
    checker = Checker()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    session_dir = ROOT / ".sessions" / ("verify-" + stamp)
    number = str(random.randint(1000, 9999))

    prompt_a = (
        "请记住下面这个数字，我后面还会问你：" + number + "。这一轮只需要回复“已记住”三个字，"
        "不要调用任何工具，也不要解释。"
    )
    prompt_b = "这一轮只回复“你好”两个字，不要调用任何工具，也不要解释。"
    prompt_recall = "我上一轮让你记住的数字是多少？只回答数字本身，不要调用任何工具，不要解释。"

    env = dict(
        os.environ,
        AGENT_MODE="real",
        SESSION_PERSIST="1",
        SESSION_DIR=str(session_dir),
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
    )
    env.pop("AGENT_TOOLS", None)

    print("SESSION_DIR=" + str(session_dir))
    print("starting backend: mode=real on " + base)
    process = start_backend(port, env)
    try:
        health = wait_health(base)
        print("/health -> " + json.dumps(health, ensure_ascii=False))
        checker.check(health.get("ok") is True, "/health ok=true")

        print("\n===== turn A: a brand-new session remembers " + number + " =====")
        turn_a = stream_turn(base, prompt_a, args.timeout)
        print("  session=" + str(turn_a.session_id) + " created=" + str(turn_a.created))
        print("  assistant: " + (turn_a.text or "")[:200])
        sid_a = turn_a.session_id or ""
        checker.check(bool(sid_a), "turn A returned a session id")
        checker.check(len(turn_a.terminal) == 1, "turn A ended with exactly one terminal event")

        listing = sessions(base)
        print("GET /sessions -> " + brief(listing))
        row_a = next((item for item in listing.get("sessions", []) if item["session_id"] == sid_a), None)
        checker.check(row_a is not None, "session A is listed")
        if row_a is not None:
            checker.check(
                row_a["title"] == expected_title(prompt_a),
                "title is the truncated first user message (" + repr(row_a["title"]) + ")",
            )
            checker.check(row_a["active"] is True, "session A is active (in memory)")
            checker.check(
                bool(row_a.get("session_file")) and Path(row_a["session_file"]).is_file(),
                "session A has a real jsonl on disk: " + str(row_a.get("session_file")),
            )
            checker.check(row_a["message_count"] >= 2, "message_count grew (" + str(row_a["message_count"]) + ")")
        checker.check(listing.get("dir_exists") is True, "session_dir exists")
        checker.check(
            listing.get("retention_days") == 30,
            "GET /sessions reports retention_days=30 (contract 3.8): " + str(listing.get("retention_days")),
        )
        checker.check(
            isinstance(listing.get("total_bytes"), int) and listing["total_bytes"] > 0,
            "GET /sessions reports total_bytes=" + str(listing.get("total_bytes")),
        )

        print("\n===== turn B: a second session lands on top =====")
        turn_b = stream_turn(base, prompt_b, args.timeout)
        print("  session=" + str(turn_b.session_id) + " created=" + str(turn_b.created))
        sid_b = turn_b.session_id or ""
        listing = sessions(base)
        print("GET /sessions -> " + brief(listing))
        ids = [item["session_id"] for item in listing.get("sessions", [])]
        checker.check(len(ids) == 2, "two sessions are listed (" + str(len(ids)) + ")")
        checker.check(ids[:2] == [sid_b, sid_a], "newest first: " + str(ids))

        print("\n===== restart the backend process =====")
        stop_backend(process)
        print("  stopped; starting a fresh process on the same SESSION_DIR")
        process = start_backend(port, env)
        wait_health(base)
        listing = sessions(base)
        print("GET /sessions after restart -> " + brief(listing))
        ids_after = [item["session_id"] for item in listing.get("sessions", [])]
        checker.check(sorted(ids_after) == sorted([sid_a, sid_b]), "both sessions are still listed after a restart")
        checker.check(
            all(item["active"] is False for item in listing.get("sessions", [])),
            "nothing is in memory after the restart (all recoverable from files)",
        )

        print("\n===== history of A read straight from its file (no resume yet) =====")
        response = httpx.get(base + "/agent/" + sid_a + "/messages", timeout=120.0)
        body = response.json()
        roles = [item["role"] for item in body.get("messages", [])]
        print("GET /agent/" + sid_a + "/messages -> " + str(response.status_code) + " roles=" + str(roles))
        print("  first message: " + repr((body.get("messages") or [{}])[0].get("text", ""))[:160])
        checker.check(response.status_code == 200, "messages of a cold session are readable (200)")
        checker.check(len(roles) >= 2, "the transcript has at least two turns (" + str(len(roles)) + ")")
        checker.check(
            (body.get("messages") or [{}])[0].get("text", "") == prompt_a,
            "the first user message came back from the file",
        )

        print("\n===== resume A: same session_id, model must still know " + number + " =====")
        turn_again = stream_turn(base, prompt_recall, args.timeout, session_id=sid_a)
        answer = turn_again.text or ""
        print("  session=" + str(turn_again.session_id) + " created=" + str(turn_again.created))
        print("  assistant: " + answer[:300])
        checker.check(turn_again.session_id == sid_a, "the resumed turn kept the same session id")
        checker.check(turn_again.created is False, "the session event says created=false for a resumed one")
        state = httpx.get(base + "/agent/" + sid_a + "/state", timeout=30.0).json()
        print("GET /agent/" + sid_a + "/state -> resumed_from_file=" + str(state.get("resumed_from_file"))
              + " message_count=" + str(state.get("message_count")))
        checker.check(state.get("resumed_from_file") is True, "state.resumed_from_file is true")
        compact = re.sub(r"[\s,，.。]", "", answer)
        checker.check(
            number in compact,
            "the model answered the number it was told before the restart (" + number + ")",
        )

        print("\n===== PATCH renames the session =====")
        before = sessions(base)
        title_before = next(item["title"] for item in before["sessions"] if item["session_id"] == sid_a)
        new_title = "我改的名字-" + number
        patched = httpx.patch(base + "/sessions/" + sid_a, json={"title": new_title}, timeout=20.0)
        print("PATCH /sessions/" + sid_a + " -> " + str(patched.status_code) + " " + json.dumps(patched.json(), ensure_ascii=False))
        checker.check(patched.status_code == 200, "PATCH returned 200")
        checker.check(patched.json().get("title") == new_title, "PATCH echoed the new title")
        after = sessions(base)
        title_after = next(item["title"] for item in after["sessions"] if item["session_id"] == sid_a)
        print("title before=" + repr(title_before) + " after=" + repr(title_after))
        checker.check(title_after == new_title, "GET /sessions follows the rename")

        print("\n===== the whole history of A, as the frontend rebuilds it =====")
        final = httpx.get(base + "/agent/" + sid_a + "/messages", timeout=120.0).json()
        rows = [(item["role"], (item.get("text") or "")[:70]) for item in final.get("messages", [])]
        for role, text in rows:
            print("  " + role + ": " + text)
        checker.check(len(rows) >= 4, "four rounds are in the transcript (" + str(len(rows)) + ")")
        checker.check([row[0] for row in rows][-2:] == ["user", "assistant"], "it ends on a finished round")
        print("\n===== DELETE /sessions/<id>: drop the ledger row and the jsonl =====")
        file_b = next(
            (item.get("session_file") for item in after["sessions"] if item["session_id"] == sid_b),
            None,
        )
        deleted = httpx.delete(base + "/sessions/" + sid_b, timeout=30.0)
        print("DELETE /sessions/" + sid_b + " -> " + str(deleted.status_code) + " " + json.dumps(deleted.json(), ensure_ascii=False))
        checker.check(deleted.status_code == 200, "DELETE returned 200")
        body = deleted.json()
        checker.check(body.get("session_id") == sid_b, "DELETE echoed the session id")
        checker.check(
            bool(file_b) and body.get("deleted_files") == [file_b],
            "deleted_files names the transcript: " + str(body.get("deleted_files")),
        )
        checker.check(
            bool(file_b) and not Path(file_b).exists(),
            "the jsonl is really gone from disk: " + str(file_b),
        )
        checker.check("warnings" not in body, "no warning when the file came off the disk cleanly")
        listing_after_delete = sessions(base)
        ids_after_delete = [item["session_id"] for item in listing_after_delete.get("sessions", [])]
        checker.check(
            sid_b not in ids_after_delete and sid_a in ids_after_delete,
            "the deleted session is no longer listed, the other one still is: " + str(ids_after_delete),
        )
        again = httpx.delete(base + "/sessions/" + sid_b, timeout=30.0)
        print("DELETE again -> " + str(again.status_code) + " " + json.dumps(again.json(), ensure_ascii=False))
        checker.check(again.status_code == 404, "a second DELETE of the same id is a 404")

        print("\n===== POST /sessions/prune: retention window + orphan transcripts =====")
        zero = httpx.post(base + "/sessions/prune", json={"older_than_days": 0}, timeout=30.0)
        print("POST /sessions/prune {older_than_days: 0} -> " + str(zero.status_code) + " " + zero.text[:200])
        checker.check(zero.status_code == 422, "older_than_days=0 is refused with a 422")
        # An orphan: a transcript on disk that no ledger row claims, older than the cutoff.
        orphan = session_dir / "orphan-old.jsonl"
        orphan.write_text("{}\n", encoding="utf-8")
        old_stamp = time.time() - 40 * 86400
        os.utime(orphan, (old_stamp, old_stamp))
        pruned = httpx.post(base + "/sessions/prune", json={}, timeout=60.0)
        print("POST /sessions/prune {} -> " + str(pruned.status_code) + " " + json.dumps(pruned.json(), ensure_ascii=False))
        checker.check(pruned.status_code == 200, "prune returned 200")
        prune_body = pruned.json()
        checker.check(
            prune_body.get("retention_days") == 30,
            "prune defaults to SESSION_RETENTION_DAYS=30 (" + str(prune_body.get("retention_days")) + ")",
        )
        checker.check(
            abs(int(prune_body.get("cutoff") or 0) - (time.time() - 30 * 86400)) <= 120,
            "cutoff is now - 30 days (" + str(prune_body.get("cutoff")) + ")",
        )
        checker.check(prune_body.get("removed") == [], "a fresh session is NOT pruned")
        checker.check(prune_body.get("skipped_active") == [], "nothing was streaming, so nothing was skipped")
        checker.check(
            not orphan.exists() and int(prune_body.get("removed_files") or 0) >= 1,
            "the old orphan jsonl was swept (removed_files=" + str(prune_body.get("removed_files")) + ")",
        )
        final_listing = sessions(base)
        checker.check(
            any(item["session_id"] == sid_a for item in final_listing.get("sessions", [])),
            "the surviving session is still listed after the prune",
        )
        checker.check(
            isinstance(final_listing.get("total_bytes"), int) and final_listing["total_bytes"] >= 0,
            "GET /sessions still reports total_bytes=" + str(final_listing.get("total_bytes")),
        )
    finally:
        stop_backend(process)

    print()
    print("session dir kept for inspection: " + str(session_dir))
    if checker.failures:
        print("FAILED " + str(len(checker.failures)) + " check(s):")
        for item in checker.failures:
            print("  - " + item)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
