import { readErrorDetail } from "./httpErrorDetail";
import type { AnswerPayload, QuestionData, QuestionOption } from "../types";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";

/** 契约 v1.3 §3.3：单个选项，label 必填，description 缺失/非字符串 → null。 */
export function decodeQuestionOption(value: unknown): QuestionOption | null {
  if (!isRecord(value) || !isString(value.label)) return null;
  return { label: value.label, description: isString(value.description) ? value.description : null };
}

/**
 * 契约 v1.3 §3.3：question_id 与 question 必填，其余容忍。
 * options 非数组 → []，坏条目丢弃，header 缺失 → null，两个布尔缺失 → false。
 */
export function decodeQuestionData(payload: unknown): QuestionData | null {
  if (!isRecord(payload)) return null;
  const id: unknown = payload.question_id;
  const text: unknown = payload.question;
  if (!isString(id) || id.length === 0) return null;
  if (!isString(text)) return null;
  const options: QuestionOption[] = Array.isArray(payload.options)
    ? payload.options.map(decodeQuestionOption).filter((option): option is QuestionOption => option !== null)
    : [];
  return {
    question_id: id,
    header: isString(payload.header) ? payload.header : null,
    question: text,
    options,
    multi_select: payload.multi_select === true,
    allow_custom: payload.allow_custom === true,
  };
}

/** Agent 会为一对工具卡推 tool_start/tool_end（name=mcp，args.name=ask_user）：由提问卡片覆盖。 */
export const MCP_TOOL_NAME = "mcp";
export const ASK_USER_TOOL = "ask_user";

export function isAskUserToolStart(name: string, args: Record<string, unknown>): boolean {
  return name === MCP_TOOL_NAME && args.name === ASK_USER_TOOL;
}

export interface AnswerSelection {
  labels: string[];
  custom: string;
}

export const EMPTY_SELECTION: AnswerSelection = { labels: [], custom: "" };

/** 契约要求 labels 与 custom 至少给一个；两者都空时返回 null（提交按钮据此禁用）。 */
export function buildAnswerPayload(questionId: string, selection: AnswerSelection): AnswerPayload | null {
  const labels = selection.labels.map((label) => label.trim()).filter((label) => label.length > 0);
  const custom = selection.custom.trim();
  if (labels.length === 0 && custom.length === 0) return null;
  return { question_id: questionId, labels, custom: custom.length > 0 ? custom : null };
}

export function hasAnswer(selection: AnswerSelection): boolean {
  return buildAnswerPayload("_", selection) !== null;
}

export function describeAnswerSummary(payload: AnswerPayload): string {
  const labels = payload.labels.join("、");
  if (labels && payload.custom) return `已提交：${labels}（补充：${payload.custom}）`;
  if (labels) return `已提交：${labels}`;
  return `已提交：${payload.custom ?? ""}`;
}

const ANSWER_ACTION = "提交回答";

export function describeAnswerFailure(status: number, detail: string): string {
  const suffix = detail ? `：${detail}` : "";
  if (status === 404) return `回答未生效：这个问题已过期或不存在（HTTP 404）${suffix}`;
  if (status === 409) return `回答未生效：这个问题已经回答过了（HTTP 409）${suffix}`;
  return `${ANSWER_ACTION}失败（HTTP ${status}）${suffix}`;
}

export function describeAnswerNetworkFailure(cause: unknown): string {
  const message = cause instanceof Error ? cause.message || cause.name : String(cause);
  return `${ANSWER_ACTION}失败：无法连接后端（${message}）`;
}

export type AnswerFailureCode = "expired" | "answered" | "http" | "network";

export type SubmitAnswerResult =
  | { ok: true }
  | { ok: false; code: AnswerFailureCode; message: string };

export interface SubmitAnswerOptions {
  sessionId: string;
  payload: AnswerPayload;
  apiBase?: string;
  fetchImpl?: typeof fetch;
}

/** POST /agent/{sid}/answer（契约 v1.3 §3.3）。 */
export async function submitAnswer(options: SubmitAnswerOptions): Promise<SubmitAnswerResult> {
  const doFetch = options.fetchImpl ?? fetch;
  const base = (options.apiBase ?? "").replace(/\/+$/, "");
  const url = `${base}/agent/${encodeURIComponent(options.sessionId)}/answer`;
  let response: Response;
  try {
    response = await doFetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(options.payload),
    });
  } catch (cause) {
    return { ok: false, code: "network", message: describeAnswerNetworkFailure(cause) };
  }
  if (response.ok) return { ok: true };
  const detail = await readErrorDetail(response);
  const code: AnswerFailureCode = response.status === 404 ? "expired" : response.status === 409 ? "answered" : "http";
  return { ok: false, code, message: describeAnswerFailure(response.status, detail) };
}

export type QuestionOutcome = "pending" | "answered" | "failed";

export type QuestionTone = "ask" | "ok" | "warn" | "err";

export interface QuestionStatusCopy {
  tone: QuestionTone;
  label: string;
}

export const QUESTION_PENDING_LABEL = "AI 正在等你回答";
export const QUESTION_TURN_ENDED_LABEL = "本轮已结束，未回答";
export const QUESTION_FAILED_FALLBACK = "回答提交失败";
/** 提问会广播给所有 streaming 会话：答案可能已在别的标签页/HTTP 客户端给过，本端无从得知。 */
export const QUESTION_TURN_ENDED_NOTE = "本轮已结束，未回答（可能已在其它标签页回答；否则后端会在超时后自行收尾）";

/** 卡片状态文案：等待回答 / 已提交 / 提交失败 / 回合已结束未回答。 */
export function describeQuestionStatus(
  outcome: QuestionOutcome,
  detail: string,
  turnEnded: boolean,
): QuestionStatusCopy {
  if (outcome === "answered") return { tone: "ok", label: detail || "已提交" };
  if (outcome === "failed") return { tone: "err", label: detail || QUESTION_FAILED_FALLBACK };
  if (turnEnded) return { tone: "warn", label: QUESTION_TURN_ENDED_LABEL };
  return { tone: "ask", label: QUESTION_PENDING_LABEL };
}
