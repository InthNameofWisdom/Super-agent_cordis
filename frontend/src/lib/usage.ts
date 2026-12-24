import type {
  AgentEvent,
  AutoCompactionResult,
  CompactResult,
  CompactionData,
  SessionStats,
  StatsContext,
} from "../types";
import { describeBodyFailure } from "./readBody";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

const countOf = (value: unknown): number => (isFiniteNumber(value) ? value : 0);
const numberOrNull = (value: unknown): number | null => (isFiniteNumber(value) ? value : null);
/** 原因原样保留，只有缺失/空白才当作"没有原因"。 */
const reasonOf = (value: unknown): string | null =>
  isString(value) && value.trim().length > 0 ? value : null;

/** 契约 §3.2 的 context 子对象：缺字段一律回落 null，不抛错。 */
export function decodeStatsContext(payload: unknown): StatsContext {
  const source: Record<string, unknown> = isRecord(payload) ? payload : {};
  return {
    used: numberOrNull(source.used),
    window: numberOrNull(source.window),
    percent: numberOrNull(source.percent),
  };
}

export function decodeStats(payload: unknown): SessionStats | null {
  if (!isRecord(payload)) return null;
  const sessionId = payload.session_id;
  if (!isString(sessionId)) return null;

  const tokens: Record<string, unknown> = isRecord(payload.tokens) ? payload.tokens : {};
  const messages: Record<string, unknown> = isRecord(payload.messages) ? payload.messages : {};
  const tools: Record<string, unknown> = isRecord(payload.tools) ? payload.tools : {};

  return {
    session_id: sessionId,
    tokens: {
      input: countOf(tokens.input),
      output: countOf(tokens.output),
      cache_read: countOf(tokens.cache_read),
      cache_write: countOf(tokens.cache_write),
      total: countOf(tokens.total),
    },
    context: decodeStatsContext(payload.context),
    messages: {
      user: countOf(messages.user),
      assistant: countOf(messages.assistant),
      total: countOf(messages.total),
    },
    tools: { calls: countOf(tools.calls), results: countOf(tools.results) },
    cost: numberOrNull(payload.cost),
    auto_compaction: payload.auto_compaction === true,
  };
}

export function decodeCompactResult(payload: unknown): CompactResult | null {
  if (!isRecord(payload)) return null;
  const sessionId = payload.session_id;
  // compacted 必须显式为布尔：缺了就无法判断"真压缩"还是"SDK 跳过"，宁可当作坏帧。
  if (!isString(sessionId) || typeof payload.compacted !== "boolean") return null;
  return {
    session_id: sessionId,
    before: decodeStatsContext(payload.before),
    after: decodeStatsContext(payload.after),
    compacted: payload.compacted,
    reason: reasonOf(payload.reason),
  };
}

export function decodeAutoCompaction(payload: unknown): AutoCompactionResult | null {
  if (!isRecord(payload)) return null;
  const sessionId = payload.session_id;
  if (!isString(sessionId) || typeof payload.auto_compaction !== "boolean") return null;
  return { session_id: sessionId, auto_compaction: payload.auto_compaction };
}

const DASH = "—";

export function formatCount(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return DASH;
  return Math.round(value).toLocaleString("en-US");
}

export function formatPercent(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return DASH;
  return `${Math.max(0, value).toFixed(1)}%`;
}

export function formatCost(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return DASH;
  return Math.max(0, value).toFixed(4);
}

export function formatContext(context: StatsContext): string {
  if (context.used === null && context.window === null && context.percent === null) return DASH;
  return `${formatCount(context.used)} / ${formatCount(context.window)} tokens · ${formatPercent(context.percent)}`;
}

/** 进度条宽度：优先用 used/window（更精确），退回 percent，夹在 0–100。 */
export function contextBarPercent(context: StatsContext): number {
  let raw = 0;
  if (context.used !== null && context.window !== null && context.window > 0) {
    raw = (context.used / context.window) * 100;
  } else if (context.percent !== null) {
    raw = context.percent;
  }
  if (!Number.isFinite(raw) || raw <= 0) return 0;
  return Math.min(100, Math.round(raw * 10) / 10);
}

export type FeedbackTone = "ok" | "warn" | "err";

export interface PanelFeedback {
  tone: FeedbackTone;
  title: string;
  detail: string;
}

export function describeContextDelta(before: StatsContext, after: StatsContext): string {
  return `${formatCount(before.used)} → ${formatCount(after.used)} tokens（${formatPercent(before.percent)} → ${formatPercent(
    after.percent,
  )}）`;
}

export function describeCompactResult(result: CompactResult): PanelFeedback {
  const detail = describeContextDelta(result.before, result.after);
  if (result.compacted) {
    const saved =
      result.before.used !== null && result.after.used !== null ? result.before.used - result.after.used : null;
    return {
      tone: "ok",
      title: saved !== null && saved > 0 ? `压缩完成 · 省下 ${formatCount(saved)} tokens` : "压缩完成",
      detail,
    };
  }
  const skipped = `${detail} · compacted=false 不是错误`;
  if (result.reason !== null) {
    return { tone: "warn", title: `未压缩：SDK 拒绝（${result.reason}）`, detail: skipped };
  }
  return { tone: "warn", title: "未压缩：当前上下文不满足 SDK 压缩条件", detail: skipped };
}

/**
 * compaction 事件在本会话内的累计尝试（纯 reducer）。
 * auto 只在 start 帧里携带，因此用最近的 start 帧判定这次尝试属于自动还是手动。
 */
export interface CompactionTally {
  autoAttempts: number;
  manualAttempts: number;
  lastReason: string | null;
  pendingAuto: boolean | null;
}

export const EMPTY_COMPACTION_TALLY: CompactionTally = {
  autoAttempts: 0,
  manualAttempts: 0,
  lastReason: null,
  pendingAuto: null,
};

export function tallyCompaction(tally: CompactionTally, data: CompactionData): CompactionTally {
  if (data.phase === "start") return { ...tally, pendingAuto: data.auto };
  const isAuto = tally.pendingAuto !== false;
  return {
    autoAttempts: tally.autoAttempts + (isAuto ? 1 : 0),
    manualAttempts: tally.manualAttempts + (isAuto ? 0 : 1),
    lastReason: reasonOf(data.error),
    pendingAuto: null,
  };
}

export function describeCompactionTally(tally: CompactionTally): string {
  const total = tally.autoAttempts + tally.manualAttempts;
  if (total === 0) return "";
  const head = tally.autoAttempts > 0 ? `自动压缩尝试 ${tally.autoAttempts} 次` : `压缩尝试 ${total} 次`;
  const extra = tally.autoAttempts > 0 && tally.manualAttempts > 0 ? `（含手动 ${tally.manualAttempts} 次）` : "";
  const tail = tally.lastReason !== null ? ` · 最近：${tally.lastReason}` : "";
  return `${head}${extra}${tail}`;
}

export type UsageAction = "stats" | "compact" | "auto-compaction";

const ACTION_LABELS: Record<UsageAction, string> = {
  stats: "读取用量",
  compact: "压缩上下文",
  "auto-compaction": "切换自动压缩",
};

export function describeUsageHttpFailure(action: UsageAction, status: number): string {
  if (status === 404) return "会话不存在（HTTP 404）";
  if (status === 409) {
    if (action === "compact") return "回合进行中，无法压缩（HTTP 409）";
    if (action === "auto-compaction") return "回合进行中，无法切换自动压缩（HTTP 409）";
    return "回合进行中（HTTP 409）";
  }
  return `${ACTION_LABELS[action]}失败（HTTP ${status}）`;
}

export function describeUsageNetworkFailure(action: UsageAction, cause: unknown): string {
  const message = cause instanceof Error ? cause.message || cause.name : String(cause);
  return `${ACTION_LABELS[action]}失败：无法连接后端（${message}）`;
}

export function describeUsageDecodeFailure(action: UsageAction): string {
  return `${ACTION_LABELS[action]}失败：响应形状不符合契约 §3.2`;
}

/** 读 body 失败 / 非 JSON：还没到形状校验，说成"形状不符合契约"会掩盖真实原因。 */
export function describeUsageReadFailure(action: UsageAction, kind: "read" | "json", reason: string): string {
  return describeBodyFailure(`${ACTION_LABELS[action]}失败：`, kind, reason);
}

export type RefreshReason = "turn-end" | "compaction-end";

/** 面板刷新时机（契约"前端面板刷新约定"第 1、3 条）。 */
export function refreshReasonFor(event: AgentEvent): RefreshReason | null {
  switch (event.type) {
    case "done":
    case "error":
      return "turn-end";
    case "compaction":
      return event.data.phase === "end" ? "compaction-end" : null;
    default:
      return null;
  }
}
