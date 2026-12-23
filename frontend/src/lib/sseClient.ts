import { decodeAgentData } from "./agents";
import { decodeCallEnd, decodeCallStart, decodeCallTurn } from "./call";
import { readErrorDetail } from "./httpErrorDetail";
import { decodeQuestionData } from "./question";
import type { AgentPermission } from "./permission";
import type {
  AgentEvent,
  AgentMode,
  CompactionData,
  DeltaData,
  DoneData,
  ErrorData,
  HeartbeatData,
  QuestionData,
  QueueData,
  ReasoningData,
  SessionData,
  ToolEndData,
  ToolStartData,
} from "../types";

export interface RawFrame {
  event: string;
  data: string;
}

export type StreamOutcome =
  | { status: "done"; sessionId: string | null }
  | { status: "error"; sessionId: string | null; code: string; message: string }
  | { status: "aborted"; sessionId: string | null };

export interface StreamOptions {
  prompt: string;
  sessionId?: string | null;
  apiBase?: string;
  signal?: AbortSignal;
  /** 契约 §3.9：省略 = 后端默认 work；换模式必须新会话（同会话换 mode 是 409）。 */
  mode?: AgentMode;
  /** 契约 §3.9：省略 = read（三档 read / write / full）；会话建立后同样不可改（同会话换 permission 是 409）。 */
  permission?: AgentPermission;
  /**
   * 契约 v1.8.6：工作目录（绝对路径，会话内不可改）。省略 = 后端仓库根，
   * 所以"没选目录"时整个字段都不写，既有请求体断言因此不受影响。
   */
  workspace?: string;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isNumber = (value: unknown): value is number => typeof value === "number";
const isBoolean = (value: unknown): value is boolean => typeof value === "boolean";

/** 契约 v1.2.1：compaction 的可空字段缺失一律回落 null，只有 phase 缺失才丢帧。 */
const intOrNull = (value: unknown): number | null =>
  isNumber(value) && Number.isFinite(value) ? Math.trunc(value) : null;
const boolOrNull = (value: unknown): boolean | null => (isBoolean(value) ? value : null);
const stringOrNull = (value: unknown): string | null => (isString(value) ? value : null);

const COMPACTION_PHASES = ["start", "end"] as const;
type CompactionPhaseName = (typeof COMPACTION_PHASES)[number];
const isCompactionPhase = (value: unknown): value is CompactionPhaseName =>
  isString(value) && (COMPACTION_PHASES as readonly string[]).includes(value);

const stringList = (value: unknown): string[] =>
  Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];

const STOP_REASONS = ["settled", "aborted", "timeout"] as const;
type StopReason = (typeof STOP_REASONS)[number];
const isStopReason = (value: unknown): value is StopReason =>
  isString(value) && (STOP_REASONS as readonly string[]).includes(value);

const FRAME_BOUNDARY = /\r\n\r\n|\n\n/;

function parseFrame(block: string): RawFrame | null {
  const dataLines: string[] = [];
  let eventName = "message";
  for (const raw of block.split(/\r\n|\n|\r/)) {
    const line = raw.trim();
    if (line.length === 0 || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");
    if (field === "event") eventName = value;
    else if (field === "data") dataLines.push(value);
  }
  if (dataLines.length === 0) return null;
  return { event: eventName, data: dataLines.join("\n") };
}

export class SseFrameParser {
  private buffer = "";

  push(chunk: string): RawFrame[] {
    this.buffer += chunk;
    const frames: RawFrame[] = [];
    let boundary = FRAME_BOUNDARY.exec(this.buffer);
    while (boundary) {
      const block = this.buffer.slice(0, boundary.index);
      this.buffer = this.buffer.slice(boundary.index + boundary[0].length);
      const frame = parseFrame(block);
      if (frame) frames.push(frame);
      boundary = FRAME_BOUNDARY.exec(this.buffer);
    }
    return frames;
  }

  get pending(): string {
    return this.buffer;
  }
}

export function decodeFrame(frame: RawFrame): AgentEvent | null {
  let payload: unknown;
  try {
    payload = JSON.parse(frame.data);
  } catch {
    return null;
  }
  if (!isRecord(payload)) return null;

  switch (frame.event) {
    case "session": {
      if (!isString(payload.session_id) || !isBoolean(payload.created)) return null;
      const data: SessionData = { session_id: payload.session_id, created: payload.created };
      return { type: "session", data };
    }
    case "heartbeat": {
      if (!isNumber(payload.ts)) return null;
      const data: HeartbeatData = { ts: payload.ts };
      return { type: "heartbeat", data };
    }
    case "delta": {
      if (!isString(payload.text)) return null;
      const data: DeltaData = { text: payload.text };
      return { type: "delta", data };
    }
    case "reasoning": {
      if (!isString(payload.text)) return null;
      const data: ReasoningData = { text: payload.text };
      return { type: "reasoning", data };
    }
    case "tool_start": {
      if (!isString(payload.id) || !isString(payload.name)) return null;
      const data: ToolStartData = {
        id: payload.id,
        name: payload.name,
        args: isRecord(payload.args) ? payload.args : {},
      };
      return { type: "tool_start", data };
    }
    case "tool_end": {
      if (!isString(payload.id) || !isString(payload.name) || !isBoolean(payload.is_error)) return null;
      const data: ToolEndData = {
        id: payload.id,
        name: payload.name,
        is_error: payload.is_error,
        preview: isString(payload.preview) ? payload.preview : "",
      };
      return { type: "tool_end", data };
    }
    case "queue": {
      const data: QueueData = {
        steering: stringList(payload.steering),
        follow_up: stringList(payload.follow_up),
      };
      return { type: "queue", data };
    }
    case "compaction": {
      // phase 是这一帧的唯一必需字段：缺失或非 start/end 视为非法帧，丢弃但不影响流。
      if (!isCompactionPhase(payload.phase)) return null;
      const data: CompactionData = {
        phase: payload.phase,
        auto: boolOrNull(payload.auto),
        error: stringOrNull(payload.error),
        tokens_before: intOrNull(payload.tokens_before),
        summary_chars: intOrNull(payload.summary_chars),
      };
      return { type: "compaction", data };
    }
    case "question": {
      // 契约 v1.3 §3.3：question_id 与 question 必填，其余容错；非法帧丢弃但不影响流。
      const data: QuestionData | null = decodeQuestionData(payload);
      if (!data) return null;
      return { type: "question", data };
    }
    case "agent": {
      // 契约 v1.4 §3.5：id + state 必填（state 不在四值内 → 丢帧不断流），其余容错回落 null/0。
      const data = decodeAgentData(payload);
      if (!data) return null;
      return { type: "agent", data };
    }
    case "call_start": {
      const data = decodeCallStart(payload);
      if (!data) return null;
      return { type: "call_start", data };
    }
    case "call_turn": {
      const data = decodeCallTurn(payload);
      if (!data) return null;
      return { type: "call_turn", data };
    }
    case "call_end": {
      const data = decodeCallEnd(payload);
      if (!data) return null;
      return { type: "call_end", data };
    }
    case "done": {
      if (!isString(payload.session_id) || !isStopReason(payload.stop_reason)) return null;
      const data: DoneData = { session_id: payload.session_id, stop_reason: payload.stop_reason };
      return { type: "done", data };
    }
    case "error": {
      if (!isString(payload.code) || !isString(payload.message)) return null;
      const data: ErrorData = { code: payload.code, message: payload.message };
      return { type: "error", data };
    }
    default:
      return null;
  }
}

function describeCause(cause: unknown): string {
  if (cause instanceof Error) return cause.message || cause.name;
  return String(cause);
}

function isAbortCause(cause: unknown): boolean {
  return isRecord(cause) || cause instanceof Error
    ? (cause as { name?: unknown }).name === "AbortError"
    : false;
}

function errorEvent(code: string, message: string): AgentEvent {
  const data: ErrorData = { code, message };
  return { type: "error", data };
}

export async function* streamAgent(
  options: StreamOptions,
): AsyncGenerator<AgentEvent, StreamOutcome, void> {
  const base = (options.apiBase ?? "").replace(/\/+$/, "");
  let sessionId = options.sessionId ?? null;

  const notifyAbort = async (): Promise<void> => {
    if (!sessionId) return;
    try {
      await fetch(`${base}/agent/${encodeURIComponent(sessionId)}/abort`, { method: "POST" });
    } catch {
      return;
    }
  };

  let response: Response;
  try {
    const body: Record<string, unknown> = { prompt: options.prompt };
    if (sessionId) body.session_id = sessionId;
    // 只在调用方显式给 mode 时带上：不给就不写这个字段，既有请求体形状不变。
    if (options.mode) body.mode = options.mode;
    // 同理：read 是后端默认值，不写进 body；只有 write 才带上（既有断言因此不受影响）。
    if (options.permission) body.permission = options.permission;
    // v1.8.6：只有显式选过目录才带 workspace（仓库根是后端默认值，不写进 body）。
    if (options.workspace) body.workspace = options.workspace;
    const init: RequestInit = {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body),
    };
    if (options.signal) init.signal = options.signal;
    response = await fetch(`${base}/agent/stream`, init);
  } catch (cause) {
    if (isAbortCause(cause)) {
      await notifyAbort();
      return { status: "aborted", sessionId };
    }
    const message = `无法连接后端：${describeCause(cause)}`;
    yield errorEvent("internal", message);
    return { status: "error", sessionId, code: "internal", message };
  }

  if (!response.ok) {
    const detail = await readErrorDetail(response);
    const suffix = detail ? `：${detail}` : "";
    if (response.status === 409) {
      const message = `会话正在流式输出中（HTTP 409）${suffix}`;
      yield errorEvent("busy", message);
      return { status: "error", sessionId, code: "busy", message };
    }
    const message = `请求失败（HTTP ${response.status}）${suffix}`;
    yield errorEvent("internal", message);
    return { status: "error", sessionId, code: "internal", message };
  }

  if (!response.body) {
    const message = "响应没有可读的事件流";
    yield errorEvent("internal", message);
    return { status: "error", sessionId, code: "internal", message };
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SseFrameParser();

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) {
        const flushed = parser.push(decoder.decode());
        for (const frame of flushed) {
          const event = decodeFrame(frame);
          if (!event) continue;
          if (event.type === "session") sessionId = event.data.session_id;
          yield event;
          if (event.type === "done") return { status: "done", sessionId };
          if (event.type === "error") {
            return { status: "error", sessionId, code: event.data.code, message: event.data.message };
          }
        }
        const message = "SSE 流在终态事件前结束";
        yield errorEvent("internal", message);
        return { status: "error", sessionId, code: "internal", message };
      }

      for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
        const event = decodeFrame(frame);
        if (!event) continue;
        if (event.type === "session") sessionId = event.data.session_id;
        yield event;
        if (event.type === "done") return { status: "done", sessionId };
        if (event.type === "error") {
          return { status: "error", sessionId, code: event.data.code, message: event.data.message };
        }
      }
    }
  } catch (cause) {
    if (isAbortCause(cause)) {
      await notifyAbort();
      return { status: "aborted", sessionId };
    }
    const message = `流读取失败：${describeCause(cause)}`;
    yield errorEvent("internal", message);
    return { status: "error", sessionId, code: "internal", message };
  } finally {
    try {
      await reader.cancel();
    } catch {
      /* reader 已释放 */
    }
    try {
      reader.releaseLock();
    } catch {
      /* reader 已释放 */
    }
  }
}
