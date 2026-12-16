"""搜索结果的归一化：去重、截断、上限。纯函数，不碰网络，所以可以单独单测。

为什么单独一层：provider 只负责"把上游那份 JSON/HTML 变成 Hit 列表"，而"模型看到的结果
长什么样"必须处处一致 —— 去重规则、200 字截断、来源上限一旦散落在各 provider 里，就会
出现"tavily 给 10 条、ddg 给 3 条"这种漂移，最后模型的说法也跟着漂。

**fail closed 的形状写在这里**（`error_payload`）：JSON 里 `ok` 为 false 且带一个
`code`，调用方据此返回 isError 文本。绝不返回空列表冒充"成功但没结果"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

# 一条来源的标题/摘要都不允许把上下文挤爆：200 字足以让模型判断相关性。
MAX_TITLE_CHARS = 200
MAX_SNIPPET_CHARS = 200
# 默认给 5 条来源；上限 20 是"再大就只是浪费上下文"的经验值。
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS_CEILING = 20


@dataclass(frozen=True, slots=True)
class Hit:
    """provider 的唯一输出单元：一条未归一化的来源。"""

    title: str
    url: str
    snippet: str = ""


def clip(text: object, limit: int) -> str:
    """折叠空白 + 硬截断（保留省略号）：两种 provider 的空白风格差别很大，先统一再截。"""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(limit - 1, 0)].rstrip() + "…"


def dedupe_key(url: str) -> str:
    """按 url 去重：scheme/host 小写、丢 fragment、丢尾斜杠（同一条结果常带不同 utm/锚点）。"""
    raw = (url or "").strip().split("#", 1)[0]  # 先丢 fragment：它会把 path 粘成两半
    if not raw:
        return ""
    scheme, sep, rest = raw.partition("://")
    if not sep:  # 没有 scheme：整串当 key（小写），不做猜测
        return raw.lower()
    host, _, tail = rest.partition("/")
    path, _, query = tail.partition("?")
    cleaned = f"{scheme.lower()}://{host.lower()}/{path.rstrip('/')}"
    if query:
        cleaned += "?" + query
    return cleaned if cleaned.endswith("/") else cleaned + "/"


def clamp_max_results(value: object) -> int:
    """max_results：缺省/非法 -> 默认 5；越界夹到 [1, 20]（不报错：报错只会浪费一个回合）。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESULTS
    return max(1, min(number, MAX_RESULTS_CEILING))


def normalize_hits(
    hits: Iterable[Hit], *, provider: str, max_results: object = None
) -> list[dict[str, Any]]:
    """去重（按 url，保留首次出现）-> 截断 -> 上限；丢掉没有 url 也没有标题的残渣。"""
    limit = clamp_max_results(max_results)
    seen: set[str] = set()
    collected: list[dict[str, Any]] = []
    for hit in hits:
        url = (hit.url or "").strip()
        title = clip(hit.title, MAX_TITLE_CHARS)
        if not url or not title:
            continue
        key = dedupe_key(url)
        if key in seen:
            continue
        seen.add(key)
        collected.append(
            {
                "rank": len(collected) + 1,
                "title": title,
                "url": url,
                "snippet": clip(hit.snippet, MAX_SNIPPET_CHARS),
                "provider": provider,
            }
        )
        if len(collected) >= limit:
            break
    return collected


def results_payload(
    hits: Iterable[Hit],
    *,
    provider: str,
    max_results: object = None,
    latency_ms: int | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """成功形状：ok=true + 归一化后的来源 + 谁给的 + 花了多久。"""
    results = normalize_hits(hits, provider=provider, max_results=max_results)
    payload: dict[str, Any] = {
        "ok": True,
        "provider": provider,
        "count": len(results),
        "results": results,
    }
    if query is not None:
        payload["query"] = query
    if latency_ms is not None:
        payload["latency_ms"] = int(latency_ms)
    return payload


def error_payload(
    code: str,
    message: str,
    *,
    provider: str | None = None,
    latency_ms: int | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """失败形状（fail closed）：{"ok": false, "error": {"code", "message"}}，不掺假结果。"""
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"code": str(code), "message": str(message)},
        "results": [],
    }
    if provider is not None:
        payload["provider"] = provider
    if latency_ms is not None:
        payload["latency_ms"] = int(latency_ms)
    payload.update(extra)
    return payload
