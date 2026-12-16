"""搜索 provider：把"去哪查"和"查回来怎么归一"切成两层。

四个 provider（契约 v1.3 P1；第 4 个是本机实测后补的，见下）：

* tavily     —— 需要 SEARCH_TAVILY_API_KEY（JSON API，最稳）；
* ddg_html   —— 不需要 key，抓 DuckDuckGo 的 HTML 结果页；
* bing_html  —— 不需要 key，抓 Bing 的 HTML 结果页。
  **为什么补这一个**：本机实测（2026-11-24）https://html.duckduckgo.com 与
  https://lite.duckduckgo.com 都是 ConnectTimeout（TCP 层被拦），而
  https://www.bing.com/search 返回 200。没有它，"无 key 也能真检索"这条路在本网络里是死的。
* none       —— **默认值**，什么都不查。

fail closed 是硬规则：默认 none，没有可用 provider 时 search() 返回
{"ok":false,"error":{"code":"search_not_configured",...}}，绝不返回空列表假装成功 ——
一个"看起来查过了"的空结果比一个明确错误危险得多（模型会拿记忆顶上并声称已检索）。
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from . import governance, normalize

log = logging.getLogger("app.tools.search.providers")

PROVIDER_ENV = "SEARCH_PROVIDER"
TAVILY_KEY_ENV = "SEARCH_TAVILY_API_KEY"
TIMEOUT_ENV = "SEARCH_TIMEOUT_SECONDS"
# 密钥治理（见 governance.py）：降级链与 NEXT key 轮换各占一行 .env。
FALLBACK_ENV = governance.FALLBACK_ENV
TAVILY_NEXT_KEY_ENV = governance.NEXT_KEY_ENV

DEFAULT_PROVIDER = "none"
AUTO = "auto"
PROVIDERS: tuple[str, ...] = ("tavily", "ddg_html", "bing_html", "none")
KEYED_PROVIDERS: tuple[str, ...] = ("tavily",)

DDG_HTML_URL = "https://html.duckduckgo.com/html/"
# 必须用 cn 主机：实测 www.bing.com/search 对同样的查询会返回一页"诱饵"结果（问 2024 图灵奖
# 却给"2024年_百度百科"），换到 cn.bing.com 立刻恢复正常。这不是解析问题，是上游行为。
BING_URL = "https://cn.bing.com/search"
TAVILY_URL = "https://api.tavily.com/search"
DEFAULT_TIMEOUT = float(os.getenv(TIMEOUT_ENV) or 8.0)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# html 端点用 class=result__a / result__snippet，lite 端点用 result-link / result-snippet；
# 两种都认，这样换端点不用改解析器。
_TITLE_CLASSES = ("result__a", "result-link")
_SNIPPET_CLASSES = ("result__snippet", "result-snippet")


class SearchError(RuntimeError):
    """把"上游出问题"变成带 code 的结构化错误（不抛给 stdio 循环）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def resolve_provider(requested: str | None = None, env: Mapping[str, str] | None = None) -> str:
    """显式参数 > SEARCH_PROVIDER > none；auto = 有 tavily key 就 tavily，否则 ddg_html。

    大小写不敏感；未知值原样返回（由 search() 给出 fail closed 的 search_provider_unknown）。
    """
    source = os.environ if env is None else env
    raw = requested if requested is not None else source.get(PROVIDER_ENV)
    text = str(raw or "").strip().lower()
    if not text:
        return DEFAULT_PROVIDER
    if text == AUTO:
        return "tavily" if (source.get(TAVILY_KEY_ENV) or "").strip() else "ddg_html"
    return text


def has_key(env: Mapping[str, str] | None = None) -> bool:
    """只认主 key（"配了没有"的原意）；轮换后是否可用看 has_usable_key。"""
    source = os.environ if env is None else env
    return bool((source.get(TAVILY_KEY_ENV) or "").strip())


def has_usable_key(env: Mapping[str, str] | None = None) -> bool:
    """主 key 或 NEXT key 任一存在就算"可用"（轮换期间两者共存是正常的）。"""
    return governance.has_usable_key(os.environ if env is None else env)


def unwrap_ddg_url(href: str) -> str:
    """DDG 的 html 端点把结果套成 //duckduckgo.com/l/?uddg=<编码>；lite 端点给的是直链。"""
    raw = (href or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    target = (parse_qs(parts.query or "").get("uddg") or [""])[0]
    return unquote(target) if target else raw


def _has_class(classes: str, wanted: Sequence[str]) -> bool:
    tokens = (classes or "").split()
    return any(name in tokens for name in wanted)


class _ResultParser(HTMLParser):
    """从 DDG 的结果页里抠 (标题, 链接, 摘要)：只认已知 class，其余一概忽略。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hits: list[normalize.Hit] = []
        self._mode: str | None = None
        self._tag = ""
        self._href = ""
        self._parts: list[str] = []

    def _begin(self, mode: str, tag: str, href: str = "") -> None:
        self._mode, self._tag, self._href, self._parts = mode, tag, href, []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: (value or "") for key, value in attrs}
        classes = attributes.get("class", "")
        if tag == "a" and _has_class(classes, _TITLE_CLASSES):
            self._begin("title", tag, attributes.get("href", ""))
        elif _has_class(classes, _SNIPPET_CLASSES):
            self._begin("snippet", tag)

    def handle_data(self, data: str) -> None:
        if self._mode is not None:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._mode is None or tag != self._tag:
            return
        text = " ".join("".join(self._parts).split())
        if self._mode == "title" and text:
            self.hits.append(normalize.Hit(text, unwrap_ddg_url(self._href), ""))
        elif self._mode == "snippet" and text and self.hits and not self.hits[-1].snippet:
            last = self.hits[-1]
            self.hits[-1] = normalize.Hit(last.title, last.url, text)
        self._mode, self._tag, self._href, self._parts = None, "", "", []


def parse_ddg_html(markup: str) -> list[normalize.Hit]:
    """纯函数：一段 DDG HTML -> Hit 列表（离线可单测）。"""
    parser = _ResultParser()
    parser.feed(markup or "")
    parser.close()
    return parser.hits


class _BingParser(HTMLParser):
    """Bing 的结果块是 <li class="b_algo"> .. <h2><a href>标题</a></h2> .. <p>摘要</p>。

    只跟踪 b_algo 的 li 深度：进入时重置一条记录，遇到 h2 里的锚点就记标题/链接，
    遇到第一个 p 就记摘要，离开这个 li 就收尾。广告横幅、相关搜索一概忽略。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hits: list[normalize.Hit] = []
        self._depth = 0  # 非 0 = 正处在一个 b_algo 结果块里（存它的 li 深度）
        self._li_depth = 0
        self._in_h2 = 0
        self._anchor_depth = 0
        self._in_p = 0
        self._title = ""
        self._href = ""
        self._title_parts: list[str] = []
        self._snippet_parts: list[str] = []

    def _reset(self) -> None:
        self._title, self._href = "", ""
        self._title_parts, self._snippet_parts = [], []
        self._in_h2 = self._anchor_depth = self._in_p = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: (value or "") for key, value in attrs}
        if tag == "li":
            self._li_depth += 1
            if self._depth == 0 and _has_class(attributes.get("class", ""), ("b_algo",)):
                self._depth = self._li_depth
                self._reset()
            return
        if self._depth == 0:
            return
        if tag == "h2":
            self._in_h2 += 1
        elif tag == "a" and self._in_h2 and not self._title:
            self._anchor_depth += 1
            self._href = attributes.get("href", "")
            self._title_parts = []
        elif tag == "p" and not self._in_p:
            self._in_p += 1

    def handle_data(self, data: str) -> None:
        if self._depth == 0:
            return
        if self._anchor_depth:
            self._title_parts.append(data)
        elif self._in_p:
            self._snippet_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._anchor_depth:
            self._anchor_depth = 0
            self._title = " ".join("".join(self._title_parts).split())
            return
        if tag == "h2" and self._in_h2:
            self._in_h2 -= 1
            return
        if tag == "p" and self._in_p:
            self._in_p -= 1
            return
        if tag == "li":
            if self._depth and self._li_depth == self._depth:
                title = self._title or " ".join("".join(self._title_parts).split())
                if title and self._href:
                    self.hits.append(
                        normalize.Hit(
                            title,
                            self._href,
                            " ".join("".join(self._snippet_parts).split()),
                        )
                    )
                self._depth = 0
                self._reset()
            self._li_depth = max(self._li_depth - 1, 0)


def parse_bing_html(markup: str) -> list[normalize.Hit]:
    """纯函数：一段 Bing HTML -> Hit 列表（离线可单测）。"""
    parser = _BingParser()
    parser.feed(markup or "")
    parser.close()
    return parser.hits


def tavily_hits(payload: Any) -> list[normalize.Hit]:
    """Tavily 的 {"results":[{title,url,content}]} -> Hit 列表（纯函数）。"""
    raw = payload.get("results") if isinstance(payload, Mapping) else None
    hits: list[normalize.Hit] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            continue
        hits.append(
            normalize.Hit(
                str(item.get("title") or ""),
                str(item.get("url") or ""),
                str(item.get("content") or ""),
            )
        )
    return hits


@contextmanager
def _client(client: httpx.Client | None, timeout: float) -> Iterator[httpx.Client]:
    """有注入用注入（测试用 MockTransport），没有就现开一个，出了 with 就关。"""
    if client is not None:
        yield client
        return
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"user-agent": USER_AGENT, "accept-language": "zh-CN,zh;q=0.9,en;q=0.8"},
    ) as made:
        yield made


def _check(response: httpx.Response, label: str) -> None:
    """HTTP 状态 -> 稳定错误码（401/403 鉴权、429 限流，其余走通用 search_http_error）。"""
    if response.status_code == 200:
        return
    classified = governance.http_status_error(response.status_code, label)
    if classified is not None:
        code, message = classified
        raise SearchError(code, message)
    raise SearchError(
        "search_http_error",
        f"{label} 返回 HTTP {response.status_code}（上游拒绝，本次检索没有成功）",
    )


def _network_error(exc: httpx.HTTPError, label: str, timeout: float) -> SearchError:
    """传输层异常 -> 两类稳定码：超时 search_timeout / 其余（DNS、连接被拒/被拦）search_unreachable。

    ConnectTimeout 同时是 TimeoutException 与 ConnectError 的子类，所以先判超时。
    """
    if isinstance(exc, httpx.TimeoutException):
        return SearchError(governance.TIMEOUT, governance.timeout_message(label, timeout))
    detail = f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__
    return SearchError(governance.UNREACHABLE, governance.unreachable_message(label, detail))


def ddg_search(
    query: str,
    max_results: int,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[normalize.Hit]:
    """抓 DDG 的 html 端点（GET + UA；POST 会被某些出口当表单提交拦）。"""
    with _client(client, timeout) as http:
        try:
            response = http.get(DDG_HTML_URL, params={"q": query})
        except httpx.HTTPError as exc:
            raise _network_error(exc, "DuckDuckGo", timeout) from exc
    _check(response, "DuckDuckGo")
    return parse_ddg_html(response.text)


def bing_search(
    query: str,
    max_results: int,
    *,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[normalize.Hit]:
    """抓 Bing 的 HTML 结果页（无 key 的备选路，本机实测可达）。

    已知局限（实测，不隐瞒）：无 cookie 的裸请求对"首个词是常用词"的中文长查询会被 Bing
    降级成首词检索（问"图灵奖 2024 获得者是谁"返回一堆"图"字结果）。这是上游行为，不是解析
    问题；要稳定质量请配 tavily。这里不做启发式纠偏 —— 猜错比查不到更坏。
    """
    with _client(client, timeout) as http:
        try:
            response = http.get(BING_URL, params={"q": query, "setlang": "zh-CN"})
        except httpx.HTTPError as exc:
            raise _network_error(exc, "Bing", timeout) from exc
    _check(response, "Bing")
    return parse_bing_html(response.text)


def tavily_search(
    query: str,
    max_results: int,
    *,
    api_key: str,
    client: httpx.Client | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[normalize.Hit]:
    body = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "search_depth": "basic",
        "include_answer": False,
        "include_raw_content": False,
    }
    with _client(client, timeout) as http:
        try:
            response = http.post(TAVILY_URL, json=body)
        except httpx.HTTPError as exc:
            raise _network_error(exc, "Tavily", timeout) from exc
    _check(response, "Tavily")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SearchError("search_bad_response", f"Tavily 返回的不是 JSON：{exc}") from exc
    return tavily_hits(payload)


def _fetch(
    name: str,
    query: str,
    limit: int,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None,
    timeout: float,
    api_key: str | None = None,
) -> list[normalize.Hit]:
    if name == "tavily":
        return tavily_search(
            query,
            limit,
            api_key=api_key if api_key is not None else (env.get(TAVILY_KEY_ENV) or "").strip(),
            client=client,
            timeout=timeout,
        )
    if name == "bing_html":
        return bing_search(query, limit, client=client, timeout=timeout)
    return ddg_search(query, limit, client=client, timeout=timeout)


def _attempt(
    name: str,
    text: str,
    limit: int,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None,
    timeout: float,
) -> list[normalize.Hit]:
    """一次尝试。tavily 鉴权失败且配了 NEXT key 时：立刻用 NEXT 重试一次，成功就内存内切过去。

    轮换顺序是硬要求：**先放新 key（NEXT），再吊销旧 key**。所以这里不能"失败就认输"，否则
    吊销旧 key 的那一刻线上检索会硬停 —— 而用 NEXT 重试成功之后，本进程后续调用直接用 NEXT，
    再也不会去撞那把已吊销的 key。
    """
    key, source_slot = governance.active_key(env)
    if name != "tavily":
        return _fetch(name, text, limit, env=env, client=client, timeout=timeout)
    try:
        return _fetch(name, text, limit, env=env, client=client, timeout=timeout, api_key=key)
    except SearchError as exc:
        next_key = (env.get(TAVILY_NEXT_KEY_ENV) or "").strip()
        if exc.code != governance.AUTH_FAILED or not next_key or next_key == key:
            raise
        hits = _fetch(name, text, limit, env=env, client=client, timeout=timeout, api_key=next_key)
        governance.promote_next_key(next_key)
        log.warning(
            "search key rotated: provider=%s rejected_key_slot=%s code=%s -> now using key_source=next",
            name,
            source_slot,
            exc.code,
        )
        return hits


def health_state(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """GET /health 的 search 段：结构化状态，**零密钥材料**（只有 provider 名和槽位名）。

    last_ok_at / last_error 是进程内存里最近一次 search() 的结果快照（不落盘）；MCP 子进程与后端
    是两个进程，所以后端这里反映的是"后端进程自己发出过的检索" —— 有就报，没有就是 null，
    绝不编造（编一个"看起来正常"的健康值比报 null 危险）。
    """
    source = os.environ if env is None else env
    name = resolve_provider(None, source)
    configured = bool(
        name in PROVIDERS
        and name != "none"
        and (name not in KEYED_PROVIDERS or has_usable_key(source))
    )
    return {
        "provider": name,
        "configured": configured,
        "fallbacks": governance.resolve_fallbacks(name, allowed=PROVIDERS, source=source),
        "last_ok_at": governance.last_ok_at(),
        "last_error": governance.last_error(),
        "key_source": governance.key_source(source),
    }


def search(
    query: object,
    max_results: object = None,
    *,
    provider: str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """唯一的入口：永远返回结构化 dict，永远不抛（stdio MCP 循环不能死）。

    成功 -> {"ok": true, "provider", "count", "results", "latency_ms"}；走了降级链再补
    degraded_from / degraded_reason / attempts（如实标注，不隐瞒）。
    失败 -> {"ok": false, "error": {"code", "message"}, "results": []}；全失败时 error 是**主
    provider 的**错误，外加 attempts 数组（每项 {provider, code}）。
    """
    started = time.monotonic()
    limit = normalize.clamp_max_results(max_results)
    text = query.strip() if isinstance(query, str) else ""
    source = os.environ if env is None else env
    secrets = governance.secret_values(source)

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    def failure(
        code: str,
        message: str,
        provider_name: str | None = None,
        attempts: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """所有错误都从这里出去：统一脱敏 + 记一次内存态 last_error（fail closed 的形状）。"""
        governance.note_error(code)
        extra: dict[str, Any] = {}
        if attempts:
            extra["attempts"] = attempts
        return normalize.error_payload(
            code,
            governance.redact(message, secrets),
            provider=provider_name,
            latency_ms=elapsed(),
            **extra,
        )

    if not text:
        return failure("search_query_required", "缺少必填参数 query（要检索什么）")

    name = resolve_provider(provider, source)
    if name not in PROVIDERS:
        return failure(
            "search_provider_unknown",
            f"未知搜索 provider {name!r}：可选 {list(PROVIDERS)} 或 {AUTO}",
            name,
        )
    if name == "none":
        return failure(
            "search_not_configured",
            "没有可用的搜索 provider（fail closed）。SEARCH_PROVIDER 默认就是 none："
            "真实检索需设 SEARCH_PROVIDER=ddg_html 或 SEARCH_PROVIDER=bing_html（都无需 key），"
            f"或用 SEARCH_PROVIDER=tavily 并配 {TAVILY_KEY_ENV}。"
            "这次没有做任何检索，请不要声称已经查过。",
            name,
        )
    if name in KEYED_PROVIDERS and not has_usable_key(source):
        # 主 provider 没配好 = 配置错误，不是"上游失败"：直接报，不去偷偷降级
        # （否则测试和运维都会以为 tavily 是好的）。
        return failure(
            "search_not_configured",
            f"SEARCH_PROVIDER={name} 需要 {TAVILY_KEY_ENV}（或 {TAVILY_NEXT_KEY_ENV}），但它没有配置。"
            "这次没有做任何检索，请不要声称已经查过。",
            name,
        )

    primary = name
    chain = governance.resolve_fallbacks(primary, allowed=PROVIDERS, source=source)
    attempts: list[dict[str, str]] = []
    first: tuple[str, str] | None = None
    # degraded_reason 只记"真的试过的那一跳"为什么死：被跳过的配置项（例如没 key 的 tavily）
    # 只是配置事实，不该冒充降级原因。
    last_failure_code: str | None = None

    for candidate in [primary, *chain]:
        if candidate in KEYED_PROVIDERS and not has_usable_key(source):
            code = "search_not_configured"
            attempts.append({"provider": candidate, "code": code})
            if first is None:
                first = (code, f"{candidate} 需要 {TAVILY_KEY_ENV} 才能作为降级目标。")
            continue
        try:
            hits = _attempt(
                candidate,
                text,
                limit,
                env=source,
                client=client,
                timeout=timeout or DEFAULT_TIMEOUT,
            )
        except SearchError as exc:
            attempts.append({"provider": candidate, "code": exc.code})
            last_failure_code = exc.code
            if first is None:
                first = (exc.code, exc.message)
            log.warning("search attempt failed provider=%s code=%s", candidate, exc.code)
            if exc.code not in governance.DEGRADABLE:
                # 不可降级的失败（例如结果页解析不出东西）：换 provider 也救不回来 → 立刻 fail closed。
                return failure(exc.code, exc.message, candidate, attempts)
            continue
        except Exception as exc:  # noqa: BLE001 - 任何意外都变成结构化错误，绝不穿出去
            code = "search_failed"
            message = f"{candidate} 检索失败：{exc.__class__.__name__}: {exc}"
            attempts.append({"provider": candidate, "code": code})
            if first is None:
                first = (code, message)
            log.warning("search attempt crashed provider=%s code=%s", candidate, code)
            return failure(code, message, candidate, attempts)

        payload = normalize.results_payload(
            hits, provider=candidate, max_results=limit, latency_ms=elapsed(), query=text
        )
        if not payload["results"]:
            # 空结果不是"没找到"，而是"上游没给出能用的东西"：同样 fail closed。
            attempts.append({"provider": candidate, "code": "search_no_results"})
            return failure(
                "search_no_results",
                f"{candidate} 没有解析出任何可用来源（可能被上游拦截，或结果页结构变了）。"
                "请不要编造检索结果。",
                candidate,
                attempts,
            )
        if candidate != primary:
            reason = last_failure_code or "search_failed"
            payload["degraded_from"] = primary
            payload["degraded_reason"] = reason
            log.warning("search degraded from=%s to=%s reason=%s", primary, candidate, reason)
        if attempts:
            payload["attempts"] = attempts
        governance.note_ok()
        return payload

    code, message = first or ("search_failed", "所有检索路径都没有成功。")
    return failure(code, message, primary, attempts)
