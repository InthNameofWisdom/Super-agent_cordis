import type { AgentInfo, AgentsSnapshot, AgentState, SubagentsStat } from "../types";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";

/** 契约 v1.4 §3.5：state 只允许四值，其余一律视为非法帧。 */
export const AGENT_STATES: readonly AgentState[] = ["spawned", "running", "finished", "failed"];

export function isAgentState(value: unknown): value is AgentState {
  return isString(value) && (AGENT_STATES as readonly string[]).includes(value);
}

const stringOrNull = (value: unknown): string | null => (isString(value) ? value : null);
const intOrZero = (value: unknown): number =>
  typeof value === "number" && Number.isFinite(value) ? Math.trunc(value) : 0;

/**
 * 契约 v1.4 §3.5 SSE event: agent —— id + state 必填，其余容错回落 null/0。
 * 缺 id 或缺合法 state → 返回 null（调用方丢帧不断流）。
 */
export function decodeAgentData(payload: unknown): AgentInfo | null {
  if (!isRecord(payload)) return null;
  const id: unknown = payload.id;
  if (!isString(id) || id.length === 0) return null;
  if (!isAgentState(payload.state)) return null;
  return {
    id,
    name: stringOrNull(payload.name),
    state: payload.state,
    task: stringOrNull(payload.task),
    result: stringOrNull(payload.result),
    error: stringOrNull(payload.error),
    turns: intOrZero(payload.turns),
    duration_ms: intOrZero(payload.duration_ms),
    model: stringOrNull(payload.model),
    running: intOrZero(payload.running),
    limit: intOrZero(payload.limit),
    started_at: intOrZero(payload.started_at),
  };
}

/** GET /agent/{sid}/agents 的解码：session_id 缺失或 agents 非数组 → null（坏条目丢弃）。 */
export function decodeAgentsSnapshot(payload: unknown): AgentsSnapshot | null {
  if (!isRecord(payload)) return null;
  const id: unknown = payload.session_id;
  if (!isString(id) || id.length === 0) return null;
  if (!Array.isArray(payload.agents)) return null;
  const agents: AgentInfo[] = payload.agents
    .map(decodeAgentData)
    .filter((agent): agent is AgentInfo => agent !== null);
  return {
    session_id: id,
    limit: intOrZero(payload.limit),
    running: intOrZero(payload.running),
    agents,
  };
}

/**
 * 快照语义的 reducer：**按 id 覆盖**，不是追加；保持首次出现顺序。
 * 纯函数：返回新数组，绝不原地改传入的列表。
 */
export function upsertAgent(list: readonly AgentInfo[], agent: AgentInfo): AgentInfo[] {
  const index = list.findIndex((item) => item.id === agent.id);
  if (index === -1) return [...list, agent];
  const next = list.slice();
  next[index] = agent;
  return next;
}

/** 四态文案（状态徽标用）。 */
export function describeAgentState(state: AgentState): string {
  switch (state) {
    case "spawned":
      return "已派发";
    case "running":
      return "运行中";
    case "finished":
      return "已完成";
    case "failed":
      return "失败";
  }
}

/** 失败时必须带 error 原文；后端漏给 error 时给兜底，而不是假装成功。 */
export const AGENT_FAILED_NO_ERROR = "失败（后端未提供 error）";

export function describeAgentFailure(agent: AgentInfo): string | null {
  if (agent.state !== "failed") return null;
  const error = agent.error?.trim() ?? "";
  return error.length > 0 ? `失败原因：${error}` : AGENT_FAILED_NO_ERROR;
}

/** 父回合已结束但条目仍 running：本地标记，不改后端数据。 */
export const AGENT_UNKNOWN_OUTCOME_LABEL = "回合已结束，未知结果";

export function isUnknownOutcome(agent: AgentInfo, roundEnded: boolean): boolean {
  return roundEnded && agent.state === "running";
}

export type AgentTone = "spawned" | "running" | "finished" | "failed" | "unknown";

export interface AgentStatusCopy {
  tone: AgentTone;
  label: string;
}

/** 徽标文案（含"回合已结束，未知结果"这一本地态）。 */
export function describeAgentStatus(agent: AgentInfo, roundEnded: boolean): AgentStatusCopy {
  if (isUnknownOutcome(agent, roundEnded)) return { tone: "unknown", label: AGENT_UNKNOWN_OUTCOME_LABEL };
  return { tone: agent.state, label: describeAgentState(agent.state) };
}

function formatDuration(ms: number): string {
  // 整秒不挂 ".0"：120000ms → "120s"，8200ms → "8.2s"。
  if (ms >= 1000) return `${(ms / 1000).toFixed(1).replace(/\.0$/, "")}s`;
  return `${ms}ms`;
}

/** 元信息：turns / duration / model，缺失项跳过；全缺为 "—"。 */
export function formatAgentMeta(agent: AgentInfo): string {
  const parts: string[] = [];
  if (agent.turns > 0) parts.push(`${agent.turns} 轮`);
  if (agent.duration_ms > 0) parts.push(formatDuration(agent.duration_ms));
  const model = agent.model?.trim() ?? "";
  if (model.length > 0) parts.push(model);
  return parts.length > 0 ? parts.join(" · ") : "—";
}

/** "3/8 运行中"；limit 未知（0/负数）时退化为 "3 运行中"。 */
export function concurrencyLabel(running: number, limit: number): string {
  const r = Number.isFinite(running) && running > 0 ? Math.trunc(running) : 0;
  const l = Number.isFinite(limit) && limit > 0 ? Math.trunc(limit) : 0;
  return l > 0 ? `${r}/${l} 运行中` : `${r} 运行中`;
}

/** 汇总徽标用：total 含 spawned，running/finished/failed 分别计数。 */
export function summarizeAgents(list: readonly AgentInfo[]): SubagentsStat {
  const stat: SubagentsStat = { total: list.length, running: 0, finished: 0, failed: 0 };
  for (const agent of list) {
    if (agent.state === "running") stat.running += 1;
    else if (agent.state === "finished") stat.finished += 1;
    else if (agent.state === "failed") stat.failed += 1;
  }
  return stat;
}

/** 面板里 result 只展示前 max 字，超出补省略号。 */
export function truncateText(text: string | null, max = 300): string {
  const value = text ?? "";
  if (value.length <= max) return value;
  return `${value.slice(0, max)}…`;
}
