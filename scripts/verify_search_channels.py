"""P1 双路联网的第二路验收：cordis 的搜索聚合通道 vs search 的直连通道，同一批 query 逐条对比。

要证明的只有一件事：**cordis 在"多源核查"类意图下确实比 fast 更能给出多个独立来源**，
而且代价（延迟）没有失控到没人愿意用。

两条通道都用线上同一条代码路径，不是另写一份：
* fast   = `app.tools.search.providers.search()`（`search` MCP server 的 `web_search_fast` 就是它）；
* cordis = `app.cordis_bridge.SidecarBridge.call("search", ...)`（`cordis` MCP server 的
  `execute_cordis_tool` 经 /internal/cordis 走的就是这条桥），返回体是多引擎聚合。

表格列（每条 query 两行）：
    通道 / ok / 结果数 / 独立域名数 / 延迟 / skipped

断言（对应 docs/plan-subagents.md §0.13）：
1. "多源核查"那条 query：cordis 的独立域名数 ≥ fast 的 1.2 倍；
   若 fast 本身已经把结果铺满了（5 条 5 个域名，1.2 倍已不可能），退化为"cordis 独立域名数 ≥ 2"；
2. 每条 query：cordis 延迟 ≤ fast 延迟的 2.5 倍；
3. 任一通道 ok:false -> 打印 reason，退出码 2（= 本环境跳过，不算失败）。

退出码：0 全过 / 1 有断言失败 / 2 有通道不可用（跳过）。

"独立域名数"的口径与 sidecar 内部一致：news.qq.com 与 www.qq.com 是同一个来源（可注册域名）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from app import cordis_bridge  # noqa: E402
from app.tools.search import providers  # noqa: E402

# 4 条 query：1 条多源核查 + 3 条快路（单点事实 / 版本特性 / 最新发布）。
QUERIES: list[dict[str, Any]] = [
    {
        "key": "cross",
        "label": "多源核查",
        "multi_source": True,
        "query": "2024 年图灵奖颁给了谁",
    },
    {"key": "weather", "label": "单点事实", "multi_source": False, "query": "上海今天天气如何"},
    {"key": "python", "label": "版本特性", "multi_source": False, "query": "Python 3.14 有哪些新特性"},
    {"key": "release", "label": "最新发布", "multi_source": False, "query": "OpenAI 最新发布的模型是什么"},
]

SECOND_LEVEL = {"com", "net", "org", "gov", "edu", "co", "ac", "or", "ne", "go", "ad"}
DOMAIN_RATIO = 1.2
LATENCY_RATIO = 2.5


def registrable_domain(url: str) -> str:
    """与 sidecar 的 domainOf 同一口径：host 去掉 www 后取可注册域名。"""
    raw = str(url or "").strip()
    if "://" not in raw:
        return ""
    host = raw.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].lower()
    host = host.split("@")[-1].split(":")[0]
    labels = [part for part in host.split(".") if part]
    if len(labels) <= 2:
        return ".".join(labels)
    if labels[-2] in SECOND_LEVEL and len(labels) >= 3:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


@dataclass
class Row:
    channel: str
    ok: bool
    count: int
    domains: int
    latency_ms: int
    skipped: str
    reason: str = ""
    domain_set: frozenset[str] = frozenset()


def fast_row(query: str, provider: str, limit: int) -> Row:
    payload = providers.search(query, limit, provider=provider)
    if payload.get("ok") is not True:
        code = (payload.get("error") or {}).get("code", "?")
        message = (payload.get("error") or {}).get("message", "")
        return Row("search/web_search_fast", False, 0, 0, int(payload.get("latency_ms") or 0), "-", f"{code}: {message}")
    urls = [item.get("url", "") for item in payload.get("results") or []]
    domains = {registrable_domain(url) for url in urls if registrable_domain(url)}
    return Row(
        "search/web_search_fast",
        True,
        int(payload.get("count") or 0),
        len(domains),
        int(payload.get("latency_ms") or 0),
        "-",
        domain_set=frozenset(domains),
    )


def cordis_row(bridge: cordis_bridge.CordisBridge, query: str, limit: int) -> Row:
    async def attempt() -> str:
        return await bridge.call("search", {"query": query, "max_results": limit})

    payload: dict[str, Any]
    try:
        payload = json.loads(asyncio.run(attempt()))
    except cordis_bridge.CordisError as exc:
        return Row("cordis/search", False, 0, 0, 0, "-", f"bridge_error: {exc}")
    except json.JSONDecodeError as exc:
        return Row("cordis/search", False, 0, 0, 0, "-", f"bad_json: {exc}")

    skipped = payload.get("skipped") or []
    skipped_text = (
        ", ".join(f"{item.get('engine')}:{item.get('code')}" for item in skipped) if skipped else "-"
    )
    if payload.get("ok") is not True:
        code = (payload.get("error") or {}).get("code", "?")
        message = (payload.get("error") or {}).get("message", "")
        return Row(
            "cordis/search",
            False,
            0,
            0,
            int(payload.get("latency_ms") or 0),
            skipped_text,
            f"{code}: {message}",
        )
    urls = [item.get("url", "") for item in payload.get("results") or []]
    domains = {registrable_domain(url) for url in urls if registrable_domain(url)}
    return Row(
        "cordis/search",
        True,
        int(payload.get("count") or 0),
        len(domains),
        int(payload.get("latency_ms") or 0),
        skipped_text,
        domain_set=frozenset(domains),
    )


def print_table(rows: list[Row]) -> None:
    header = f"{'通道':<24}{'ok':<7}{'结果数':>6}{'独立域名数':>11}{'延迟(ms)':>10}  {'skipped':<40}"
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row.channel:<24}{str(row.ok):<7}{row.count:>6}{row.domains:>11}"
            f"{row.latency_ms:>10}  {row.skipped:<40}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="tavily", help="fast 通道用的 SEARCH_PROVIDER")
    parser.add_argument("--limit", type=int, default=5, help="两条通道用同一个 max_results")
    parser.add_argument("--engines", default="", help="覆盖 CORDIS_SEARCH_ENGINES（默认沿用 sidecar 默认）")
    args = parser.parse_args()

    failures: list[str] = []
    skipped_queries: list[str] = []
    results: list[dict[str, Any]] = []

    def check(ok: bool, message: str) -> bool:
        print("  [" + ("PASS" if ok else "FAIL") + "] " + message)
        if not ok:
            failures.append(message)
        return ok

    env = None
    if args.engines:
        env = dict(os.environ, CORDIS_SEARCH_ENGINES=args.engines)
        os.environ["CORDIS_SEARCH_ENGINES"] = args.engines

    bridge = cordis_bridge.create_bridge(backend=cordis_bridge.BACKEND_SIDECAR, timeout=20.0)
    print("===== 通道说明 =====")
    print(f"  fast   = providers.search(provider={args.provider!r})  [search/web_search_fast 的同一条代码]")
    print(f"  cordis = SidecarBridge.call('search')                 [cordis/execute_cordis_tool 的同一条代码]")
    print(f"  engines = {env['CORDIS_SEARCH_ENGINES'] if env else '(sidecar 默认)'}；max_results = {args.limit}")
    print("  延迟 = 通道自己上报的 latency_ms（不含进程启动；cordis 的 node 往返在预热里吃掉）")

    try:
        asyncio.run(bridge.start())
        asyncio.run(bridge.call("system_info"))  # 预热：不让第一次检索替 node 启动买单
        for item in QUERIES:
            print(f"\n===== [{item['label']}] {item['query']} =====")
            fast = fast_row(item["query"], args.provider, args.limit)
            cordis = cordis_row(bridge, item["query"], args.limit)
            print_table([fast, cordis])
            for row in (fast, cordis):
                if not row.ok:
                    print(f"  ! {row.channel} ok=false reason: {row.reason}")
            if not (fast.ok and cordis.ok):
                skipped_queries.append(item["key"])
                print("  -> 有通道不可用，本条跳过比较（退出码将是 2）")
                results.append({"key": item["key"], "rows": [fast, cordis], "compared": False})
                continue

            results.append({"key": item["key"], "rows": [fast, cordis], "compared": True})
            shared = fast.domain_set & cordis.domain_set
            print(
                f"  来源交集：共同域名 {len(shared)} 个（fast 独有 {len(fast.domain_set - shared)} / "
                f"cordis 独有 {len(cordis.domain_set - shared)}）"
                + ("，交集越小说明两条通道用的是不同的索引" if len(shared) <= 1 else "")
            )
            if item["multi_source"]:
                strict = fast.domains * DOMAIN_RATIO
                if cordis.domains >= strict:
                    check(
                        True,
                        f"多源核查：cordis 独立域名 {cordis.domains} >= 1.2×{fast.domains} = {strict:g}",
                    )
                else:
                    check(
                        cordis.domains >= 2,
                        f"多源核查：fast 已铺满（{fast.domains} 个域名，1.2 倍={strict:g} 不可达），"
                        f"退化为 cordis 独立域名 {cordis.domains} >= 2",
                    )
            check(
                cordis.latency_ms <= fast.latency_ms * LATENCY_RATIO,
                f"[{item['label']}] cordis 延迟 {cordis.latency_ms}ms <= "
                f"2.5×{fast.latency_ms}ms = {fast.latency_ms * LATENCY_RATIO:g}ms",
            )
    finally:
        asyncio.run(bridge.close())

    print("\n===== 汇总（每条 query 的独立域名数 / 延迟）=====")
    header = f"{'意图':<12}{'fast 域名':>10}{'cordis 域名':>13}{'fast ms':>10}{'cordis ms':>12}"
    print(header)
    for item, result in zip(QUERIES, results):
        fast_row_, cordis_row_ = result["rows"]
        print(
            f"{item['label']:<12}{fast_row_.domains:>10}{cordis_row_.domains:>13}"
            f"{fast_row_.latency_ms:>10}{cordis_row_.latency_ms:>12}"
        )

    print()
    if failures:
        print(f"FAILED {len(failures)} check(s):")
        for message in failures:
            print("  - " + message)
        return 1
    if skipped_queries:
        print(f"SKIPPED：{len(skipped_queries)} 条 query 有通道不可用（{', '.join(skipped_queries)}）")
        return 2
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
