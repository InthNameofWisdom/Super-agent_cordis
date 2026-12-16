"""Multi-turn small-context run: does compaction ever reduce context?"""

from __future__ import annotations

import json
import sys
import time

import httpx

from compact_probe import parse_sse

PROMPTS = [
    "用 read 工具读取 docs/sse-contract.md 全文，然后用一句话总结它。",
    "用 read 工具读取 docs/sdk-notes.md 全文，然后用一句话总结它。",
    "用 read 工具读取 README.md 全文，然后用一句话总结它。",
]


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8010"
    with httpx.Client(base_url=base, timeout=900) as client:
        session_id = None
        for index, prompt in enumerate(PROMPTS, start=1):
            started = time.time()
            body = {"prompt": prompt}
            if session_id:
                body["session_id"] = session_id
            events = parse_sse(client.post("/agent/stream", json=body).text)
            session_id = session_id or events[0]["data"]["session_id"]
            marks = [e["data"] for e in events if e["event"] == "compaction"]
            stats = client.get(f"/agent/{session_id}/stats").json()
            print(
                f"turn {index}: {time.time() - started:.1f}s compaction_events={len(marks)} "
                f"context={json.dumps(stats['context'])} messages={json.dumps(stats['messages'])}"
            )
            if index == 2:
                probe = client.post(f"/agent/{session_id}/compact", json={"instructions": "保留文件清单"})
                print("  mid compact:", json.dumps(probe.json(), ensure_ascii=False))
        before = client.get(f"/agent/{session_id}/stats").json()
        print("stats before:", json.dumps(before, ensure_ascii=False))
        started = time.time()
        compact = client.post(
            f"/agent/{session_id}/compact", json={"instructions": "保留关键结论与文件清单"}
        )
        print(f"POST /compact {compact.status_code} in {time.time() - started:.1f}s")
        print("compact:", json.dumps(compact.json(), ensure_ascii=False))
        after = client.get(f"/agent/{session_id}/stats").json()
        print("stats after:", json.dumps(after, ensure_ascii=False))
        again = client.post(f"/agent/{session_id}/compact", json={"instructions": "再压一次"})
        print("compact#2:", json.dumps(again.json(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
