#!/usr/bin/env node
/**
 * Cordis sidecar（契约 §3.6，A+C 方案的 C 端）。
 *
 * 协议：stdin 一行一个 NDJSON 请求 {id, tool, arguments} -> stdout 一行一个 NDJSON 响应
 * {id, ok, result|error}。没有握手、没有 banner：stdout 只允许出现协议行。
 *
 * 为什么自己写：pycordis 在 Windows 上起不来（os.pipe + pass_fds 是 POSIX 专有），
 * 而这里的往返实测 0.224 ms/次，延迟根本不是问题。换回 pycordis 只换传输层。
 *
 * 三条硬约束：
 * 1. 插件只读、只登记白名单里的（与 backend/app/cordis_bridge.py 的 PLUGIN_ALLOWLIST 对齐）；
 * 2. 任何异常 -> {ok:false,error}，进程绝不为一次调用而死；
 * 3. 父进程消失（stdin EOF/close = lifespan 之外的第二道保险）-> 立刻自退。
 */
import os from "node:os";
import process from "node:process";
import readline from "node:readline";

const PLUGIN_ALLOWLIST = new Set(["system_info", "search"]);

// 联网检索插件只做 GET：不写文件、不起进程、不带凭据。超时必须自己收口，
// 否则 Node 的 fetch 会把整条 NDJSON 调用挂住（Python 侧 10s 就判死并重启 sidecar）。
//
// 三层时间预算（P1：从"单引擎一次 GET"升级成"多引擎并发聚合"）：
// * 总预算   TOTAL_BUDGET_MS（默认 8s）：一次 search 调用的天花板，谁也不能把它拖过去；
// * 单引擎   ENGINE_TIMEOUT_MS（默认 5s）：单个引擎的硬上限（含连接、读体、解析）；
// * 早退宽限 GRACE_MS（默认 1.2s）：一旦已经有引擎交回结果，仍未返回的引擎最多再等这么久
//   就被放弃并记进 skipped。没有这一层，一个 TCP 层被拦的引擎会让每次调用白等满 5s
//   （本机实测 DuckDuckGo 就是这样），"第二路更快"会变成一句空话。
const TOTAL_BUDGET_MS = numberEnv("CORDIS_SEARCH_TIMEOUT_MS", 8000);
const ENGINE_TIMEOUT_MS = numberEnv("CORDIS_SEARCH_ENGINE_TIMEOUT_MS", 5000);
const GRACE_MS = numberEnv("CORDIS_SEARCH_GRACE_MS", 1200);

const SEARCH_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";
const SEARCH_HEADERS = {
  "user-agent": SEARCH_UA,
  "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
  accept: "text/html,application/xhtml+xml",
};

// 引擎优先级 = 这个列表的顺序（先出现的排前面）。可判定性上的理由：cross 检索要的是"多个独立
// 索引都说同一件事"，所以优先级只决定同分时的次序，跨引擎命中次数永远排在第一关键字。
//
// 为什么默认顺序是 so_html 在前而不是 bing_html：
// 本机实测（2026-11-28）Bing 的 HTML 结果页对"2024 年图灵奖颁给了谁"返回的是**随机诱饵页**
// （"双色球开奖"、"2024年_百度百科"、"Q块世界"），换 cn/www、换 form/setlang/count 都一样；
// 而 360 的 HTML 结果页返回的正是这条新闻（澎湃/网易/东方财富/知乎）。Bing 仍留在链上
// （别的出口它是对的，且它是免 key 的通用兜底），只是不作为第一优先。
//
// 2026-11-29 用 scripts/rank_search_engines.py 复测（6 类 query × 每引擎单独调用 + tavily 参照），
// 结论一致，并且找到了比"诱饵页"更硬的理由：**顺序会决定聚合质量的分配**。
// * ddg_html 6/6 条 query 全部 search_timeout（TCP 层被拦），留在链尾只作出口变化的兜底；
// * bing_html 结果更多（8 条 / 7 个域名），但对"2024 年图灵奖颁给了谁"仍复现降级：
//   8 条里没有一条提到图灵奖（"2024年_百度百科"/"豆瓣 2024 年度电影榜单"/…），答对率只有 5/6；
// * 聚合计 8 条、同域最多 2 条，而引擎间 url 几乎不重合（cross_engine_hits 全 0），所以排在最前的
//   引擎会把自己那份铺满 top-8：把 bing_html 放首位后，so_html 的贡献从 3.5 条掉到 0 条，
//   聚合独立域名数中位数 7.0 -> 6.5，"多源核查"那条 query 从 8 域/rel 0.50 掉到 6 域/rel 0.00。
// 也就是说 so_html 的价值不在"它自己结果多"（它只有 3.5 条），而在"它是唯一每条 query 都答对的
// 那一路，且它那几条正是 Bing 给不出的独立来源"。换顺序前先跑一遍那个脚本，别凭印象改。
const DEFAULT_ENGINES = "so_html,bing_html,ddg_html";

// 与 backend/app/tools/search/governance.py 完全同一套错误码（上层可以据此分支）：
const CODES = {
  AUTH: "search_auth_failed",
  RATE: "search_rate_limited",
  TIMEOUT: "search_timeout",
  UNREACHABLE: "search_unreachable",
  HTTP: "search_http_error",
  NO_RESULTS: "search_no_results",
  NOT_CONFIGURED: "search_not_configured",
};

// 同一域名最多留几条：聚合的价值在"多来源"，两条已经足够互相印证，再多只是在挤上下文。
const PER_DOMAIN_CAP = 2;
// 二级后缀：用来把 news.qq.com / beian.miit.gov.cn 归到可注册域名（"独立来源"按它数）。
const SECOND_LEVEL = new Set(["com", "net", "org", "gov", "edu", "co", "ac", "or", "ne", "go", "ad"]);

function numberEnv(name, fallback) {
  const raw = Number(process.env[name]);
  return Number.isFinite(raw) && raw > 0 ? Math.trunc(raw) : fallback;
}

/** 真的去读系统（不是硬编码）：平台/CPU/内存/Node 版本/工作目录。 */
function systemInfo() {
  const cpus = os.cpus();
  return {
    platform: os.platform(),
    arch: os.arch(),
    cpu_count: cpus.length,
    cpu_model: String(cpus[0]?.model ?? "").trim(),
    node: process.version,
    os_release: os.release(),
    hostname: os.hostname(),
    memory_total_mb: Math.round(os.totalmem() / 1048576),
    memory_free_mb: Math.round(os.freemem() / 1048576),
    uptime_s: Math.round(os.uptime()),
    cwd: process.cwd(),
    pid: process.pid,
    node_executable: process.execPath,
  };
}

// -- HTML 小工具（不引 DOM 库：sidecar 只依赖 Node 内置模块）---------------------

const NAMED_ENTITIES = {
  amp: "&",
  lt: "<",
  gt: ">",
  quot: '"',
  apos: "'",
  nbsp: " ",
  ensp: " ",
  emsp: " ",
  hellip: "…",
  mdash: "—",
  ndash: "–",
  ldquo: "“",
  rdquo: "”",
  lsquo: "‘",
  rsquo: "’",
  middot: "·",
};

/** 实体解码：结果页里的 &#0183; / &amp; / &ensp; 会原样进模型上下文，必须先还原成人话。 */
function decodeEntities(text) {
  return String(text || "")
    .replace(/&#x([0-9a-f]+);/gi, (match, hex) => fromCodePoint(parseInt(hex, 16), match))
    .replace(/&#(\d+);/g, (match, dec) => fromCodePoint(parseInt(dec, 10), match))
    .replace(/&([a-z]+);/gi, (match, name) => {
      const value = NAMED_ENTITIES[String(name).toLowerCase()];
      return value === undefined ? match : value;
    });
}

function fromCodePoint(codepoint, fallback) {
  if (!Number.isFinite(codepoint) || codepoint <= 0 || codepoint > 0x10ffff) return fallback;
  try {
    return String.fromCodePoint(codepoint);
  } catch {
    return fallback;
  }
}

/** 取一个 HTML 标签属性值（属性里可能有 &amp;，所以取出来顺手解码）。 */
function attrOf(attrs, name) {
  const target = String(name || "").toLowerCase();
  const text = String(attrs || "");
  let i = 0;
  while (i < text.length) {
    const eq = text.indexOf("=", i);
    if (eq < 0) return "";
    const rawName = text.slice(i, eq).trim().toLowerCase().split(/\s+/).pop();
    let j = eq + 1;
    while (j < text.length && /\s/.test(text[j])) j += 1;
    const quote = text[j];
    if (quote === '"' || quote === "'") {
      const end = text.indexOf(quote, j + 1);
      if (end < 0) return "";
      if (rawName === target) return decodeEntities(text.slice(j + 1, end)).trim();
      i = end + 1;
    } else {
      const end = text.indexOf(" ", j);
      const stop = end < 0 ? text.length : end;
      if (rawName === target) return decodeEntities(text.slice(j, stop)).trim();
      i = stop + 1;
    }
  }
  return "";
}

function stripTags(html) {
  const withoutTags = String(html || "").replace(/<[^>]*>/g, " ");
  return decodeEntities(withoutTags).replace(/\s+/g, " ").trim();
}

function hostOf(url) {
  try {
    return new URL(String(url || "")).hostname.toLowerCase();
  } catch {
    return "";
  }
}

/** 可注册域名（"独立来源"的计数单位）：news.qq.com -> qq.com，beian.miit.gov.cn -> miit.gov.cn。 */
function domainOf(url) {
  const host = hostOf(url);
  if (!host) return "";
  const labels = host.split(".").filter(Boolean);
  if (labels.length <= 2) return labels.join(".");
  const tail = labels.slice(-2);
  const deeper = SECOND_LEVEL.has(tail[0]) && labels.length >= 3;
  return deeper ? labels.slice(-3).join(".") : tail.join(".");
}

/** 跨引擎去重键：同一篇文章在不同索引里的 url 常有 utm/尾斜杠/锚点差异。 */
function urlKeyOf(url) {
  const raw = String(url || "").trim().split("#")[0];
  if (!raw) return "";
  try {
    const parsed = new URL(raw);
    const drop = new Set(["utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "spm"]);
    const kept = [...parsed.searchParams.entries()].filter(([key]) => !drop.has(key.toLowerCase()));
    const search = kept.length ? "?" + new URLSearchParams(kept).toString() : "";
    return (parsed.hostname.toLowerCase().replace(/^www\./, "") + parsed.pathname.replace(/\/+$/, "") + search).toLowerCase();
  } catch {
    return raw.toLowerCase();
  }
}

/** 结果页里指向搜索站自己的链接（跳转页/AI 卡片/站内页）不是来源，直接丢掉。 */
function isSelfHosted(url, ownHosts) {
  const host = hostOf(url);
  if (!host) return true;
  return ownHosts.some((own) => host === own || host.endsWith("." + own));
}

// -- 各引擎的结果页解析 --------------------------------------------------------

/** Bing：只认 li.b_algo 块（广告/相关搜索忽略）。 */
function parseBingResults(html, limit) {
  const results = [];
  for (const block of String(html || "").split(/<li\b/i)) {
    if (results.length >= limit) break;
    if (!/b_algo/i.test(block.slice(0, 160))) continue;
    const heading = block.match(/<h2[^>]*>([\s\S]*?)<\/h2>/i);
    if (!heading) continue;
    const anchor = heading[1].match(/<a\b([^>]*)>([\s\S]*?)<\/a>/i);
    if (!anchor) continue;
    const url = attrOf(anchor[1], "href");
    const title = stripTags(anchor[2]);
    if (!url || !title || isSelfHosted(url, ["bing.com"])) continue;
    const para = block.match(/<p\b[^>]*>([\s\S]*?)<\/p>/i);
    results.push({ title, url, snippet: para ? stripTags(para[1]) : "" });
  }
  return results;
}

/** DuckDuckGo：html 端点用 class=result__a / result__snippet，真地址在 uddg 参数里。 */
function parseDdgResults(html, limit) {
  const text = String(html || "");
  const snippets = [...text.matchAll(/<a\b([^>]*class="[^"]*(?:result__snippet|result-snippet)[^"]*"[^>]*)>([\s\S]*?)<\/a>/gi)].map(
    (match) => stripTags(match[2])
  );
  const results = [];
  for (const match of text.matchAll(/<a\b([^>]*class="[^"]*(?:result__a|result-link)[^"]*"[^>]*)>([\s\S]*?)<\/a>/gi)) {
    if (results.length >= limit) break;
    const url = unwrapDdgUrl(attrOf(match[1], "href"));
    const title = stripTags(match[2]);
    if (!url || !title || isSelfHosted(url, ["duckduckgo.com"])) continue;
    results.push({ title, url, snippet: snippets[results.length] || "" });
  }
  return results;
}

function unwrapDdgUrl(href) {
  const raw = String(href || "").trim();
  if (!raw) return "";
  const encoded = raw.match(/[?&]uddg=([^&]+)/);
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch {
      return raw;
    }
  }
  if (raw.startsWith("//")) return "https:" + raw;
  return raw;
}

/**
 * 360：结果块是 <h3 class="res-title">（class 前后空格不稳定，所以按属性整体匹配），
 * 真地址在 a 的 data-mdurl 上（href 是 so.com/link 跳转）。
 */
function parseSoResults(html, limit) {
  const text = String(html || "");
  const results = [];
  for (const match of text.matchAll(/<h3\b([^>]*)>([\s\S]*?)<\/h3>/gi)) {
    if (results.length >= limit) break;
    if (!/res-title/i.test(match[1])) continue;
    const anchor = match[2].match(/<a\b([^>]*)>([\s\S]*?)<\/a>/i);
    if (!anchor) continue;
    const url = attrOf(anchor[1], "data-mdurl") || attrOf(anchor[1], "href");
    const title = stripTags(anchor[2]);
    if (!url || !title || isSelfHosted(url, ["so.com", "360.cn"])) continue;
    const tail = text.slice((match.index ?? 0) + match[0].length, (match.index ?? 0) + match[0].length + 2500);
    const summary =
      tail.match(/data-result-summary[^>]*>([\s\S]*?)<\/span>/i) || tail.match(/class="res-desc"[^>]*>([\s\S]*?)<\/p>/i);
    results.push({ title, url, snippet: summary ? stripTags(summary[1]) : "" });
  }
  return results;
}

// -- 引擎表 -------------------------------------------------------------------

const ENGINES = {
  so_html: {
    label: "360",
    fallback: "https://www.so.com/s",
    build: (base, query) => base + "?q=" + encodeURIComponent(query),
    parse: parseSoResults,
  },
  bing_html: {
    label: "Bing",
    fallback: "https://cn.bing.com/search",
    build: (base, query) => base + "?q=" + encodeURIComponent(query) + "&setlang=zh-CN",
    parse: parseBingResults,
  },
  ddg_html: {
    label: "DuckDuckGo",
    fallback: "https://html.duckduckgo.com/html/",
    build: (base, query) => base + "?q=" + encodeURIComponent(query),
    parse: parseDdgResults,
  },
};

/** 端点可换：CORDIS_SEARCH_ENDPOINT_<引擎名> 覆盖单个引擎，CORDIS_SEARCH_ENDPOINT 是 Bing 的旧名。 */
function endpointOf(name) {
  const specific = (process.env["CORDIS_SEARCH_ENDPOINT_" + name.toUpperCase()] || "").trim();
  if (specific) return specific;
  if (name === "bing_html") {
    const legacy = (process.env.CORDIS_SEARCH_ENDPOINT || "").trim();
    if (legacy) return legacy;
  }
  return ENGINES[name].fallback;
}

function resolveEngineNames() {
  const raw = (process.env.CORDIS_SEARCH_ENGINES || DEFAULT_ENGINES).trim();
  const names = [];
  for (const part of raw.split(",")) {
    const name = part.trim().toLowerCase();
    if (!name || name === "none" || names.includes(name)) continue;
    if (!Object.prototype.hasOwnProperty.call(ENGINES, name)) continue; // 未知名字不是错误：忽略并继续
    names.push(name);
  }
  return names;
}

// -- 单引擎执行 ---------------------------------------------------------------

class EngineError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

function statusError(status, label) {
  if (status === 401 || status === 403) {
    return new EngineError(
      CODES.AUTH,
      `${label} 鉴权失败（HTTP ${status}）：结果页端点拒绝了这个请求，请换端点或降低频率`
    );
  }
  if (status === 429) {
    return new EngineError(CODES.RATE, `${label} 限流（HTTP 429）：上游要求降速，建议 30–60 秒后重试`);
  }
  return new EngineError(CODES.HTTP, `${label} 结果页返回 HTTP ${status}`);
}

function transportError(err, label, budgetMs) {
  const name = String(err?.name || "");
  const detail = String(err?.message ?? err);
  if (name === "AbortError" || name === "TimeoutError" || /aborted|timeout/i.test(detail)) {
    return new EngineError(CODES.TIMEOUT, `${label} 超时（${budgetMs}ms 内没有响应）`);
  }
  return new EngineError(CODES.UNREACHABLE, `${label} 不可达（DNS/连接失败）：${detail}`);
}

/** 给一个 promise 加硬截止：即使底层 fetch 不理会 abort，也一定会有人把这次等待收口。 */
function withDeadline(promise, budgetMs, message, onTimeout) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const handle = setTimeout(() => {
      if (settled) return;
      settled = true;
      try {
        onTimeout?.();
      } catch {
        /* abort 失败不影响判定 */
      }
      reject(new EngineError(CODES.TIMEOUT, message));
    }, budgetMs);
    promise.then(
      (value) => {
        if (settled) return;
        settled = true;
        clearTimeout(handle);
        resolve(value);
      },
      (error) => {
        if (settled) return;
        settled = true;
        clearTimeout(handle);
        reject(error instanceof EngineError ? error : transportError(error, message, budgetMs));
      }
    );
  });
}

async function runEngine(name, query, candidates, deadline, controller) {
  const spec = ENGINES[name];
  const started = Date.now();
  const budget = Math.min(ENGINE_TIMEOUT_MS, Math.max(1, deadline - started));
  const url = spec.build(endpointOf(name), query);
  const timeoutMessage = `${spec.label} 超时（${budget}ms 内没有响应）`;

  const attempt = (async () => {
    let response;
    try {
      response = await fetch(url, { headers: SEARCH_HEADERS, signal: controller.signal });
    } catch (err) {
      throw transportError(err, spec.label, budget);
    }
    if (!response.ok) throw statusError(response.status, spec.label);
    let markup;
    try {
      markup = await response.text();
    } catch (err) {
      throw transportError(err, spec.label, budget);
    }
    const results = spec.parse(markup, candidates);
    if (!results.length) {
      throw new EngineError(
        CODES.NO_RESULTS,
        `${spec.label} 没有解析出任何可用结果（上游可能改了结构或被拦）`
      );
    }
    return { engine: name, results, latency_ms: Date.now() - started };
  })();

  return withDeadline(attempt, budget, timeoutMessage, () => controller.abort());
}

// -- 聚合：跨引擎去重 -> 排序 -> 域名上限 ---------------------------------------

/**
 * 同一 url 在多引擎出现 -> 一个结果 + engines[] 各是谁。
 * 排序三关键字：跨引擎命中次数 desc -> 引擎优先级 asc -> 该引擎里的名次 asc。
 */
function mergeAcrossEngines(perEngine, priorityOf) {
  const groups = new Map();
  perEngine.forEach((outcome) => {
    const priority = priorityOf(outcome.engine);
    outcome.results.forEach((item, rank) => {
      const key = urlKeyOf(item.url);
      if (!key) return;
      let group = groups.get(key);
      if (!group) {
        group = { engines: new Set(), best: null };
        groups.set(key, group);
      }
      group.engines.add(outcome.engine);
      const better =
        !group.best ||
        priority < group.best.priority ||
        (priority === group.best.priority && rank < group.best.rank);
      if (better) group.best = { engine: outcome.engine, priority, rank, title: item.title, url: item.url, snippet: item.snippet };
    });
  });

  const merged = [...groups.values()].map((group) => ({
    title: group.best.title,
    url: group.best.url,
    snippet: group.best.snippet,
    engine: group.best.engine,
    engines: [...group.engines].sort((a, b) => priorityOf(a) - priorityOf(b)),
    cross_engine_hits: group.engines.size,
    domain: domainOf(group.best.url),
    _priority: group.best.priority,
    _rank: group.best.rank,
  }));
  merged.sort(
    (a, b) =>
      b.cross_engine_hits - a.cross_engine_hits || a._priority - b._priority || a._rank - b._rank
  );
  return merged;
}

function capPerDomain(merged, limit) {
  const perDomain = new Map();
  const picked = [];
  for (const item of merged) {
    if (picked.length >= limit) break;
    const domain = item.domain || hostOf(item.url);
    const used = perDomain.get(domain) || 0;
    if (used >= PER_DOMAIN_CAP) continue;
    perDomain.set(domain, used + 1);
    picked.push(item);
  }
  return picked;
}

function publicResult(item, index) {
  return {
    rank: index + 1,
    title: item.title,
    url: item.url,
    snippet: item.snippet,
    engine: item.engine,
    engines: item.engines,
    domain: item.domain,
    cross_engine_hits: item.cross_engine_hits,
  };
}

/**
 * 等引擎集合：全部落地就结束；一旦已经有引擎交回结果，仍在跑的引擎最多再给 graceMs 宽限。
 * 返回那一刻仍未落地的引擎由调用方 abort 并记进 skipped（"慢"也是事实，不能藏）。
 *
 * 为什么宽限的触发条件是"已经有结果"而不是"已经收够 max_results"：本机实测 DuckDuckGo 是
 * TCP 层常挂，若个别引擎给的结果本来就少于 max_results，"收够"永远不成立，于是一次调用会白等
 * 满单引擎上限（5s）—— 那正好把第二路变成最慢的一路。而宽限窗口（默认 1.8s）足以让一个正常
 * 引擎把它那份交上来。
 */
function watchEngines(jobs, graceMs) {
  return new Promise((resolve) => {
    const outcomes = new Array(jobs.length).fill(null);
    let finished = 0;
    let grace = null;
    const settle = () => {
      if (grace) {
        clearTimeout(grace);
        grace = null;
      }
      resolve(outcomes);
    };
    const check = () => {
      if (finished === jobs.length) return settle();
      const gathered = outcomes.reduce(
        (total, outcome) => total + (outcome && outcome.ok ? outcome.value.results.length : 0),
        0
      );
      if (!grace && gathered > 0) grace = setTimeout(settle, graceMs);
    };
    jobs.forEach((job, index) => {
      job
        .then(
          (value) => {
            outcomes[index] = { ok: true, value };
          },
          (error) => {
            outcomes[index] = { ok: false, error };
          }
        )
        .then(() => {
          finished += 1;
          check();
        });
    });
    check();
  });
}

/** search 插件：多引擎并发聚合（第二路的"多源"能力就在这个函数里）。 */
async function search(args) {
  const query = String((args && args.query) || "").trim();
  if (!query) throw new Error("search 插件缺少必填参数 query");
  const asked = Number((args && args.max_results) || 5);
  const limit = Math.max(1, Math.min(Number.isFinite(asked) ? Math.trunc(asked) : 5, 20));
  // 单引擎多抓一点（后面要跨引擎合并、按域名裁剪），但不超过 20：再多只是浪费带宽。
  const candidates = Math.max(limit * 2, 8);
  const started = Date.now();

  const names = resolveEngineNames();
  if (!names.length) {
    return {
      ok: false,
      error: {
        code: CODES.NOT_CONFIGURED,
        message:
          "没有可用的检索引擎（fail closed）：CORDIS_SEARCH_ENGINES 为空或不含已知引擎" +
          `（可选 ${Object.keys(ENGINES).join(", ")}）。本次检索没有成功，请不要声称已经查过。`,
      },
      engines: [],
      results: [],
      skipped: [],
      latency_ms: 0,
    };
  }

  const deadline = started + TOTAL_BUDGET_MS;
  const controllers = names.map(() => new AbortController());
  const jobs = names.map((name, index) => runEngine(name, query, candidates, deadline, controllers[index]));
  const outcomes = await watchEngines(jobs, GRACE_MS);

  const priorityOf = (name) => names.indexOf(name);
  const skipped = [];
  const fulfilled = [];
  const attempts = [];
  outcomes.forEach((outcome, index) => {
    const name = names[index];
    if (outcome === null) {
      // 还在跑：宽限期用完了，主动收口，并如实记一条。
      try {
        controllers[index].abort();
      } catch {
        /* abort 失败不影响判定 */
      }
      skipped.push({
        engine: name,
        code: CODES.TIMEOUT,
        reason: `${ENGINES[name].label} 超过 ${GRACE_MS}ms 仍未返回，已放弃等待（其余引擎已给出结果）`,
      });
      attempts.push({ engine: name, code: CODES.TIMEOUT });
      return;
    }
    if (outcome.ok) {
      fulfilled.push(outcome.value);
      return;
    }
    const code = outcome.error?.code || CODES.HTTP;
    skipped.push({
      engine: name,
      code,
      reason: String(outcome.error?.message ?? outcome.error ?? "未知错误"),
    });
    attempts.push({ engine: name, code });
  });

  fulfilled.sort((a, b) => priorityOf(a.engine) - priorityOf(b.engine));
  const merged = capPerDomain(mergeAcrossEngines(fulfilled, priorityOf), limit);
  const results = merged.map(publicResult);
  const latency = Date.now() - started;

  if (!results.length) {
    // 全部引擎失败（或全都没有结果）才是 ok:false：任何一个引擎成功过，这条路就还是通的。
    const first = attempts[0] || { engine: names[0], code: CODES.NO_RESULTS };
    const detail = attempts.map((item) => `${item.engine}=${item.code}`).join("，") || "无";
    return {
      ok: false,
      query,
      error: {
        code: first.code,
        message:
          `所有检索引擎都没有成功（${detail}）。本次检索没有成功，请不要声称已经查过，` +
          "也不要用记忆冒充检索结果。",
      },
      engines: [],
      attempts,
      results: [],
      skipped,
      latency_ms: latency,
    };
  }

  return {
    ok: true,
    query,
    engines: fulfilled.map((item) => item.engine),
    count: results.length,
    results,
    skipped,
    attempts,
    latency_ms: latency,
  };
}

const PLUGINS = { system_info: systemInfo, search };

async function handle(raw) {
  let id = null;
  try {
    const request = typeof raw === "string" ? JSON.parse(raw) : raw;
    if (!request || typeof request !== "object") throw new Error("请求必须是 JSON 对象");
    id = request.id ?? null;
    const tool = typeof request.tool === "string" ? request.tool.trim() : "";
    const args = request.arguments && typeof request.arguments === "object" ? request.arguments : {};
    if (!PLUGIN_ALLOWLIST.has(tool)) {
      throw new Error(
        `plugin 未注册：${tool || "(空)"}（sidecar 白名单：${[...PLUGIN_ALLOWLIST].join(", ")}）`
      );
    }
    const plugin = PLUGINS[tool];
    if (typeof plugin !== "function") throw new Error(`plugin 没有实现：${tool}`);
    // 插件可以是同步的（system_info）也可以是异步的（search）：这里统一 await。
    return { id, ok: true, result: await plugin(args) };
  } catch (err) {
    return { id, ok: false, error: String(err?.message ?? err) };
  }
}

function write(reply) {
  try {
    process.stdout.write(JSON.stringify(reply) + "\n");
  } catch {
    process.exit(0); // stdout 断了：父进程没了，安静退出
  }
}

// 一次只处理一条：插件可能 await，串成一条链才能保证响应顺序与请求顺序一致。
let chain = Promise.resolve();

let shuttingDown = false;
function shutdown(code = 0) {
  if (shuttingDown) return;
  shuttingDown = true;
  try {
    process.exit(code);
  } catch {
    /* 已经在退出 */
  }
}

/** stdin 关掉时先让手上这一条跑完（search 可能正在 await 网络请求），再退出。 */
function shutdownWhenIdle(code = 0) {
  chain.then(
    () => shutdown(code),
    () => shutdown(code)
  );
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on("line", (line) => {
  const text = line.trim();
  if (!text) return;
  chain = chain.then(async () => write(await handle(text)));
});

// 父进程消失的第二道保险：stdin 关了就没有理由继续活着。
rl.on("close", () => shutdownWhenIdle(0));
process.stdin.on("end", () => shutdownWhenIdle(0));
process.stdin.on("close", () => shutdownWhenIdle(0));
process.stdin.on("error", () => shutdown(0));
process.on("SIGHUP", () => shutdown(0));
process.on("disconnect", () => shutdown(0));
process.stdout.on("error", () => shutdown(0));
process.on("uncaughtException", (err) => {
  write({ id: null, ok: false, error: `sidecar 未捕获异常：${err?.message ?? err}` });
  shutdown(1);
});
