import { readErrorDetail } from "./httpErrorDetail";
import { describeBodyFailure, readJsonBody } from "./readBody";
import type {
  AgentMode,
  AnswerPayload,
  CallEndData,
  CallOutcome,
  CallStartData,
  CallTurnData,
  CallTurnRole,
  QuestionData,
} from "../types";

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isNumber = (value: unknown): value is number => typeof value === "number";

const intOrNull = (value: unknown): number | null =>
  isNumber(value) && Number.isFinite(value) ? Math.trunc(value) : null;
const stringOrNull = (value: unknown): string | null => (isString(value) ? value : null);

export const AGENT_MODES: readonly AgentMode[] = ["chat", "work", "outbound"];
export const DEFAULT_AGENT_MODE: AgentMode = "work";

export function isAgentMode(value: unknown): value is AgentMode {
  return isString(value) && (AGENT_MODES as readonly string[]).includes(value);
}

export interface ModeOption {
  label: string;
  value: AgentMode;
}

/** 顶栏三态：chat 没有工具入口，outbound 才有外呼能力。 */
export const MODE_OPTIONS: ModeOption[] = [
  { label: "对话", value: "chat" },
  { label: "执行", value: "work" },
  { label: "外呼", value: "outbound" },
];

const MODE_LABELS: Record<AgentMode, string> = { chat: "对话", work: "执行", outbound: "外呼" };

export function describeMode(mode: AgentMode): string {
  return MODE_LABELS[mode];
}

/**
 * 每种模式的一句话说明：空会话首屏选到哪一态就展示哪一句。
 * 只在这里维护一份文案，顶栏/状态条/筛选都用 MODE_OPTIONS 的短标签，避免同义词漂移。
 */
export const MODE_HINTS: Record<AgentMode, string> = {
  // chat 并非"零工具"：它挂着 ask（可以向你提问确认），只是没有读写/搜索/子智能体。
  chat: "只聊天：不读写文件、不联网搜索，但可以向你提问确认",
  work: "读写文件、搜索、派子智能体，工具都在这一步里用",
  outbound: "在「执行」的基础上再加语音外呼，打电话前要先授权",
};

/* ---------------------------------- 通话事件解码 --------------------------------- */

const CALL_TURN_ROLES: readonly CallTurnRole[] = ["assistant", "merchant"];
const CALL_OUTCOMES: readonly CallOutcome[] = ["completed", "hung_up", "timeout", "error"];

export function decodeCallStart(payload: unknown): CallStartData | null {
  if (!isRecord(payload) || !isString(payload.call_id) || payload.call_id.length === 0) return null;
  return { call_id: payload.call_id };
}

/** call_id + role + text 必填；at_ms 缺失回落 0，audio_path 缺失回落 null（不丢帧）。 */
export function decodeCallTurn(payload: unknown): CallTurnData | null {
  if (!isRecord(payload) || !isString(payload.call_id) || payload.call_id.length === 0) return null;
  const role = payload.role;
  if (!isString(role) || !(CALL_TURN_ROLES as readonly string[]).includes(role)) return null;
  if (!isString(payload.text)) return null;
  return {
    call_id: payload.call_id,
    role: role as CallTurnRole,
    text: payload.text,
    at_ms: intOrNull(payload.at_ms) ?? 0,
    audio_path: stringOrNull(payload.audio_path),
  };
}

export function decodeCallEnd(payload: unknown): CallEndData | null {
  if (!isRecord(payload) || !isString(payload.call_id) || payload.call_id.length === 0) return null;
  const outcome = payload.outcome;
  if (!isString(outcome) || !(CALL_OUTCOMES as readonly string[]).includes(outcome)) return null;
  return {
    call_id: payload.call_id,
    outcome: outcome as CallOutcome,
    duration_ms: intOrNull(payload.duration_ms) ?? 0,
    transcript_path: stringOrNull(payload.transcript_path),
  };
}

const CALL_OUTCOME_LABELS: Record<CallOutcome, string> = {
  completed: "已完成",
  hung_up: "对方挂机",
  timeout: "超时",
  error: "出错",
};

/** 四种终态的中文文案；后端新增枚举时原样显示，不猜。 */
export function describeCallOutcome(outcome: CallOutcome): string {
  return CALL_OUTCOME_LABELS[outcome] ?? outcome;
}

/* ---------------------------------- 通话视图模型 --------------------------------- */

export interface CallTurnView {
  key: string;
  role: CallTurnRole;
  text: string;
  audioPath: string | null;
  atMs: number;
}

/** 一通话一块：startedAt 是本地收帧时间（后端事件里没有通话开始时间戳）。 */
export interface CallView {
  callId: string;
  startedAt: number;
  endedAt: number | null;
  turns: CallTurnView[];
  outcome: CallOutcome | null;
  durationMs: number | null;
  transcriptPath: string | null;
}

export function openCallView(callId: string, startedAt: number): CallView {
  return { callId, startedAt, endedAt: null, turns: [], outcome: null, durationMs: null, transcriptPath: null };
}

export function isCallOpen(call: CallView): boolean {
  return call.endedAt === null;
}

/** 通话中按本地时钟走，结束后用后端报的 duration_ms（没有就用本地差值）。 */
export function callElapsedMs(call: CallView, now: number): number {
  if (call.endedAt !== null) {
    return call.durationMs ?? Math.max(0, call.endedAt - call.startedAt);
  }
  return Math.max(0, now - call.startedAt);
}

/** mm:ss（超过 99 分钟就让分钟位自然增长，不截断）。 */
export function formatCallClock(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return String(minutes).padStart(2, "0") + ":" + String(seconds).padStart(2, "0");
}

/** call_id 尾号：事件里没有号码，就只显示尾号，绝不编造被叫号码。 */
export function callTail(callId: string): string {
  return callId.length <= 4 ? callId : callId.slice(-4);
}

export function basename(path: string): string {
  const parts = path.split(/[\\/]/).filter((part) => part.length > 0);
  return parts.length > 0 ? parts[parts.length - 1] : "";
}

/**
 * 音频地址：{apiBase}/voice/audio/{call_id}/{basename(audio_path)}。
 * 没有 audio_path 或 call_id → null（不渲染播放器，也不编造 URL）。
 */
export function voiceAudioUrl(apiBase: string, callId: string, audioPath: string | null): string | null {
  if (!callId || !audioPath) return null;
  const name = basename(audioPath);
  if (name.length === 0) return null;
  const base = (apiBase ?? "").replace(/\/+$/, "");
  return base + "/voice/audio/" + encodeURIComponent(callId) + "/" + encodeURIComponent(name);
}

/* ----------------------------------- 电话号识别 ----------------------------------- */

const PHONE_PATTERN = /\+?\d{6,15}/;

/** 取第一个匹配的电话号；没有就是 null（界面据此不出现「拨号并回答」）。 */
export function extractPhone(text: string): string | null {
  const match = PHONE_PATTERN.exec(text);
  if (!match) return null;
  return match[0].length >= 6 ? match[0] : null;
}

export function firstPhone(texts: readonly string[]): string | null {
  for (const text of texts) {
    const found = extractPhone(text);
    if (found) return found;
  }
  return null;
}

/** 号码只可能来自问题正文或**已选**选项的 label/description。 */
export function phoneSources(question: QuestionData, labels: readonly string[]): string[] {
  const sources: string[] = [question.question];
  for (const option of question.options) {
    if (!labels.includes(option.label)) continue;
    sources.push(option.label);
    if (option.description) sources.push(option.description);
  }
  return sources;
}

export function questionPhone(question: QuestionData, labels: readonly string[]): string | null {
  return firstPhone(phoneSources(question, labels));
}

/* ----------------------------------- 外呼授权 ----------------------------------- */

export interface CallBrief {
  goal: string;
  when: string;
  items: string[];
}

const clipText = (text: string, max: number): string => (text.length > max ? text.slice(0, max) : text);

/** 授权 brief：goal=问题正文，when=已选选项（没有就是"立即"），items=已选 + 自由输入。 */
export function buildCallBrief(question: QuestionData, labels: readonly string[], custom: string): CallBrief {
  const goal = clipText(question.question.trim(), 200);
  const picked = labels.map((label) => label.trim()).filter((label) => label.length > 0);
  const typed = custom.trim();
  const items = [...picked, typed].filter((item) => item.length > 0);
  return { goal, when: picked.length > 0 ? picked.join("、") : "立即", items: items.length > 0 ? items : [goal] };
}

/** 回答正文：自由输入优先，否则用已选选项拼起来。 */
export function answerTextOf(payload: AnswerPayload): string {
  const typed = (payload.custom ?? "").trim();
  if (typed.length > 0) return typed;
  return payload.labels.join("、");
}

export const APPROVAL_TOKEN_SUFFIX = "approval_token";

/** 回答文本改成「<原答案>；approval_token=<token>」——token 对模型是黑盒凭证。 */
export function withApprovalToken(text: string, token: string): string {
  const head = text.trim().replace(/；+$/, "");
  return head.length > 0 ? head + "；" + APPROVAL_TOKEN_SUFFIX + "=" + token : APPROVAL_TOKEN_SUFFIX + "=" + token;
}

/** 带 token 的回答：整段答案进 custom，token 完整可解析。 */
export function applyApprovalToken(payload: AnswerPayload, token: string): AnswerPayload {
  return {
    question_id: payload.question_id,
    labels: [],
    custom: withApprovalToken(answerTextOf(payload), token),
  };
}

export type ApprovalFailureCode = "not-allowed" | "mode" | "disabled" | "missing" | "http" | "network";

export type VoiceApprovalDialog =
  | { ok: true; token: string; expiresAt: number | null; to: string }
  | { ok: false; code: ApprovalFailureCode; message: string };

export interface VoiceApprovalOptions {
  sessionId: string;
  to: string;
  brief: CallBrief;
  apiBase?: string;
  fetchImpl?: typeof fetch;
}

export const APPROVAL_DENIED_COPY = "该号码不在允许的外呼白名单里";
export const APPROVAL_MODE_COPY = "当前模式不允许外呼";
export const APPROVAL_DISABLED_COPY = "外呼未启用";
export const APPROVAL_MISSING_COPY = "会话不存在";

/** 409 同时覆盖两种拒绝：模式不允许（body 带 mode）与外呼未启用（body 带 disabled）。 */
export function describeApprovalFailure(status: number, detail: string): { code: ApprovalFailureCode; message: string } {
  const suffix = detail ? "：" + detail : "";
  if (status === 403) return { code: "not-allowed", message: APPROVAL_DENIED_COPY };
  if (status === 404) return { code: "missing", message: APPROVAL_MISSING_COPY };
  if (status === 409) {
    const modeRefusal = /mode/i.test(detail) && /not enabled/i.test(detail);
    const copy = modeRefusal ? APPROVAL_MODE_COPY : APPROVAL_DISABLED_COPY;
    return { code: modeRefusal ? "mode" : "disabled", message: copy + suffix };
  }
  return { code: "http", message: "请求外呼授权失败（HTTP " + status + "）" + suffix };
}

/** POST /agent/{sid}/voice/approval：拿到 token 才算授权成功，失败一律不提交回答。 */
export async function requestVoiceApproval(options: VoiceApprovalOptions): Promise<VoiceApprovalDialog> {
  const doFetch = options.fetchImpl ?? fetch;
  const base = (options.apiBase ?? "").replace(/\/+$/, "");
  const url = base + "/agent/" + encodeURIComponent(options.sessionId) + "/voice/approval";
  let response: Response;
  try {
    response = await doFetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ to: options.to, brief: options.brief }),
    });
  } catch (cause) {
    const message = cause instanceof Error ? cause.message || cause.name : String(cause);
    return { ok: false, code: "network", message: "请求外呼授权失败：无法连接后端（" + message + "）" };
  }
  if (response.ok) {
    const body = await readJsonBody(response);
    // 读 body 失败 / 非 JSON 与「JSON 里没有 token」不是同一件事，别都报成"没有 token"。
    if (!body.ok) {
      return { ok: false, code: "http", message: describeBodyFailure("请求外呼授权失败：", body.kind, body.reason) };
    }
    const payload: unknown = body.payload;
    const token = isRecord(payload) ? stringOrNull(payload.token) : null;
    if (!token) return { ok: false, code: "http", message: "请求外呼授权失败：响应里没有 token" };
    const expiresAt = isRecord(payload) ? intOrNull(payload.expires_at) : null;
    const to = isRecord(payload) ? (stringOrNull(payload.to) ?? options.to) : options.to;
    return { ok: true, token, expiresAt, to };
  }
  const detail = await readErrorDetail(response);
  const failure = describeApprovalFailure(response.status, detail);
  return { ok: false, code: failure.code, message: failure.message };
}
