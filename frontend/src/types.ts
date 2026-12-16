export interface SessionData {
  session_id: string;
  created: boolean;
}

export interface HeartbeatData {
  ts: number;
}

export interface DeltaData {
  text: string;
}

export interface ReasoningData {
  text: string;
}

export interface ToolStartData {
  id: string;
  name: string;
  args: Record<string, unknown>;
}

export interface ToolEndData {
  id: string;
  name: string;
  is_error: boolean;
  preview: string;
}

export interface QueueData {
  steering: string[];
  follow_up: string[];
}

export type CompactionPhase = "start" | "end";

/** 契约 v1.2.1：只有 phase 必填，其余缺失回落 null（不丢帧）。 */
export interface CompactionData {
  phase: CompactionPhase;
  auto: boolean | null;
  error: string | null;
  tokens_before: number | null;
  summary_chars: number | null;
}

/** 契约 v1.3 §3.3：提问的单个选项，description 可为 null。 */
export interface QuestionOption {
  label: string;
  description: string | null;
}

/** 契约 v1.3 §3.3 SSE event: question —— 插入在回合中途，不是终态。 */
export interface QuestionData {
  question_id: string;
  header: string | null;
  question: string;
  options: QuestionOption[];
  multi_select: boolean;
  allow_custom: boolean;
}

/** POST /agent/{sid}/answer 的请求体（labels 与 custom 至少给一个）。 */
export interface AnswerPayload {
  question_id: string;
  labels: string[];
  custom: string | null;
}

export interface DoneData {
  session_id: string;
  stop_reason: "settled" | "aborted" | "timeout";
}

export interface ErrorData {
  code: string;
  message: string;
}

/** 契约 v1.4 §3.5：子智能体状态只有四值，failed 必须带 error。 */
export type AgentState = "spawned" | "running" | "finished" | "failed";

/** 契约 v1.4 §3.5 SSE event: agent —— **快照语义**（每次变化推全量），id 是 reducer 的 key。 */
export interface AgentInfo {
  id: string;
  /** 仅用于展示，主模型可能复用名字；缺失回落 null。 */
  name: string | null;
  state: AgentState;
  task: string | null;
  result: string | null;
  error: string | null;
  turns: number;
  duration_ms: number;
  model: string | null;
  running: number;
  limit: number;
  started_at: number;
}

/** GET /agent/{sid}/agents 的响应形状（面板刷新只靠它重建）。 */
export interface AgentsSnapshot {
  session_id: string;
  limit: number;
  running: number;
  agents: AgentInfo[];
}

/** 面板汇总：总数与三态计数（spawned 计入 total，不单列）。 */
export interface SubagentsStat {
  total: number;
  running: number;
  finished: number;
  failed: number;
}

/** 契约 §3.9：一次通话的三帧事件（start / turn / end），一方是助手，一方是商家。 */
export type CallTurnRole = "assistant" | "merchant";

export interface CallStartData {
  call_id: string;
}

/** call_turn：audio_path 缺省 = 该轮没落盘，前端不给播放器（不编造地址）。 */
export interface CallTurnData {
  call_id: string;
  role: CallTurnRole;
  text: string;
  at_ms: number;
  audio_path: string | null;
}

export type CallOutcome = "completed" | "hung_up" | "timeout" | "error";

export interface CallEndData {
  call_id: string;
  outcome: CallOutcome;
  duration_ms: number;
  transcript_path: string | null;
}

/** 会话工作模式：chat 无工具、work 常规、outbound 才会出现外呼能力。 */
export type AgentMode = "chat" | "work" | "outbound";

export type AgentEvent =
  | { type: "session"; data: SessionData }
  | { type: "heartbeat"; data: HeartbeatData }
  | { type: "delta"; data: DeltaData }
  | { type: "reasoning"; data: ReasoningData }
  | { type: "tool_start"; data: ToolStartData }
  | { type: "tool_end"; data: ToolEndData }
  | { type: "queue"; data: QueueData }
  | { type: "compaction"; data: CompactionData }
  | { type: "question"; data: QuestionData }
  | { type: "agent"; data: AgentInfo }
  | { type: "call_start"; data: CallStartData }
  | { type: "call_turn"; data: CallTurnData }
  | { type: "call_end"; data: CallEndData }
  | { type: "done"; data: DoneData }
  | { type: "error"; data: ErrorData };

/** GET /agent/{sid}/stats 的响应形状（契约 §3.2，下划线口径）。 */
export interface StatsTokens {
  input: number;
  output: number;
  cache_read: number;
  cache_write: number;
  total: number;
}

export interface StatsContext {
  used: number | null;
  window: number | null;
  percent: number | null;
}

export interface StatsMessages {
  user: number;
  assistant: number;
  total: number;
}

export interface StatsTools {
  calls: number;
  results: number;
}

export interface SessionStats {
  session_id: string;
  tokens: StatsTokens;
  context: StatsContext;
  messages: StatsMessages;
  tools: StatsTools;
  cost: number | null;
  auto_compaction: boolean;
}

/** POST /agent/{sid}/compact 的响应形状。 */
export interface CompactResult {
  session_id: string;
  before: StatsContext;
  after: StatsContext;
  compacted: boolean;
  /** SDK 拒绝原因（取自同一次压缩的 compaction_end.error），无原因时为 null。 */
  reason: string | null;
}

/** POST /agent/{sid}/auto-compaction 的响应形状。 */
export interface AutoCompactionResult {
  session_id: string;
  auto_compaction: boolean;
}
