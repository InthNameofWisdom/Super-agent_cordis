"""In-memory session, several turns: raw compaction payloads after every turn."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import super_sdk

ROOT = Path(__file__).resolve().parents[1]
MODELS = ROOT / "backend" / "models.local.json"


async def run_turn(session, prompt: str, compact_raw: list[str]) -> None:
    async def pump() -> None:
        async for event in session.events():
            kind = event.type if isinstance(getattr(event, "type", None), str) else ""
            if "compact" in kind:
                compact_raw.append(kind + " " + repr(event)[:300])
            if kind in ("agent_settled", "agent_end"):
                return

    task = asyncio.create_task(pump())
    await session.prompt(prompt)
    await asyncio.wait_for(task, timeout=600)


async def main() -> int:
    provider = sys.argv[1] if len(sys.argv) > 1 else "local-demo-smallctx"
    prompts = [
        "用 read 读取 docs/sse-contract.md 全文，一句话总结。",
        "用 read 读取 docs/sdk-notes.md 全文，一句话总结。",
        "用 read 读取 README.md 全文，一句话总结。",
        "用 read 读取 CURRENT_MEMORY.md 全文，一句话总结。",
    ]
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
        for index, prompt in enumerate(prompts, start=1):
            compact_raw: list[str] = []
            await run_turn(session, prompt, compact_raw)
            stats = await session.session_stats()
            print(
                f"turn {index}: messages={stats['totalMessages']} "
                f"toolResults={stats['toolResults']} context={stats['contextUsage']}"
            )
            for line in compact_raw:
                print("   ", line[:300])
        print("=== manual compact ===")
        print(json.dumps(await session.compact("保留文件清单"), ensure_ascii=False, default=str))
        stats = await session.session_stats()
        print("after:", stats["contextUsage"], "messages:", stats["totalMessages"])
    finally:
        await session.aclose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
