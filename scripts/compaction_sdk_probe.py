"""Direct-SDK probe: raw compaction event payloads, compact() return, raw stats."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import super_sdk

ROOT = Path(__file__).resolve().parents[1]
MODELS = Path(__file__).resolve().parents[1] / "backend" / "models.local.json"


async def main() -> int:
    provider = sys.argv[1] if len(sys.argv) > 1 else "local-demo-smallctx"
    prompt = (
        sys.argv[2]
        if len(sys.argv) > 2
        else "请用 read 工具完整读取 docs/sse-contract.md 全文（必要时继续 offset），然后逐节复述结构。"
    )
    session = await super_sdk.Session.create(
        cwd=str(ROOT),
        models_file=str(MODELS),
        provider=provider,
        model="qwen3.8-27b",
        api_key="local-no-key",
        tools=["read"],
        no_context_files=True,
        event_capacity=4096,
    )
    try:
        raw_events: list[str] = []

        async def pump() -> None:
            async for event in session.events():
                kind = event.type if isinstance(getattr(event, "type", None), str) else ""
                if "compact" in kind or kind in ("agent_settled", "agent_end"):
                    payload = event.get("data", event) if hasattr(event, "get") else event
                    raw_events.append(kind + " " + json.dumps(payload, ensure_ascii=False, default=str))
                if kind == "agent_settled":
                    return

        task = asyncio.create_task(pump())
        await session.prompt(prompt)
        await asyncio.wait_for(task, timeout=600)
        print("=== compaction-related events (raw) ===")
        for line in raw_events:
            print(line[:400])
        before = await session.session_stats()
        print("=== raw session_stats (before) ===")
        print(json.dumps(before, ensure_ascii=False, default=str))
        print("=== compact() return ===")
        print(json.dumps(await session.compact("保留关键结论与文件清单"), ensure_ascii=False, default=str))
        after = await session.session_stats()
        print("=== raw session_stats (after) ===")
        print(json.dumps(after, ensure_ascii=False, default=str))
        state = await session.state()
        print("=== state.auto_compaction_enabled ===", getattr(state, "auto_compaction_enabled", "MISSING"))
    finally:
        await session.aclose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
