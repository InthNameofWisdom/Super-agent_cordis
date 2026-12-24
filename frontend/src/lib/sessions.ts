/**
 * 契约 v1.6 §3.7：多会话历史。
 * 纯解码/格式化 + 三个 fetch（列表 / 重命名 / 历史消息），全部可注入 fetch 便于单测。
 * 时间字段是 unix **秒**（与 /stats 的秒级口径一致），格式化时统一乘 1000。
 */

import { DEFAULT_AGENT_MODE, MODE_OPTIONS, isAgentMode } from "./call";
import { decodePermission, isAgentPermission } from "./permission";
import type { AgentPermission } from "./permission";
import { describeBodyFailure, readJsonBody } from "./readBody";
import type { AgentMode } from "../types";

export interface SessionEntry {
  session_id: string;
  title: string;
  /** 契约 v1.8.2：这条会话开始时的模式；旧会话缺字段一律按 work 处理。 */
  mode: AgentMode;
  /** 契约 v1.8.3：这条会话开始时的权限；旧行缺字段一律按 read 处理（绝不猜 write）。 */
  permission: AgentPermission;
  created_at: number | null;
  updated_at: number | null;
  message_count: number;
  session_file: string | null;
  /** 该会话是否仍在后端内存 registry 里；false 仍可从 session_file 恢复。 */
  active: boolean;
  /**
   * 契约 v1.8.6：这条会话的工作目录（绝对路径，会话内固定）。
   * 旧行没有该字段 —— 后端按仓库根处理，这里解码成 null，由 workspaceName 给默认文案。
   */
  workspace: string | null;
}

export interface SessionsSnapshot {
  sessions: SessionEntry[];
  session_dir: string | null;
  dir_exists: boolean;
  /** 契约 v1.7 §3.8：0 = 关闭自动清理；null = 后端没给（老后端），不要当成 0。 */
  retention_days: number | null;
  /** 契约 v1.7 §3.8：会话目录总占用字节；null = 后端没给。 */
  total_bytes: number | null;
}

export interface HistoryTool {
  name: string;
  args: Record<string, unknown>;
  is_error: boolean;
  preview: string;
}

/** 契约 v1.6.1 §3.7：role 白名单扩到含 toolResult（只读回放，不参与当前回合状态机）。 */
export type HistoryRole = "user" | "assistant" | "toolResult";

/** toolResult 携带的工具元信息：两个字段都可能缺省。 */
export interface HistoryToolMeta {
  name: string;
  is_error: boolean;
}

export interface HistoryMessage {
  role: HistoryRole;
  text: string;
  tools: HistoryTool[];
  /** 仅 toolResult 有；后端未给就是 null（标题回落成「工具结果」）。 */
  tool: HistoryToolMeta | null;
}

export interface MessagesSnapshot {
  session_id: string;
  messages: HistoryMessage[];
}

export interface SessionFailure {
  status: number | null;
  message: string;
  /** 后端 detail 原文（已可读化的 message 之外再留一份，供调用方判 404 的具体原因）。 */
  detail?: string;
}

/** GET /agent/{sid}/state 的响应：模式/权限的**权威**来源（registry 内的会话才有）。 */
export interface SessionStateSnapshot {
  session_id: string;
  /** 后端没给 / 给了坏值时为 null（调用方回落到 /sessions 那一行，不猜 work）。 */
  mode: AgentMode | null;
  permission: AgentPermission | null;
  mcp_servers: string[];
  busy: boolean;
  resumed_from_file: boolean;
  /** 契约 v1.8.6：该会话的工作目录；后端没给（老后端）时 null，调用方回落 /sessions 行。 */
  workspace: string | null;
}

export type SessionsResult<T> = { ok: true; data: T } | { ok: false; error: SessionFailure };

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isFiniteNumber = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);

const numberOrNull = (value: unknown): number | null => (isFiniteNumber(value) ? value : null);
const countOf = (value: unknown): number => (isFiniteNumber(value) && value > 0 ? Math.round(value) : 0);

/** 缺字段 / 坏值一律回落到后端默认模式 work（契约 v1.8.2：旧会话没有 mode 字段）。 */
export function decodeMode(value: unknown): AgentMode {
  return isAgentMode(value) ? value : DEFAULT_AGENT_MODE;
}

/** 模式徽标文案：复用 call.ts 的 MODE_OPTIONS（顶栏同一份三态），不另立第二份映射。 */
export const MODE_LABELS = Object.fromEntries(
  MODE_OPTIONS.map((option) => [option.value, option.label]),
) as Record<AgentMode, string>;

/** 工作目录缺字段（旧行 / 新会话还没选）时落在后端默认的仓库根，界面用这句而不是空白。 */
export const DEFAULT_WORKSPACE_LABEL = "仓库根";
/** 侧栏「项目」组内默认折叠到 5 条，多出来的点「展开显示」。 */
export const GROUP_PREVIEW_LIMIT = 5;

/** 目录名 = 路径尾段（`C:\a\b` 与 `/a/b` 都取 `b`）；null → 默认文案，不编路径。 */
export function workspaceName(path: string | null): string {
  if (path === null) return DEFAULT_WORKSPACE_LABEL;
  const trimmed = path.replace(/[\\/]+$/, "");
  if (trimmed.length === 0) return path;
  const parts = trimmed.split(/[\\/]/);
  const last = parts[parts.length - 1] ?? "";
  return last.length > 0 ? last : path;
}

/** hover title：有路径给完整路径，没有就给一句说明（不编路径）。 */
export function workspaceTitle(path: string | null): string {
  return path === null ? "默认工作目录（后端仓库根）" : path;
}

/** 一个「项目」= 一个工作目录；组内按 updated_at 倒序，组间按各自最新一条倒序。 */
export interface WorkspaceGroup {
  /** 目录绝对路径；null = 没有 workspace 字段的旧行（后端按仓库根处理）。 */
  path: string | null;
  name: string;
  title: string;
  sessions: SessionEntry[];
}

const newestFirst = (a: SessionEntry, b: SessionEntry): number => (b.updated_at ?? 0) - (a.updated_at ?? 0);

export function groupSessionsByWorkspace(sessions: SessionEntry[]): WorkspaceGroup[] {
  const buckets = new Map<string, WorkspaceGroup>();
  for (const entry of sessions) {
    const path = entry.workspace;
    const key = path ?? "";
    const bucket = buckets.get(key);
    if (bucket) {
      bucket.sessions.push(entry);
      continue;
    }
    buckets.set(key, { path, name: workspaceName(path), title: workspaceTitle(path), sessions: [entry] });
  }
  const groups = [...buckets.values()];
  for (const group of groups) group.sessions.sort(newestFirst);
  groups.sort((a, b) => (b.sessions[0]?.updated_at ?? 0) - (a.sessions[0]?.updated_at ?? 0));
  return groups;
}

/**
 * M5：会话历史的搜索 / 时间分组 / 分页全是**纯本地**的事（/sessions 已经带齐字段，不新增请求）。
 * 时间戳和上面一样是 unix 秒；分组按**本地时间**算，跨时区/夏令时都走 Date 的本地日历。
 */
export const HISTORY_PAGE_SIZE = 50;
export const SEARCH_DEBOUNCE_MS = 250;

export type TimeBucket = "today" | "yesterday" | "week" | "earlier";

export const TIME_BUCKET_LABELS: Record<TimeBucket, string> = {
  today: "今天",
  yesterday: "昨天",
  week: "本周",
  earlier: "更早",
};

/** 桶的渲染顺序：新 → 旧。 */
const TIME_BUCKET_ORDER: TimeBucket[] = ["today", "yesterday", "week", "earlier"];

function startOfLocalDay(ms: number): number {
  const day = new Date(ms);
  day.setHours(0, 0, 0, 0);
  return day.getTime();
}

/**
 * 「本周」的起点 = 6 天前的本地 00:00，也就是「最近 7 天（今天/昨天之外的 2–7 天前）」。
 * 不按自然周切：那样周一、周二这两天的「本周」永远是空的（今天/昨天已经把本周吃完了）。
 */
function startOfRecentWeek(ms: number): number {
  const day = new Date(startOfLocalDay(ms));
  day.setDate(day.getDate() - 6);
  return day.getTime();
}

/** updated_at（秒）落在哪个时间桶；没有时间戳的旧行只能算「更早」，不编时间。 */
export function timeBucketOf(updatedAt: number | null, nowMs: number = Date.now()): TimeBucket {
  if (updatedAt === null || !Number.isFinite(updatedAt)) return "earlier";
  const ms = updatedAt * 1000;
  const todayStart = startOfLocalDay(nowMs);
  const yesterday = new Date(todayStart);
  yesterday.setDate(yesterday.getDate() - 1);
  if (ms >= todayStart) return "today";
  if (ms >= yesterday.getTime()) return "yesterday";
  if (ms >= startOfRecentWeek(nowMs)) return "week";
  return "earlier";
}

/** 搜索口径：title 与 workspace 的子串匹配，大小写不敏感；空关键词 = 不过滤。 */
export function matchesSessionQuery(entry: SessionEntry, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (needle.length === 0) return true;
  if (entry.title.toLowerCase().includes(needle)) return true;
  return (entry.workspace ?? "").toLowerCase().includes(needle);
}

/** 搜索无结果时的空态文案（把关键词原样回显，别让人怀疑是自己打错了）。 */
export function searchEmptyText(query: string): string {
  return `没有匹配「${query.trim()}」的会话`;
}

export interface TimeGroup {
  bucket: TimeBucket;
  label: string;
  sessions: SessionEntry[];
}

/** 按时间分桶，桶内保持传入顺序（调用方给的是 updated_at 倒序），空桶不出现。 */
export function groupSessionsByTime(sessions: SessionEntry[], nowMs: number = Date.now()): TimeGroup[] {
  const buckets = new Map<TimeBucket, SessionEntry[]>();
  for (const entry of sessions) {
    const bucket = timeBucketOf(entry.updated_at, nowMs);
    const rows = buckets.get(bucket);
    if (rows) rows.push(entry);
    else buckets.set(bucket, [entry]);
  }
  const groups: TimeGroup[] = [];
  for (const bucket of TIME_BUCKET_ORDER) {
    const rows = buckets.get(bucket);
    if (rows && rows.length > 0) groups.push({ bucket, label: TIME_BUCKET_LABELS[bucket], sessions: rows });
  }
  return groups;
}

/** 底部「加载更多」的文案：还剩多少条没渲染。 */
export function loadMoreText(remaining: number): string {
  return `加载更多（还有 ${Math.max(0, Math.round(remaining))} 条）`;
}

function decodeSessionEntry(raw: unknown): SessionEntry | null {
  if (!isRecord(raw)) return null;
  const id = raw.session_id;
  if (!isString(id) || id.trim().length === 0) return null;
  return {
    session_id: id,
    title: isString(raw.title) ? raw.title.trim() : "",
    mode: decodeMode(raw.mode),
    permission: decodePermission(raw.permission),
    created_at: numberOrNull(raw.created_at),
    updated_at: numberOrNull(raw.updated_at),
    message_count: countOf(raw.message_count),
    session_file: isString(raw.session_file) && raw.session_file.length > 0 ? raw.session_file : null,
    active: raw.active === true,
    workspace: isString(raw.workspace) && raw.workspace.trim().length > 0 ? raw.workspace : null,
  };
}

/** 容错：坏条目丢弃，缺字段回落；顺序按 updated_at 倒序（后端也排，这里再兜一次）。 */
export function decodeSessions(payload: unknown): SessionsSnapshot | null {
  if (!isRecord(payload)) return null;
  const list = payload.sessions;
  if (!Array.isArray(list)) return null;
  const sessions: SessionEntry[] = [];
  for (const raw of list) {
    const entry = decodeSessionEntry(raw);
    if (entry) sessions.push(entry);
  }
  sessions.sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
  return {
    sessions,
    session_dir: isString(payload.session_dir) ? payload.session_dir : null,
    dir_exists: payload.dir_exists === true,
    retention_days: numberOrNull(payload.retention_days),
    total_bytes: numberOrNull(payload.total_bytes),
  };
}

function decodeToolMeta(raw: unknown): HistoryToolMeta | null {
  if (!isRecord(raw)) return null;
  return { name: isString(raw.name) ? raw.name.trim() : "", is_error: raw.is_error === true };
}

function decodeMessage(raw: unknown): HistoryMessage | null {
  if (!isRecord(raw)) return null;
  const role: HistoryRole | null =
    raw.role === "user"
      ? "user"
      : raw.role === "assistant"
        ? "assistant"
        : raw.role === "toolResult"
          ? "toolResult"
          : null;
  if (role === null) return null;
  const text = isString(raw.text) ? raw.text : "";
  const tools: HistoryTool[] = [];
  if (Array.isArray(raw.tools)) {
    for (const item of raw.tools) {
      if (!isRecord(item)) continue;
      const name = isString(item.name) ? item.name : "";
      if (!name) continue;
      tools.push({
        name,
        args: isRecord(item.args) ? item.args : {},
        is_error: item.is_error === true,
        preview: isString(item.preview) ? item.preview : "",
      });
    }
  }
  if (text.length === 0 && tools.length === 0) return null;
  return { role, text, tools, tool: role === "toolResult" ? decodeToolMeta(raw.tool) : null };
}

/** 容错：未知角色与空消息丢弃，tools 坏条目丢弃。 */
export function decodeMessages(payload: unknown): MessagesSnapshot | null {
  if (!isRecord(payload)) return null;
  const sessionId = payload.session_id;
  if (!isString(sessionId)) return null;
  const list = payload.messages;
  if (!Array.isArray(list)) return null;
  const messages: HistoryMessage[] = [];
  for (const raw of list) {
    const message = decodeMessage(raw);
    if (message) messages.push(message);
  }
  return { session_id: sessionId, messages };
}

/**
 * GET /agent/{sid}/state 的容错解码。与会话列表不同：mode/permission 缺失是 **null**
 * 而不是回落到 work/read —— 这个响应用来接电话的是"权威覆盖"，没给就说明这条会话没这信息，
 * 调用方该保留 /sessions 那一行的值，而不是被一个假默认值盖掉。
 */
export function decodeSessionState(payload: unknown): SessionStateSnapshot | null {
  if (!isRecord(payload)) return null;
  const sessionId = payload.session_id;
  if (!isString(sessionId) || sessionId.length === 0) return null;
  return {
    session_id: sessionId,
    mode: isAgentMode(payload.mode) ? payload.mode : null,
    permission: isAgentPermission(payload.permission) ? payload.permission : null,
    mcp_servers: Array.isArray(payload.mcp_servers)
      ? payload.mcp_servers.filter((item): item is string => isString(item))
      : [],
    busy: payload.busy === true,
    resumed_from_file: payload.resumed_from_file === true,
    workspace: isString(payload.workspace) && payload.workspace.trim().length > 0 ? payload.workspace : null,
  };
}

const DASH = "—";
const pad2 = (value: number): string => String(value).padStart(2, "0");

function formatDate(ms: number): string {
  const date = new Date(ms);
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

/** 刚刚 / x 分钟前 / x 小时前 / x 天前 / YYYY-MM-DD（超过 30 天落日期）。 */
export function relativeTime(timestamp: number | null, now: number = Date.now()): string {
  if (timestamp === null || !Number.isFinite(timestamp)) return DASH;
  const ms = timestamp * 1000;
  const diff = now - ms;
  if (diff < 60_000) return "刚刚";
  const minutes = Math.floor(diff / 60_000);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days} 天前`;
  return formatDate(ms);
}

export function formatMessageCount(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return DASH;
  return `${Math.max(0, Math.round(value))} 条消息`;
}

/** 标题为空时列表里显示这个，不编造内容。 */
export function displayTitle(entry: SessionEntry): string {
  return entry.title.length > 0 ? entry.title : "未命名会话";
}

export type SessionsAction = "list" | "rename" | "messages" | "state" | "delete" | "prune";

/** 记录已不在磁盘上（可能被清理）：历史区显示这句，绝不回落成「新会话首屏」。 */
export const HISTORY_GONE_COPY = "这条会话的记录已不在磁盘上（可能被清理）";

/**
 * 404 是「这条会话的记录没了」（后端 detail: session not found / transcript missing），
 * 语义上和网络故障/409 不同：前者要显示空态，后者只报错、不动状态。
 */
export function isHistoryGone(error: SessionFailure): boolean {
  return error.status === 404;
}

/** 契约 v1.7 §3.8 的两条固定话术：409 是暂时性冲突（别动任何状态），404 是行已经没了（该刷新列表）。 */
export const DELETE_BUSY = "该会话正在流式输出，等这一轮结束再删";
export const DELETE_GONE = "该会话已被删除";

export function describeSessionsHttpFailure(action: SessionsAction, status: number, detail = ""): string {
  const suffix = detail.trim().length > 0 ? `：${detail.trim().slice(0, 160)}` : "";
  if (action === "list") return `会话列表读取失败（HTTP ${status}）${suffix}`;
  if (action === "rename") {
    if (status === 404) return "改名失败：会话不存在（HTTP 404）";
    if (status === 422) return "改名失败：标题不能为空（HTTP 422）";
    return `改名失败（HTTP ${status}）${suffix}`;
  }
  if (action === "delete") {
    if (status === 409) return DELETE_BUSY;
    if (status === 404) return DELETE_GONE;
    return `删除会话失败（HTTP ${status}）${suffix}`;
  }
  if (action === "prune") {
    if (status === 422) return "清理失败：天数必须是正整数（HTTP 422）";
    return `清理过期会话失败（HTTP ${status}）${suffix}`;
  }
  if (action === "state") {
    if (status === 404) return "会话状态不可用：它已不在后端内存里（HTTP 404）";
    return `读取会话状态失败（HTTP ${status}）${suffix}`;
  }
  if (status === 404) return "无法切换：会话不存在（HTTP 404）";
  if (status === 409) return "无法切换：会话文件已丢失，后端无法恢复它的历史（HTTP 409）";
  return `读取历史消息失败（HTTP ${status}）${suffix}`;
}

const ACTION_LABELS: Record<SessionsAction, string> = {
  list: "读取会话列表",
  rename: "改名",
  messages: "读取历史消息",
  state: "读取会话状态",
  delete: "删除会话",
  prune: "清理过期会话",
};

export function describeSessionsNetworkFailure(action: SessionsAction, cause: unknown): string {
  const reason = cause instanceof Error ? cause.message || cause.name : String(cause);
  return ACTION_LABELS[action] + "失败：无法连接后端（" + reason + "）";
}

export function describeSessionsDecodeFailure(action: SessionsAction): string {
  const section = action === "delete" || action === "prune" ? "§3.8" : "§3.7";
  return ACTION_LABELS[action] + `失败：响应形状不符合契约 ${section}`;
}

/**
 * 「还没走到形状校验」的两种失败：读 body 时抛了 / 读到了但不是 JSON。
 * 必须与 describeSessionsDecodeFailure 分开——把读 body 失败说成"形状不符合契约"就是误导。
 */
export function describeSessionsReadFailure(action: SessionsAction, kind: "read" | "json", reason: string): string {
  return describeBodyFailure(`${ACTION_LABELS[action]}失败：`, kind, reason);
}

function baseOf(apiBase: string): string {
  let out = apiBase;
  while (out.endsWith("/")) out = out.slice(0, -1);
  return out;
}

async function readDetail(response: Response): Promise<string> {
  try {
    const payload: unknown = await response.json();
    if (isRecord(payload) && isString(payload.detail)) return payload.detail;
  } catch {
    return "";
  }
  return "";
}

async function request<T>(
  url: string,
  init: RequestInit,
  action: SessionsAction,
  decode: (payload: unknown) => T | null,
  fetchImpl: typeof fetch,
): Promise<SessionsResult<T>> {
  let response: Response;
  try {
    response = await fetchImpl(url, init);
  } catch (cause) {
    return { ok: false, error: { status: null, message: describeSessionsNetworkFailure(action, cause) } };
  }
  if (!response.ok) {
    const detail = await readDetail(response);
    return { ok: false, error: { status: response.status, message: describeSessionsHttpFailure(action, response.status, detail), detail } };
  }
  const body = await readJsonBody(response);
  if (!body.ok) {
    return {
      ok: false,
      error: { status: response.status, message: describeSessionsReadFailure(action, body.kind, body.reason) },
    };
  }
  const data = decode(body.payload);
  if (data === null) {
    return { ok: false, error: { status: response.status, message: describeSessionsDecodeFailure(action) } };
  }
  return { ok: true, data };
}

/** GET /sessions */
export function fetchSessions(apiBase: string, fetchImpl: typeof fetch = fetch): Promise<SessionsResult<SessionsSnapshot>> {
  return request(
    `${baseOf(apiBase)}/sessions`,
    { method: "GET", headers: { Accept: "application/json" } },
    "list",
    decodeSessions,
    fetchImpl,
  );
}

/** PATCH /sessions/{id}；空标题按后端口径（422）在本地直接拒绝，不发请求。 */
export function renameSession(
  apiBase: string,
  sessionId: string,
  title: string,
  fetchImpl: typeof fetch = fetch,
): Promise<SessionsResult<{ session_id: string; title: string }>> {
  const trimmed = title.trim();
  if (trimmed.length === 0) {
    return Promise.resolve({ ok: false, error: { status: 422, message: describeSessionsHttpFailure("rename", 422) } });
  }
  return request(
    `${baseOf(apiBase)}/sessions/${encodeURIComponent(sessionId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ title: trimmed }),
    },
    "rename",
    (payload) => {
      if (!isRecord(payload) || !isString(payload.session_id) || !isString(payload.title)) return null;
      return { session_id: payload.session_id, title: payload.title };
    },
    fetchImpl,
  );
}

/** GET /agent/{sid}/messages：切换到旧会话时重建只读回合。 */
export function fetchMessages(
  apiBase: string,
  sessionId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<SessionsResult<MessagesSnapshot>> {
  return request(
    `${baseOf(apiBase)}/agent/${encodeURIComponent(sessionId)}/messages`,
    { method: "GET", headers: { Accept: "application/json" } },
    "messages",
    decodeMessages,
    fetchImpl,
  );
}

/**
 * GET /agent/{sid}/state：模式/权限/挂载的 MCP 服务器的**权威**快照。
 * 只对 registry 里还活着的会话有效（否则 404），所以失败不是错误路径，而是"回落到列表行"。
 */
export function fetchSessionState(
  apiBase: string,
  sessionId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<SessionsResult<SessionStateSnapshot>> {
  return request(
    `${baseOf(apiBase)}/agent/${encodeURIComponent(sessionId)}/state`,
    { method: "GET", headers: { Accept: "application/json" } },
    "state",
    decodeSessionState,
    fetchImpl,
  );
}

/** 字节自适应：B / KB / MB / GB，保留一位小数且去掉无意义的 .0；null 一律破折号（不编数字）。 */
export function formatBytes(bytes: number | null): string {
  if (bytes === null || !Number.isFinite(bytes) || bytes < 0) return DASH;
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const [value, unit] =
    bytes < 1024 * 1024
      ? [bytes / 1024, "KB"]
      : bytes < 1024 * 1024 * 1024
        ? [bytes / (1024 * 1024), "MB"]
        : [bytes / (1024 * 1024 * 1024), "GB"];
  return `${value.toFixed(1).replace(/\.0$/, "")} ${unit}`;
}

/** 标题栏右侧：「共 N 条 · x MB」；total_bytes 缺失时只报条数。 */
export function sessionsCapacityLine(count: number, totalBytes: number | null): string {
  const safe = Number.isFinite(count) ? Math.max(0, Math.round(count)) : 0;
  return totalBytes === null ? `共 ${safe} 条` : `共 ${safe} 条 · ${formatBytes(totalBytes)}`;
}

/** 标题栏下方小字：0 = 自动清理已关闭；null = 后端没给这个字段。 */
export function retentionLine(retentionDays: number | null): string {
  if (retentionDays === null || !Number.isFinite(retentionDays)) return "保留策略未知（后端未提供）";
  if (retentionDays <= 0) return "未开启自动清理";
  return `保留 ${Math.round(retentionDays)} 天，超期自动清理`;
}

/** 删除确认的正文：带标题片段 + 不可恢复，超长截断避免撑爆弹窗。 */
export function deleteConfirmText(entry: SessionEntry, limit = 24): string {
  const title = displayTitle(entry);
  const snippet = title.length > limit ? `${title.slice(0, limit)}…` : title;
  return `「${snippet}」及其历史消息将被删除，不可恢复。`;
}

export interface DeleteOutcome {
  session_id: string;
  deleted_files: string[];
  active_closed: boolean;
}

export interface PruneOutcome {
  /** 被删掉的会话 id（父组件用它判断当前会话是否已被清掉）。 */
  removed_ids: string[];
  removed_count: number;
  removed_files: number;
  /** 正在流式、被跳过的会话 id（后端不静默跳过）。 */
  skipped_active: string[];
  retention_days: number | null;
  cutoff: number | null;
}

/** POST /sessions/prune 的成功话术。 */
export function pruneSuccessText(outcome: PruneOutcome): string {
  return `已清理 ${outcome.removed_count} 条（跳过 ${outcome.skipped_active.length} 条进行中的会话）`;
}

/** DELETE /sessions/{id}：409 = 正在流式，404 = 已经不在了，两者都由调用方决定是否刷新列表。 */
export async function deleteSession(
  apiBase: string,
  sessionId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<SessionsResult<DeleteOutcome>> {
  return request(
    `${baseOf(apiBase)}/sessions/${encodeURIComponent(sessionId)}`,
    { method: "DELETE", headers: { Accept: "application/json" } },
    "delete",
    (payload) => {
      if (!isRecord(payload)) return null;
      const files = Array.isArray(payload.deleted_files)
        ? payload.deleted_files.filter((item): item is string => isString(item))
        : [];
      return {
        session_id: isString(payload.session_id) ? payload.session_id : sessionId,
        deleted_files: files,
        active_closed: payload.active_closed === true,
      };
    },
    fetchImpl,
  );
}

/** POST /sessions/prune：older_than_days 省略 = 用后端默认（SESSION_RETENTION_DAYS）。 */
export function pruneSessions(
  apiBase: string,
  olderThanDays: number | null = null,
  fetchImpl: typeof fetch = fetch,
): Promise<SessionsResult<PruneOutcome>> {
  const body = olderThanDays === null ? {} : { older_than_days: olderThanDays };
  return request(
    `${baseOf(apiBase)}/sessions/prune`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(body),
    },
    "prune",
    (payload) => {
      if (!isRecord(payload)) return null;
      const removedIds: string[] = [];
      if (Array.isArray(payload.removed)) {
        for (const item of payload.removed) {
          if (isRecord(item) && isString(item.session_id)) removedIds.push(item.session_id);
        }
      }
      return {
        removed_ids: removedIds,
        removed_count: removedIds.length,
        removed_files: countOf(payload.removed_files),
        skipped_active: Array.isArray(payload.skipped_active)
          ? payload.skipped_active.filter((item): item is string => isString(item))
          : [],
        retention_days: numberOrNull(payload.retention_days),
        cutoff: numberOrNull(payload.cutoff),
      };
    },
    fetchImpl,
  );
}
