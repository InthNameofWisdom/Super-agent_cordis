"""Live probe for v1.2 usage/compaction: real turns over HTTP, then POST /compact."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

import httpx


def parse_sse(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        name: str | None = None
        data: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:") :].lstrip())
        if name is None:
            continue
        body = "".join(data)
        events.append({"event": name, "data": json.loads(body) if body else None})
    return events


def turn(client: httpx.Client, prompt: str, session_id: str | None) -> tuple[str, list[dict[str, Any]]]:
    body: dict[str, Any] = {"prompt": prompt}
    if session_id:
        body["session_id"] = session_id
    response = client.post("/agent/stream", json=body, timeout=900)
    response.raise_for_status()
    events = parse_sse(response.text)
    sid = session_id or events[0]["data"]["session_id"]
    return sid, events


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8010")
    parser.add_argument("--target-percent", type=float, default=70.0)
    parser.add_argument("--max-turns", type=int, default=3)
    parser.add_argument("--instructions", default="保留关键结论与文件清单")
    args = parser.parse_args()

    prompts = [
        "请用 read 工具完整读取 docs/sse-contract.md 与 docs/sdk-notes.md 的全部内容（必要时继续 offset），"
        "然后逐节复述这两份文档的结构要点。",
        "请用 read 工具完整读取 README.md、CURRENT_MEMORY.md 以及 frontend/src/App.vue 的全部内容，"
        "然后逐条说明它们各自描述了工程的哪些部分。",
        "请用 read 工具完整读取 backend/app/main.py 与 backend/app/sdk_bridge.py 的全部内容，"
        "逐条列出其中的函数与端点。",
    ]

    with httpx.Client(base_url=args.base) as client:
        health = client.get("/health").json()
        print("health:", json.dumps(health, ensure_ascii=False))
        session_id: str | None = None
        compaction_events = 0
        for index in range(min(args.max_turns, len(prompts))):
            started = time.time()
            session_id, events = turn(client, prompts[index], session_id)
            names = [event["event"] for event in events]
            compaction_events += names.count("compaction")
            for event in events:
                if event["event"] == "compaction":
                    print("  compaction frame:", json.dumps(event["data"], ensure_ascii=False))
            stats = client.get(f"/agent/{session_id}/stats").json()
            print(
                f"turn {index + 1}: {time.time() - started:.1f}s events={len(events)} "
                f"compaction={names.count('compaction')} context={json.dumps(stats['context'])} "
                f"tokens={json.dumps(stats['tokens'])}"
            )
            if stats["context"]["percent"] >= args.target_percent:
                break

        before = client.get(f"/agent/{session_id}/stats").json()
        print("stats before compact:", json.dumps(before, ensure_ascii=False))
        started = time.time()
        compact = client.post(
            f"/agent/{session_id}/compact",
            json={"instructions": args.instructions},
            timeout=900,
        )
        print(f"POST /compact -> {compact.status_code} in {time.time() - started:.1f}s")
        print("compact body:", json.dumps(compact.json(), ensure_ascii=False))
        after = client.get(f"/agent/{session_id}/stats").json()
        print("stats after compact:", json.dumps(after, ensure_ascii=False))
        print("compaction events seen in streams:", compaction_events)
        auto = client.post(f"/agent/{session_id}/auto-compaction", json={"enabled": False})
        print("POST /auto-compaction false ->", json.dumps(auto.json(), ensure_ascii=False))
        back = client.post(f"/agent/{session_id}/auto-compaction", json={"enabled": True})
        print("POST /auto-compaction true  ->", json.dumps(back.json(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
