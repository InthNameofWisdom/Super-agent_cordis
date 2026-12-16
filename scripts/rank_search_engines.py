"""cordis 搜索默认引擎顺序的测量脚本：不猜"谁没坏"，只量"谁好用"。

背景：`backend/cordis/sidecar.mjs` 的 `search` 插件默认顺序 `so_html,bing_html,ddg_html` 是
按"谁没坏用谁"定的（Bing 返回诱饵页、DuckDuckGo 在本机 TCP 层不可达）。这份脚本换成问一句
"谁的质量好用谁"：**逐引擎单独调用**（`CORDIS_SEARCH_ENGINES=<engine>`，一次只挂一个引擎，
避免任一个引擎的失败被别的引擎的结果盖住），并同时调 `search` MCP 的主路（tavily）作参照。

单引擎调用走的是真代码路径，不是复刻：把一行 NDJSON 写进 `backend/cordis/sidecar.mjs` 的
stdin，读回它的 stdout —— 与 Python 侧 `SidecarBridge` 完全同一条通道。
tavily 参照列走 `app.tools.search.providers.search()`（`web_search_fast` 就是它），
并且**强制关掉降级链**（`SEARCH_FALLBACK_PROVIDERS=""`）：参照列必须是纯 tavily，
否则它偷偷降级到 bing_html，交集数就变成了"bing 和 bing 的交集"，判据立刻失效。

表里每条 (query × 引擎) 一行：ok / 结果数 / 独立域名数 / 平均摘要长度 / 失败原因 / 延迟ms，
外加 `∩tav`（与 tavily 的域名交集数：小 = 索引独立 = 交叉核对价值高；大 = 与主路同源）。

判据写死在 CRITERIA 里并原样打印（别人能照着表逐条复核）；末尾按判据给出推荐顺序，并把
"旧默认顺序 vs 推荐顺序"的**聚合实跑**摆在一起，回答"这条改动会不会让多源核查变差"。

用法：
    python scripts/rank_search_engines.py                 # 量 + 排名 + 新旧聚合对比
    python scripts/rank_search_engines.py --no-aggregate   # 只量单引擎
    python scripts/rank_search_engines.py --json out.json  # 额外落一份原始数据（给复核用）

退出码：0 测量完成 / 1 有用例的参照列（tavily）不可用，交集判据无法计算（如实报，不编）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SIDECAR = BACKEND / "cordis" / "sidecar.mjs"
sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

# .env 只为拿到 tavily 的 key；key 全程不进任何打印/返回体（providers 自己的 redact 也会兜一层）。
load_dotenv(BACKEND / ".env")
# 参照列必须是纯 tavily：显式空串 = 关闭降级（governance.resolve_fallbacks 的语义）。
os.environ["SEARCH_FALLBACK_PROVIDERS"] = ""

from app.tools.search import providers  # noqa: E402

ENGINES: tuple[str, ...] = ("so_html", "bing_html", "ddg_html")
REFERENCE = "tavily"
OLD_DEFAULT = "so_html,bing_html,ddg_html"

# 六类意图各一条：单一引擎在这些意图上的表现差异最大，才量得出来。
QUERIES: list[dict[str, str]] = [
    {"key": "fact", "label": "单点事实", "query": "珠穆朗玛峰的海拔高度是多少米"},
    {"key": "cross", "label": "多源核查", "query": "2024 年图灵奖颁给了谁"},
    {"key": "news", "label": "时效新闻", "query": "人工智能 监管 新规 最新进展"},
    {"key": "version", "label": "技术版本", "query": "Python 3.14 有哪些新特性"},
    {"key": "person", "label": "机构人物", "query": "DeepSeek 创始人 梁文锋 简介"},
    {"key": "longtail", "label": "中文长尾", "query": "笔记本风扇一直转声音很大怎么解决"},
]

CRITERIA = """\
判据（先过硬门槛；之后逐条字典序比较，任一条分出胜负就停。每一条都能用下面的主表复核）
C0 什么叫"这条 query 上它成功"：有结果 **且** 相关性命中率 rel >= 0.50。
   rel = 结果里"标题或摘要中至少含一个 query 关键词"的比例；关键词 = 拉丁词 + 中文 2-gram，
   纯数字**不算**（诱饵页只靠年份就能命中，放进来这条判据就废了）。
   为什么必须有 C0：实测 Bing 对"2024 年图灵奖颁给了谁"把查询降级成了"2024"，返回
   "2024年_百度百科 / 中国统计年鉴 2024 / 豆瓣 2024 年度电影榜单 / 2024 年巴黎奥运会"共 8 条，
   没有一条提到图灵奖（rel=0.00）。那不是"8 条结果"，那是**没回答这个问题**；
   拿它的结果数/域名数去比质量，等于奖励答非所问。
C1 成功率 desc（成功率 = C0 意义上的成功条数 / 全部条数）。相邻相差 > 0.10 时直接定序。
C2 独立域名数中位数 desc（可注册域名口径，与 sidecar 的 domainOf 一致；只统计 C0 成功的采样）。
   相差 >= 1 时直接定序。
C3 与 tavily 的域名交集数（跨 query 取中位数）asc —— 交集小 = 索引独立 = 交叉核对有价值；
   交集大 = 与主路同源，多挂一个引擎只是把同一批域名又数了一遍。
C4 延迟中位数 asc（只有前面全部打平时才用；已经到秒级的差异里，快 200ms 不值得换质量）。
C5 单引擎判据给出的顺序只是**候选**，最终顺序还要过 D2。
D2 聚合层复核（判据的最后一道，必须有数字）：聚合的排序键是 跨引擎命中数 -> 引擎优先级 ->
   引擎内名次，预算 8 条 + 同域最多 2 条。引擎间 url 几乎不重合，跨引擎命中数基本都是 0，
   于是顺序完全由优先级决定 —— **排在最前的引擎会拿它自己那份把 top-N 铺满，后面那一路可能
   一条都进不来**。C1–C4 量的是"单引擎好不好"，回答不了"聚起来还剩几个来源"。
   所以把候选顺序真的跑一遍聚合调用（每条 query 重复 k 次取中位数），按
   独立域名数中位数 desc -> 返回条数中位数 desc -> 延迟中位数 asc 定夺；
   聚合层更差的顺序不采纳 —— 不许只在单引擎指标上挑"看起来更好"的那个。
C6 输出：DEFAULT_ENGINES = 过完 C1–C4 + D2 的那一串名字，逗号连接，第一优先的放最前。
"""

REL_FLOOR = 0.5

# 与 sidecar 的 SECOND_LEVEL 同一口径：news.qq.com 与 www.qq.com 算同一个来源。
SECOND_LEVEL = {"com", "net", "org", "gov", "edu", "co", "ac", "or", "ne", "go", "ad"}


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


def query_terms(query: str) -> set[str]:
    """关键词集合：拉丁词 + 中文 2-gram。

    纯数字**不算**关键词：诱饵页（"2024年_百度百科"答"2024 图灵奖"）正好只靠年份就能命中，
    放进来 D1 这道防守就形同虚设。
    """
    terms: set[str] = set()
    for match in re.finditer(r"[A-Za-z][A-Za-z0-9._+-]*", query):
        token = match.group().lower()
        if len(token) >= 2:
            terms.add(token)
    for run in re.findall(r"[\u4e00-\u9fff]+", query):
        if len(run) == 1:
            terms.add(run)
            continue
        for index in range(len(run) - 1):
            terms.add(run[index : index + 2])
    return terms


def relevance_ratio(results: list[dict[str, Any]], terms: set[str]) -> float:
    """结果里"标题/摘要中至少含一个 query 关键词"的比例（诱饵页/降级检索会掉到很低）。"""
    if not results or not terms:
        return 0.0
    hits = 0
    for item in results:
        text = (str(item.get("title") or "") + " " + str(item.get("snippet") or "")).lower()
        if any(term in text for term in terms):
            hits += 1
    return hits / len(results)


@dataclass
class Sample:
    channel: str
    ok: bool
    count: int = 0
    domains: frozenset[str] = frozenset()
    avg_snippet: float = 0.0
    relevance: float = 0.0
    latency_ms: int = 0
    reason: str = ""
    cross_engine: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def on_topic(self) -> bool:
        """C0：有结果且 rel >= 阈值，才算这条 query 上它答对了。"""
        return self.ok and self.relevance >= REL_FLOOR


# -- 通道一：sidecar 插件（单引擎 / 多引擎聚合都用它）--------------------------------


def call_sidecar(
    engines: str,
    query: str,
    *,
    max_results: int,
    timeout_s: float,
) -> dict[str, Any]:
    """一行 NDJSON 进、一行 NDJSON 出；stdin 关闭后 sidecar 会把手上这条跑完再退出。"""
    env = os.environ.copy()
    env["CORDIS_SEARCH_ENGINES"] = engines
    payload = json.dumps(
        {"id": 1, "tool": "search", "arguments": {"query": query, "max_results": max_results}},
        ensure_ascii=False,
    )
    try:
        completed = subprocess.run(
            ["node", str(SIDECAR)],
            input=payload + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(ROOT),
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "script_timeout", "message": f"sidecar 超过 {timeout_s}s 未返回"}}
    except OSError as exc:
        return {"ok": False, "error": {"code": "sidecar_spawn_failed", "message": str(exc)}}

    for line in (completed.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            reply = json.loads(line)
        except ValueError:
            continue
        if reply.get("ok") is True:
            return {"ok": True, "result": reply.get("result") or {}}
        return {"ok": False, "error": {"code": "sidecar_error", "message": str(reply.get("error"))}}
    detail = (completed.stderr or "").strip().splitlines()
    return {
        "ok": False,
        "error": {
            "code": "sidecar_no_reply",
            "message": (detail[-1] if detail else "sidecar 没有输出任何协议行"),
        },
    }


def sample_of(channel: str, payload: dict[str, Any], terms: set[str]) -> Sample:
    """把一次 search() 返回体压成一行可比较的数字（失败也如实记下原因，不吞）。"""
    if payload.get("ok") is not True:
        error = payload.get("error") or {}
        reason = f"{error.get('code') or '?'}: {error.get('message') or ''}".strip()
        skipped = payload.get("skipped") or []
        if skipped:
            reason += " | skipped: " + "; ".join(f"{item.get('engine')}={item.get('code')}" for item in skipped)
        return Sample(channel, False, reason=reason[:220], raw=payload, latency_ms=int(payload.get("latency_ms") or 0))

    results = payload.get("results") or []
    urls = [str(item.get("url") or "") for item in results]
    domains = frozenset(domain for domain in (registrable_domain(url) for url in urls) if domain)
    snippets = [len(str(item.get("snippet") or "")) for item in results]
    cross = sum(1 for item in results if int(item.get("cross_engine_hits") or 0) >= 2)
    return Sample(
        channel=channel,
        ok=bool(results),
        count=len(results),
        domains=domains,
        avg_snippet=round(statistics.fmean(snippets), 1) if snippets else 0.0,
        relevance=round(relevance_ratio(results, terms), 2),
        latency_ms=int(payload.get("latency_ms") or 0),
        cross_engine=cross,
        raw=payload,
    )


def measure_engine(engine: str, query: str, terms: set[str], max_results: int, timeout_s: float) -> Sample:
    reply = call_sidecar(engine, query, max_results=max_results, timeout_s=timeout_s)
    if reply.get("ok") is not True:
        error = reply.get("error") or {}
        return Sample(
            engine,
            False,
            reason=f"{error.get('code') or '?'}: {error.get('message') or ''}"[:220],
            raw=reply,
        )
    sample = sample_of(engine, reply["result"], terms)
    sample.channel = engine
    return sample


def measure_reference(query: str, terms: set[str], max_results: int) -> Sample:
    payload = providers.search(query, max_results, provider=REFERENCE)
    sample = sample_of(f"{REFERENCE}(ref)", payload, terms)
    sample.channel = f"{REFERENCE}(ref)"
    return sample


# -- 表格打印 -----------------------------------------------------------------------


def width(text: str) -> int:
    total = 0
    for char in text:
        total += 2 if unicodedata.east_asian_width(char) in "WF" else 1
    return total


def pad(text: str, size: int, *, right: bool = False) -> str:
    gap = max(size - width(text), 0)
    return (" " * gap + text) if right else (text + " " * gap)


def render(header: list[str], rows: list[list[str]], aligns: list[bool]) -> str:
    sizes = [width(cell) for cell in header]
    for row in rows:
        sizes = [max(sizes[index], width(cell)) for index, cell in enumerate(row)]
    lines = ["  ".join(pad(cell, sizes[i], right=aligns[i]) for i, cell in enumerate(header))]
    lines.append("  ".join("-" * size for size in sizes))
    for row in rows:
        lines.append("  ".join(pad(cell, sizes[i], right=aligns[i]) for i, cell in enumerate(row)))
    return "\n".join(line.rstrip() for line in lines)


# -- 汇总 & 排序 ---------------------------------------------------------------------


@dataclass
class Aggregate:
    channel: str
    success: float
    count_median: float
    domain_median: float
    snippet_median: float
    overlap_median: float | None
    relevance_median: float
    latency_median: float
    off_topic: int = 0

    @property
    def usable(self) -> bool:
        return self.success >= 1.0


def summarize(channel: str, samples: list[Sample], reference: list[Sample]) -> Aggregate:
    good = [sample for sample in samples if sample.on_topic]
    overlaps: list[int] = []
    for sample, ref in zip(samples, reference):
        if sample.on_topic and ref.on_topic:
            overlaps.append(len(sample.domains & ref.domains))
    return Aggregate(
        channel=channel,
        success=round(len(good) / len(samples), 2) if samples else 0.0,
        count_median=statistics.median([sample.count for sample in good]) if good else 0,
        domain_median=statistics.median([len(sample.domains) for sample in good]) if good else 0,
        snippet_median=round(statistics.median([sample.avg_snippet for sample in good]), 1) if good else 0.0,
        overlap_median=float(statistics.median(overlaps)) if overlaps else None,
        relevance_median=round(statistics.median([sample.relevance for sample in good]), 2) if good else 0.0,
        latency_median=statistics.median([sample.latency_ms for sample in samples]) if samples else 0,
        off_topic=sum(1 for sample in samples if sample.ok and not sample.on_topic),
    )


def rank(aggregates: list[Aggregate]) -> list[tuple[Aggregate, str]]:
    """按 CRITERIA 打分并给出每一名的"为什么"。返回 [(聚合行, 定序理由)]。"""
    usable = [item for item in aggregates if item.usable]
    broken = [item for item in aggregates if not item.usable]

    def key(item: Aggregate) -> tuple[float, ...]:
        overlap = item.overlap_median if item.overlap_median is not None else 99.0
        return (-item.success, -item.domain_median, overlap, item.latency_median)

    usable.sort(key=key)
    broken.sort(key=lambda item: (-item.success, item.latency_median))

    ranked: list[tuple[Aggregate, str]] = []
    for index, item in enumerate(usable):
        if index == 0:
            ranked.append(
                (item, f"C0/C1 每条 query 都答对了（成功率 1.00，rel 中位 {item.relevance_median:.2f}）")
            )
            continue
        previous = usable[index - 1]
        reasons: list[str] = []
        if previous.success - item.success > 0.10:
            reasons.append(
                f"C1 成功率低 {previous.success - item.success:.2f}"
                f"（{item.success:.2f} vs {previous.success:.2f}；"
                f"{item.off_topic} 条 rel < {REL_FLOOR} 算没答对）"
            )
        elif previous.domain_median - item.domain_median >= 1:
            reasons.append(
                f"C2 独立域名数中位数少 {previous.domain_median - item.domain_median:.1f}"
                f"（{previous.domain_median:.1f} -> {item.domain_median:.1f}）"
            )
        elif (item.overlap_median or 0) > (previous.overlap_median or 0):
            reasons.append(
                f"C3 与 tavily 的域名交集更大（{previous.overlap_median} -> {item.overlap_median}），"
                "与主路同源的程度更高"
            )
        elif item.latency_median > previous.latency_median:
            reasons.append(
                f"C4 前面全部打平，只按延迟中位数分先后"
                f"（{previous.latency_median:.0f}ms -> {item.latency_median:.0f}ms）"
            )
        else:
            reasons.append("判据打平（成功率/域名数/交集/延迟全一致），按名字稳定输出")
        ranked.append((item, "；".join(reasons)))
    for item in broken:
        if item.off_topic:
            reason = (
                f"C0/C1 未过门槛：成功率 {item.success:.2f} < 1.0，其中 {item.off_topic} 条有结果"
                f"但 rel < {REL_FLOOR}（答非所问，见主表）"
            )
        else:
            reason = f"C0/C1 未过门槛：成功率 {item.success:.2f} < 1.0（有 query 根本没返回结果，见主表）"
        ranked.append((item, reason))
    return ranked


# -- main ----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="给 cordis 的三个免 key 引擎排名（以 tavily 为参照）")
    parser.add_argument("--max-results", type=int, default=8, help="每次调用要几条（默认 8，与聚合预算一致）")
    parser.add_argument("--timeout", type=float, default=25.0, help="单次 sidecar 子进程的墙钟上限（秒）")
    parser.add_argument("--no-aggregate", action="store_true", help="跳过『旧默认 vs 候选顺序』的聚合实跑")
    parser.add_argument("--repeats", type=int, default=3, help="聚合实跑每条 query 的重复次数（默认 3，取中位数抗噪）")
    parser.add_argument("--json", default="", help="把原始数据写到这个路径（可选，给复核用）")
    args = parser.parse_args(argv)

    print("=" * 78)
    print("cordis 搜索默认引擎顺序 · 测量报告")
    print(f"sidecar = {SIDECAR.relative_to(ROOT)}   参照 = {REFERENCE}（降级链已关闭）")
    print(f"query 数 = {len(QUERIES)}   每引擎每 query 一条独立调用   max_results = {args.max_results}")
    print("=" * 78)
    print()
    print(CRITERIA)

    per_query: list[dict[str, Any]] = []
    columns = [*ENGINES, f"{REFERENCE}(ref)"]
    channels = [*ENGINES, f"{REFERENCE}(ref)"]
    samples_by_channel: dict[str, list[Sample]] = {channel: [] for channel in channels}
    reference_samples: list[Sample] = []

    print("【主表】每条 query × 每个引擎（单引擎独立调用）+ tavily 参照")
    print("列：ok=成功且有结果 / OFFTOPIC=有结果但答非所问（rel < 0.5，按 C0 判失败）/ FAIL=没有结果")
    print("    n=结果数 / dom=独立域名数 / snip=平均摘要字符数 / ∩tav=与 tavily 的域名交集数")
    print("    rel=结果中命中 query 关键词的比例（纯数字不算关键词）/ ms=插件自报延迟")
    print()
    for spec in QUERIES:
        query = spec["query"]
        terms = query_terms(query)
        print(f"[{spec['label']}] {query}")
        rows: list[list[str]] = []
        record: dict[str, Any] = {"key": spec["key"], "label": spec["label"], "query": query, "samples": {}}
        per_channel: dict[str, Sample] = {}
        for channel in channels:
            if channel == f"{REFERENCE}(ref)":
                sample = measure_reference(query, terms, args.max_results)
            else:
                sample = measure_engine(channel, query, terms, args.max_results, args.timeout)
            per_channel[channel] = sample
            samples_by_channel[channel].append(sample)
            if channel == f"{REFERENCE}(ref)":
                reference_samples.append(sample)
        reference = per_channel[f"{REFERENCE}(ref)"]
        for channel in channels:
            sample = per_channel[channel]
            overlap = "-"
            if channel != f"{REFERENCE}(ref)" and sample.ok and reference.ok:
                overlap = str(len(sample.domains & reference.domains))
            if not sample.ok:
                verdict, reason = "FAIL", sample.reason
            elif not sample.on_topic:
                verdict = "OFFTOPIC"
                reason = f"rel {sample.relevance:.2f} < {REL_FLOOR}：有结果但没回答这个问题（C0 判失败）"
            else:
                verdict, reason = "ok", ""
            rows.append(
                [
                    channel,
                    verdict,
                    str(sample.count),
                    str(len(sample.domains)),
                    f"{sample.avg_snippet:.1f}" if sample.ok else "-",
                    overlap,
                    f"{sample.relevance:.2f}" if sample.ok else "-",
                    str(sample.latency_ms),
                    reason,
                ]
            )
            record["samples"][channel] = {
                "ok": sample.ok,
                "on_topic": sample.on_topic,
                "count": sample.count,
                "domains": sorted(sample.domains),
                "avg_snippet": sample.avg_snippet,
                "relevance": sample.relevance,
                "latency_ms": sample.latency_ms,
                "reason": sample.reason,
            }
        per_query.append(record)
        print(
            render(
                ["engine", "ok", "n", "dom", "snip", "∩tav", "rel", "ms", "reason"],
                rows,
                [False, False, True, True, True, True, True, True, False],
            )
        )
        print()

    # 汇总
    aggregates = [
        summarize(engine, samples_by_channel[engine], reference_samples) for engine in ENGINES
    ]
    reference_aggregate = summarize(f"{REFERENCE}(ref)", reference_samples, [])

    print("【汇总】跨 query 中位数（成功率 = C0 意义上的成功条数 / 全部条数；n/dom/snip/rel 只统计成功的采样）")
    summary_rows = [
        [
            item.channel,
            f"{item.success:.2f}",
            f"{item.count_median:.1f}",
            f"{item.domain_median:.1f}",
            f"{item.snippet_median:.1f}",
            "-" if item.overlap_median is None else f"{item.overlap_median:.1f}",
            f"{item.relevance_median:.2f}",
            f"{item.latency_median:.0f}",
            str(item.off_topic),
        ]
        for item in [*aggregates, reference_aggregate]
    ]
    print(
        render(
            ["engine", "成功率", "n中位", "dom中位", "snip中位", "∩tav中位", "rel中位", "ms中位", "答非所问"],
            summary_rows,
            [False, True, True, True, True, True, True, True, True],
        )
    )
    print()

    ranked = rank(aggregates)
    print("【按 C0–C4 排序（单引擎判据）】")
    order_rows = [[str(index), item.channel, reasoning] for index, (item, reasoning) in enumerate(ranked, 1)]
    print(render(["#", "engine", "定序理由"], order_rows, [True, False, False]))
    candidate = ",".join(item.channel for item, _ in ranked)
    print()
    print(f"旧 DEFAULT_ENGINES（现状）= {OLD_DEFAULT}")
    print(f"C5 候选顺序（只按单引擎判据）= {candidate}")
    print()

    aggregate_runs: dict[str, Any] = {}
    final_order = candidate
    if not args.no_aggregate:
        print("【聚合实跑 · D2】同一份聚合代码（宽限/合并/同域上限都没动），只改引擎顺序")
        print("列：n=返回条数 / dom=独立域名数 / cross=跨引擎命中>=2 的条数 / ms=调用延迟")
        print("    by=每个引擎各自贡献了几条（第二路贡献 0 就说明它被 top-N 挤掉了）")
        print(f"每条 query 跑 {args.repeats} 次，下面的表是其中一次，中位数按全部 {args.repeats} 次算")
        print()
        orders: list[tuple[str, str]] = [("旧默认(现状)", OLD_DEFAULT)]
        if candidate != OLD_DEFAULT:
            orders.append(("C5 候选", candidate))
        names = [part for part in candidate.split(",") if part]
        if len(names) >= 2:
            swapped = ",".join([names[1], names[0], *names[2:]])
            if swapped not in [order for _, order in orders]:
                # 反事实：把首位换成第二名那一路。没有这一列，"保持现状"就只是没有对照组。
                orders.append(("反事实(首位互换)", swapped))
        stats_by_order: dict[str, dict[str, float]] = {}
        for label, order in orders:
            names = [part for part in order.split(",") if part]
            rows: list[list[str]] = []
            dom_all: list[int] = []
            count_all: list[int] = []
            lat_all: list[int] = []
            rel_all: list[float] = []
            contribution: dict[str, list[int]] = {name: [] for name in names}
            details: list[dict[str, Any]] = []
            for spec in QUERIES:
                detail: dict[str, Any] | None = None
                for repeat in range(args.repeats):
                    reply = call_sidecar(
                        order, spec["query"], max_results=args.max_results, timeout_s=args.timeout
                    )
                    payload = reply.get("result") or {}
                    sample = sample_of(order, payload or reply, query_terms(spec["query"]))
                    by: dict[str, int] = {name: 0 for name in names}
                    for item in payload.get("results") or []:
                        engine = str(item.get("engine") or "")
                        by[engine] = by.get(engine, 0) + 1
                    for name in names:
                        contribution[name].append(by.get(name, 0))
                    dom_all.append(len(sample.domains))
                    count_all.append(sample.count)
                    lat_all.append(sample.latency_ms)
                    rel_all.append(sample.relevance)
                    if detail is None:
                        detail = {
                            "label": spec["label"],
                            "ok": sample.ok,
                            "count": sample.count,
                            "domains": len(sample.domains),
                            "cross": sample.cross_engine,
                            "rel": sample.relevance,
                            "latency_ms": sample.latency_ms,
                            "by": by,
                            "skipped": [str(item.get("engine")) for item in payload.get("skipped") or []],
                            "reason": sample.reason,
                        }
                details.append(detail or {})
                if detail:
                    rows.append(
                        [
                            detail["label"],
                            "ok" if detail["ok"] else "FAIL",
                            str(detail["count"]),
                            str(detail["domains"]),
                            f"{detail['rel']:.2f}",
                            str(detail["cross"]),
                            str(detail["latency_ms"]),
                            "/".join(f"{name}:{detail['by'].get(name, 0)}" for name in names),
                            ",".join(detail["skipped"]) or "-",
                        ]
                    )
            stats_by_order[label] = {
                "order": order,
                "dom_median": statistics.median(dom_all) if dom_all else 0,
                "count_median": statistics.median(count_all) if count_all else 0,
                "latency_median": statistics.median(lat_all) if lat_all else 0,
                "rel_median": statistics.median(rel_all) if rel_all else 0,
            }
            aggregate_runs[label] = {
                "order": order,
                "rows": details,
                "contribution_median": {
                    name: statistics.median(values) if values else 0 for name, values in contribution.items()
                },
                **stats_by_order[label],
            }
            print(f"-- {label}：CORDIS_SEARCH_ENGINES={order}")
            print(
                render(
                    ["query", "ok", "n", "dom", "rel", "cross", "ms", "by", "skipped"],
                    rows,
                    [False, False, True, True, True, True, True, False, False],
                )
            )
            print(
                "   各引擎贡献条数中位数："
                + "，".join(
                    f"{name}={value:.1f}"
                    for name, value in aggregate_runs[label]["contribution_median"].items()
                )
            )
            print()

        print("【D2 聚合层定夺】按 独立域名数中位数 desc -> 返回条数中位数 desc -> 延迟中位数 asc")
        print(
            render(
                ["顺序", "dom中位", "n中位", "ms中位", "rel中位"],
                [
                    [
                        label,
                        f"{data['dom_median']:.1f}",
                        f"{data['count_median']:.1f}",
                        f"{data['latency_median']:.0f}",
                        f"{data['rel_median']:.2f}",
                    ]
                    for label, data in stats_by_order.items()
                ],
                [False, True, True, True, True],
            )
        )
        ordered = sorted(
            stats_by_order.items(),
            key=lambda pair: (-pair[1]["dom_median"], -pair[1]["count_median"], pair[1]["latency_median"]),
        )
        print()
        print(f"D2 采纳的顺序 = {ordered[0][0]} -> CORDIS_SEARCH_ENGINES={ordered[0][1]['order']}")
        if ordered[0][1]["order"] != candidate:
            print(
                "（单引擎判据的第一名在聚合层输掉：它把 top-N 铺满，另一路一条都进不来，"
                "所以不采用 C5 候选顺序。）"
            )
        final_order = ordered[0][1]["order"]
        print()

    print("=" * 78)
    print(f"最终 DEFAULT_ENGINES = {final_order}")
    if final_order == OLD_DEFAULT:
        print("结论：保持现状（数据支持现状，不是为了省事不改：理由见上面的 D2 表）。")
    print("=" * 78)

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "criteria": CRITERIA,
                    "old_default": OLD_DEFAULT,
                    "candidate_by_single_engine_criteria": candidate,
                    "final_default": final_order,
                    "per_query": per_query,
                    "aggregates": [item.__dict__ for item in aggregates],
                    "reference": reference_aggregate.__dict__,
                    "aggregate_runs": aggregate_runs,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"原始数据已写入 {args.json}")

    reference_ok = sum(1 for sample in reference_samples if sample.ok)
    if reference_ok == 0:
        print("参照通道 tavily 全不可用：交集判据无法计算，不给出推荐顺序（fail closed）。")
        return 1
    if reference_ok < len(reference_samples):
        print(f"注意：参照通道 tavily 有 {len(reference_samples) - reference_ok} 条不可用，交集中位数只按可用的那些条算。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
