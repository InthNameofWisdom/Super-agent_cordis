"""密钥治理与降级（契约 v1.3 P1 的硬化层）：错误码归一、降级链、内存态健康快照、NEXT key 轮换。

放在 providers 之外单独一层的理由：这一层全是"策略"，没有一处碰网络，所以可以用纯函数单测；
provider 只负责"把上游那份 JSON/HTML 变成 Hit 列表"，不要让它同时承担策略判断。

三条硬规则（任何改动都不许破坏）：

1. **fail closed**：auth_failed / rate_limited / timeout / unreachable 四类都是 `ok=false` 的结构化
   错误，绝不返回空列表冒充"查过了" —— 一个看起来成功的空结果会让模型拿记忆顶上并声称已检索。
2. **不泄露**：本模块产出的任何 message 都不插入 key；所有出站文本统一过 redact()，把 env 里
   名字含 KEY/SECRET/TOKEN 的取值原地打码。健康快照只报状态（provider/configured/key_source），
   一个密钥字符都不含。
3. **不落盘**：last_ok_at / last_error / 轮换后的 key 全都只在进程内存里（供 /health 读）。

为什么降级要如实标注 degraded_from / degraded_reason：模型和人必须知道"这次结果是谁给的、主路
为什么没成"。一次静默降级会把 bing 的低质量结果当成 tavily 的质量背书 —— 那是另一种说谎。
"""

from __future__ import annotations

import datetime as dt
import os
import threading
from typing import Any, Iterable, Mapping

# --- 配置名（.env 里的三行契约）-------------------------------------------------
FALLBACK_ENV = "SEARCH_FALLBACK_PROVIDERS"
KEY_ENV = "SEARCH_TAVILY_API_KEY"
NEXT_KEY_ENV = "SEARCH_TAVILY_API_KEY_NEXT"
# 默认降级链：先 bing_html（本机实测可达），再 ddg_html（部分网络里是 TCP 层超时）。
DEFAULT_FALLBACKS: tuple[str, ...] = ("bing_html", "ddg_html")

# --- 稳定错误码（上层/前端可以据此分支，别改字符串）------------------------------
AUTH_FAILED = "search_auth_failed"
RATE_LIMITED = "search_rate_limited"
TIMEOUT = "search_timeout"
UNREACHABLE = "search_unreachable"
# 只有这四类触发降级；search_no_results / search_http_error 等不触发（换 provider 也救不回来，
# 或者救回来了却看不出问题）。
DEGRADABLE: frozenset[str] = frozenset({AUTH_FAILED, RATE_LIMITED, TIMEOUT, UNREACHABLE})

_SECRET_NAME_HINTS = ("KEY", "SECRET", "TOKEN")
MASK = "***"


def now_iso() -> str:
    """健康快照里的时间戳：UTC ISO8601（秒精度），不带本地时区歧义。"""
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --- 脱敏 ---------------------------------------------------------------------

def secret_values(source: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """从环境里取出所有"看起来是密钥"的值（只用于打码，绝不外传）。

    按名字里的 KEY/SECRET/TOKEN 判定，不硬编码变量名：以后加新的 key 变量，脱敏自动生效。
    """
    env: Mapping[str, str] = os.environ if source is None else source
    found: set[str] = set()
    for name, value in env.items():
        if not isinstance(value, str) or not value.strip():
            continue
        upper = str(name).upper()
        if any(hint in upper for hint in _SECRET_NAME_HINTS):
            found.add(value.strip())
    return tuple(sorted(found, key=len, reverse=True))


def redact(text: object, secrets: Iterable[str] = ()) -> str:
    """把已登记的密钥取值原地换成 ***；长值先处理，避免短值把它切成两半后漏打码。"""
    out = str(text if text is not None else "")
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        if len(secret) >= 4:  # 1~3 字符的值不做替换：会把正常文字打穿，且不构成密钥泄露
            out = out.replace(secret, MASK)
    return out


# --- 降级链配置 ----------------------------------------------------------------

def resolve_fallbacks(
    primary: str,
    *,
    allowed: Iterable[str],
    source: Mapping[str, str] | None = None,
) -> list[str]:
    """降级链：未设 SEARCH_FALLBACK_PROVIDERS -> 默认 bing_html,ddg_html；显式空串 -> 不降级。

    过滤掉未知 provider、none、主 provider 自己和重复项（顺序即优先级）。
    "显式空串 = 关闭降级"是刻意的：想知道主路到底行不行的人必须能把降级关掉。
    """
    env: Mapping[str, str] = os.environ if source is None else source
    raw = env.get(FALLBACK_ENV)
    if raw is None:
        wanted: list[str] = list(DEFAULT_FALLBACKS)
    else:
        wanted = [part.strip().lower() for part in str(raw).split(",")]
    allowed_names = set(allowed)
    seen = {primary}
    chain: list[str] = []
    for name in wanted:
        if not name or name == "none" or name in seen or name not in allowed_names:
            continue
        seen.add(name)
        chain.append(name)
    return chain


# --- 错误码归一：HTTP 状态 -----------------------------------------------------

def http_status_error(status: int, label: str) -> tuple[str, str] | None:
    """上游 HTTP 状态 -> 稳定错误码 + 给人/模型看的 message；None = 交给通用 search_http_error。

    message 里只会出现变量名（SEARCH_TAVILY_API_KEY），永远不含 key 的任何片段。
    """
    if status in (401, 403):
        return AUTH_FAILED, (
            f"{label} 鉴权失败（HTTP {status}）：检索密钥无效或已过期，请轮换 {KEY_ENV}"
            f"（换新 key 后重启；线上可先把新 key 放进 {NEXT_KEY_ENV}，本进程会先用它重试一次，"
            "成功即内存内切过去，无需重启）。本次检索没有成功。"
        )
    if status == 429:
        return RATE_LIMITED, (
            f"{label} 限流（HTTP 429）：上游要求降速。建议等待 30–60 秒后重试，"
            "或降低检索频率/换用免 key 的 provider 后再试。本次检索没有成功。"
        )
    return None


def timeout_message(label: str, timeout: float) -> str:
    return (
        f"{label} 超时（{timeout:g}s 内没有响应）。建议稍后重试或调大 SEARCH_TIMEOUT_SECONDS"
        "（或换用降级链里的免 key provider）。本次检索没有成功。"
    )


def unreachable_message(label: str, detail: str) -> str:
    return (
        f"{label} 不可达（DNS/连接失败）：{detail}。"
        "本机网络可能被拦截（实测 DuckDuckGo 的 html 端点在某些网络里是 TCP 层超时）。"
        "本次检索没有成功。"
    )


# --- 进程内状态（/health 只读这里）---------------------------------------------

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {
    "last_ok_at": None,
    "last_error": None,
    "calls_ok": 0,
    "calls_failed": 0,
    "tavily_key": None,  # 轮换后内存内生效的 key；只在这里存在，绝不出这个模块
    "key_source": "primary",
}


def reset_state() -> None:
    """测试与运维用：把内存快照清回初始（不影响 .env）。"""
    with _LOCK:
        _STATE.update(
            {
                "last_ok_at": None,
                "last_error": None,
                "calls_ok": 0,
                "calls_failed": 0,
                "tavily_key": None,
                "key_source": "primary",
            }
        )


def _stats_locked() -> dict[str, Any]:
    """调用方必须已持锁：把四个"最近检索怎么样"的字段抄一份出去（dict 是拷贝，不会被外部改写）。"""
    error = _STATE["last_error"]
    return {
        "calls_ok": int(_STATE["calls_ok"]),
        "calls_failed": int(_STATE["calls_failed"]),
        "last_ok_at": _STATE["last_ok_at"],
        "last_error": dict(error) if isinstance(error, Mapping) else None,
    }


def record_event(
    ok: bool,
    provider: str,
    code: str | None = None,
    latency_ms: int | None = None,
) -> dict[str, Any]:
    """记一次检索结果；返回记完之后的内存快照（calls_*/last_ok_at/last_error）。

    两个写入方共用这一把锁：MCP 子进程经 POST /internal/search-events 报心跳（检索真跑在子进程
    里，后端自己一个字节都没发过），以及本进程内的 search()。谁也不许绕过它直接写 _STATE。

    为什么成功后**保留** last_error：/health 要能回答"最近有没有失败过"。只报当前健康会把
    上一分钟的 search_auth_failed 抹成一片绿 —— 那是另一种说谎。calls_ok/calls_failed 是单调
    计数器，只陈述事实，不替人下"健康/不健康"的结论。
    """
    at = now_iso()
    with _LOCK:
        if ok:
            _STATE["calls_ok"] += 1
            _STATE["last_ok_at"] = at
        else:
            _STATE["calls_failed"] += 1
            entry: dict[str, Any] = {"code": str(code or "search_failed"), "at": at}
            if provider:
                entry["provider"] = str(provider)
            if latency_ms is not None:
                entry["latency_ms"] = int(latency_ms)
            _STATE["last_error"] = entry
        return _stats_locked()


def stats() -> dict[str, Any]:
    """/health 的检索计数段：calls_ok / calls_failed / last_ok_at / last_error。

    与 health_state() 的分工：health_state() 报"配置成什么样"，这里报"最近跑成什么样"。
    last_ok_at 为 null 就是真的没记到过任何成功，绝不补一个看起来正常的值。
    """
    with _LOCK:
        return _stats_locked()


def note_ok() -> None:
    with _LOCK:
        _STATE["last_ok_at"] = now_iso()


def note_error(code: str) -> None:
    with _LOCK:
        _STATE["last_error"] = {"code": str(code), "at": now_iso()}


def last_ok_at() -> str | None:
    with _LOCK:
        return _STATE["last_ok_at"]


def last_error() -> dict[str, str] | None:
    with _LOCK:
        value = _STATE["last_error"]
        return dict(value) if isinstance(value, Mapping) else None


def active_key(source: Mapping[str, str] | None = None) -> tuple[str, str]:
    """当前该用哪把 tavily key，以及它是哪个槽位的：内存轮换值 > 主 key > NEXT。"""
    env: Mapping[str, str] = os.environ if source is None else source
    with _LOCK:
        rotated = _STATE["tavily_key"]
    if rotated:
        return str(rotated), "next"
    primary = (env.get(KEY_ENV) or "").strip()
    if primary:
        return primary, "primary"
    return (env.get(NEXT_KEY_ENV) or "").strip(), "next"


def has_usable_key(source: Mapping[str, str] | None = None) -> bool:
    key, _ = active_key(source)
    return bool(key)


def promote_next_key(key: str) -> None:
    """NEXT key 试成功 = 内存内切到 NEXT（不落盘、不复制到 .env、不打印）。"""
    with _LOCK:
        _STATE["tavily_key"] = key
        _STATE["key_source"] = "next"


def key_source(source: Mapping[str, str] | None = None) -> str:
    """"primary" | "next"：/health 据此显示线上轮换进行到哪一步。"""
    env: Mapping[str, str] = os.environ if source is None else source
    with _LOCK:
        if _STATE["tavily_key"]:
            return "next"
    if (env.get(KEY_ENV) or "").strip():
        return "primary"
    if (env.get(NEXT_KEY_ENV) or "").strip():
        return "next"
    return "primary"
