<script setup lang="ts">
import { computed, h, nextTick, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import type { VNode } from "vue";
import { Alert, Button, Drawer, Dropdown, Menu, Segmented, Tag, Typography } from "ant-design-vue";
import type { MenuProps } from "ant-design-vue";
import { Bubble, Prompts, Sender, ThoughtChain, Welcome } from "ant-design-x-vue";
import {
  ArrowUpOutlined,
  BarChartOutlined,
  CheckOutlined,
  CloseOutlined,
  DownOutlined,
  EditOutlined,
  EyeOutlined,
  MenuOutlined,
  PlusOutlined,
  SendOutlined,
  StopOutlined,
  TeamOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons-vue";
import AgentsPanel from "./AgentsPanel.vue";
import CallPanel from "./CallPanel.vue";
import QuestionCard from "./QuestionCard.vue";
import SideNav from "./SideNav.vue";
import ToolStep from "./ToolStep.vue";
import TracePanel from "./TracePanel.vue";
import UsagePanel from "./UsagePanel.vue";
import type { HealthState, TraceItem, TraceTurn, TurnHistoryItem, TurnStatus } from "../viewModels";
import { summarizeAgents, upsertAgent } from "../lib/agents";
import {
  DEFAULT_AGENT_MODE,
  MODE_HINTS,
  MODE_OPTIONS,
  callTail,
  describeCallOutcome,
  describeMode,
  isAgentMode,
  isCallOpen,
  openCallView,
} from "../lib/call";
import type { CallView } from "../lib/call";
import { fetchAgents } from "../lib/agentsApi";
import {
  CHAT_PERMISSION_HINT,
  CHAT_PERMISSION_LOCK_HINT,
  DEFAULT_AGENT_PERMISSION,
  PERMISSION_HINTS,
  PERMISSION_LABELS,
  PERMISSION_OPTIONS,
  isAgentPermission,
} from "../lib/permission";
import type { AgentPermission } from "../lib/permission";
import { isAskUserToolStart } from "../lib/question";
import type { QuestionOutcome } from "../lib/question";
import { streamAgent } from "../lib/sseClient";
import { EMPTY_COMPACTION_TALLY, formatContext, formatCost, formatCount, tallyCompaction } from "../lib/usage";
import type { CompactionTally } from "../lib/usage";
import { HISTORY_GONE_COPY, fetchMessages, fetchSessionState, fetchSessions, isHistoryGone } from "../lib/sessions";
import type { HistoryMessage, MessagesSnapshot, SessionEntry, SessionStateSnapshot } from "../lib/sessions";
import type { AgentEvent, AgentInfo, AgentMode, QuestionData, SessionStats } from "../types";

type Phase = "idle" | "streaming" | "done" | "error" | "cancelled";
type ToolState = "running" | "done" | "error";

interface TextBlock {
  kind: "text";
  key: string;
  text: string;
}
interface ReasoningBlock {
  kind: "reasoning";
  key: string;
  text: string;
}
interface ToolBlock {
  kind: "tool";
  key: string;
  toolId: string;
  name: string;
  args: Record<string, unknown>;
  state: ToolState;
  preview: string;
}
interface ErrorBlock {
  kind: "error";
  key: string;
  code: string;
  message: string;
}
/** 契约 v1.3 §3.3：提问卡片替代 mcp/ask_user 那一对工具卡，形状按 question_id 去重。 */
interface QuestionBlock {
  kind: "question";
  key: string;
  question: QuestionData;
  outcome: QuestionOutcome;
  detail: string;
}
/** 契约 v1.6.1 §3.7：历史回放里的工具结果，只读、可折叠，不进 ThoughtChain 状态机。 */
interface ToolResultBlock {
  kind: "toolResult";
  key: string;
  name: string;
  isError: boolean;
  text: string;
}
/** 契约 §3.9：一次外呼是一块，块内按到达顺序放通话轮次（文字与音频）。 */
interface CallBlock {
  kind: "call";
  key: string;
  call: CallView;
}
type Block = TextBlock | ReasoningBlock | ToolBlock | ToolResultBlock | ErrorBlock | QuestionBlock | CallBlock;

interface Turn {
  key: string;
  prompt: string;
  blocks: Block[];
  /** done/error/abort 之后置 true：未回答的提问据此标成"本轮已结束，未回答"。 */
  ended: boolean;
  /** 左栏回合历史用它标注终态：同一份数据，不另建状态。 */
  status: TurnStatus;
}

/**
 * 渲染行：连续的 tool 块合并成一条 ThoughtChain（多步执行），
 * 其余块保持原始顺序。行只是视图，状态机仍然写在 blocks 上（一份数据）。
 */
type Row =
  | { kind: "text"; key: string; block: TextBlock | ReasoningBlock }
  | { kind: "chain"; key: string; items: ToolBlock[] }
  | { kind: "question"; key: string; block: QuestionBlock }
  | { kind: "toolResult"; key: string; block: ToolResultBlock }
  | { kind: "call"; key: string; block: CallBlock }
  | { kind: "error"; key: string; block: ErrorBlock };

interface TurnView {
  key: string;
  prompt: string;
  ended: boolean;
  rows: Row[];
  /** 这一回合的工具步骤数（历史回放要给出"用了几次工具"，不只画卡片）。 */
  toolSteps: number;
}

/** ThoughtChain 的一项：状态交给链去画图标，内容用我们自己的工具卡。 */
interface ChainItem {
  key: string;
  status: "loading" | "success" | "error";
  content: VNode;
}

const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/+$/, "");
const CANCELLED_RESET_MS = 900;
/** 通话计时的刷新间隔：半秒足够，且不会让 DOM 每秒抖两次。 */
const CLOCK_TICK_MS = 500;
/**
 * 输入框高度：一行按 antd 的 control-height-lg（40px）算，首屏三行（120px）、会话坞两行（80px）。
 * 高度靠内联 min-height 钉住（autoSize 只在内容超过它时才继续长，最多 8 行）——
 * 不交给 autoSize 的 minRows：它会把 min-height 改写成"行高 × 行数"的内联值，压掉这里的下限。
 */
const COMPOSER_LINE_PX = 40;
const HERO_MIN_ROWS = 3;
const DOCK_MIN_ROWS = 2;
const COMPOSER_AUTO_SIZE = { maxRows: 8 };
const DOCK_AUTO_SIZE = { maxRows: 8 };
const HERO_INPUT_STYLES = { input: { minHeight: `${COMPOSER_LINE_PX * HERO_MIN_ROWS}px` } };
const DOCK_INPUT_STYLES = { input: { minHeight: `${COMPOSER_LINE_PX * DOCK_MIN_ROWS}px` } };

const QUICK_PROMPTS: { key: string; label: string; description: string }[] = [
  { key: "files", label: "列出当前目录的文件", description: "最小的一次工具调用" },
  { key: "docs", label: "统计 docs 目录下有多少篇文档", description: "先跑工具再汇总" },
  { key: "restart", label: "帮我重启一下服务", description: "会触发提问卡片（HITL）" },
];
const QUICK_TEXT = new Map(QUICK_PROMPTS.map((item) => [item.key, item.label]));
const QUICK_ITEMS = QUICK_PROMPTS.map((item) => ({
  key: item.key,
  label: item.label,
  description: item.description,
}));

/** 主区只有两个真实视图：回合时间线（对话）与只读事件平铺（轨迹）。 */
const TAB_OPTIONS: { label: string; value: "chat" | "trace" }[] = [
  { label: "对话", value: "chat" },
  { label: "轨迹", value: "trace" },
];

const phase = ref<Phase>("idle");
const sessionId = ref<string | null>(null);
/** 本会话的工作模式：切换模式必须新会话（后端对同会话换 mode 返回 409）。 */
const mode = ref<AgentMode>(DEFAULT_AGENT_MODE);
/** 本会话的工作权限（契约 v1.8.3 §3.9）：与模式一样在建会话时定死，之后只读。 */
const permission = ref<AgentPermission>(DEFAULT_AGENT_PERMISSION);
/**
 * GET /agent/{sid}/state 给的权威快照（模式/权限/挂载的 MCP）。
 * 有它时 mode/permission 一律照它，/sessions 那一行只在拿不到 /state 时兜底 ——
 * 因为会话行可能已经从 index.json 里消失（实测 s-23ceeeeb），那时行里的值根本不存在。
 */
const sessionState = ref<SessionStateSnapshot | null>(null);
/** 通话中的计时时钟：有未结束的通话时每 500ms 推进一次。 */
const clock = ref(Date.now());
const errorMessage = ref("");
const prompt = ref("");
const turns = ref<Turn[]>([]);
const steerText = ref("");
const queued = ref<string[]>([]);
const steerBusy = ref(false);
const steerError = ref("");
const modelLabel = ref("");
const compactionPhase = ref<"start" | "end" | null>(null);
const compactionTally = ref<CompactionTally>(EMPTY_COMPACTION_TALLY);
const statsTick = ref(0);
/** 子智能体面板：SSE 快照 reducer 与 GET 重建共用这一份列表（按 id 覆盖）。 */
const agents = ref<AgentInfo[]>([]);
const agentsRunning = ref(0);
const agentsLimit = ref(0);
/** 回合已结束 → 仍 running 的条目在本端标"未知结果"。 */
const roundEnded = ref(false);
/** 主区 Tab：对话（Bubble 时间线）| 轨迹（工具链 + 事件流水，只读）。 */
const tab = ref<"chat" | "trace">("chat");
/** <1024px 时左栏折叠进 Drawer。 */
const navOpen = ref(false);
/** 用量面板回报的 /stats 真值：状态条与左栏进度条同读这一份，不重复请求。 */
const stats = ref<SessionStats | null>(null);
const scrollerRef = ref<HTMLElement | null>(null);
/** GET /health 的一次性探测（可手动重试）。 */
const health = ref<HealthState>("unknown");
/** 右侧抽屉：面板始终挂载，只是容器显隐（测试钩子必须在未打开时也在 DOM 里）。 */
const panelOpen = ref(false);
const panelFocus = ref<"usage" | "agents">("usage");
const panelHostRef = ref<HTMLElement | null>(null);
/** 左栏点中的回合：滚动定位 + 高亮。 */
const activeTurnKey = ref<string | null>(null);
/** 会话历史（GET /sessions，契约 v1.6 §3.7）：后端落盘的索引，真实数据。 */
const sessions = ref<SessionEntry[]>([]);
const sessionsLoading = ref(false);
const sessionsError = ref("");
/** 契约 v1.7 §3.8：容量与保留策略（null = 后端没给，界面不编数字）。 */
const sessionsRetentionDays = ref<number | null>(null);
const sessionsTotalBytes = ref<number | null>(null);
/** 正在切换的目标会话；切换失败只报错、不改任何状态（sessionId 仍是上一个）。 */
const switchTarget = ref<string | null>(null);
const sessionSwitchError = ref("");
/** 这条会话的记录已不在磁盘上（/messages 404）：显示空态，绝不回落成「新会话首屏」。 */
const historyMissing = ref(false);
const switching = computed(() => switchTarget.value !== null);

let sequence = 0;
let runToken = 0;
let activeController: AbortController | null = null;
let resetTimer: ReturnType<typeof setTimeout> | null = null;
let clockTimer: ReturnType<typeof setInterval> | null = null;
/** 被提问卡片覆盖的 tool_start（id → 原始 args）：配对的 tool_end 也不再渲染成普通工具卡。 */
const overriddenToolIds = new Map<string, { name: string; args: Record<string, unknown> }>();

const nextKey = (): string => `k${++sequence}`;

const isStreaming = computed(() => phase.value === "streaming");
/** 当前仍在等用户回答的提问（按 question_id 存，渲染在回合内的提问卡片上）。 */
const pendingQuestions = computed<QuestionData[]>(() =>
  turns.value.flatMap((turn) =>
    turn.blocks.flatMap((block) =>
      block.kind === "question" && block.outcome !== "answered" && !turn.ended ? [block.question] : [],
    ),
  ),
);
/** 快照里的 running 缺失（容错回落 0）时，用列表实际计数兜底。 */
const agentsRunningLabel = computed(() => Math.max(agentsRunning.value, summarizeAgents(agents.value).running));
const canSend = computed(() => !isStreaming.value && prompt.value.trim().length > 0);
const statusLabel = computed(() => {
  switch (phase.value) {
    case "idle":
      return "空闲";
    case "streaming":
      return "流式接收中";
    case "done":
      return "本轮完成";
    case "error":
      return "出错";
    case "cancelled":
      return "已取消";
  }
});
const askingText = computed(
  () =>
    `AI 正在等你回答 · ${pendingQuestions.value.length} 个提问（回合仍在流式接收中，回答后它会继续这一回合）`,
);
const turnViews = computed<TurnView[]>(() =>
  turns.value.map((turn) => ({
    key: turn.key,
    prompt: turn.prompt,
    ended: turn.ended,
    rows: buildRows(turn),
    toolSteps: turn.blocks.filter((block) => block.kind === "tool" || block.kind === "toolResult").length,
  })),
);
/**
 * 空会话首屏 = 一个回合都还没有。首屏把输入框收进 hero 一起垂直居中，
 * 一旦有回合（send 会立刻 push 一条 turn）就回到页面底部的固定输入坞。
 * 切换中 / 记录已丢失都不是「新会话首屏」：前者给骨架，后者给空态，否则用户以为会话被重置了。
 */
const isEmpty = computed(() => !switching.value && !historyMissing.value && turnViews.value.length === 0);
const modeLabel = computed(() => describeMode(mode.value));
/** 首屏那一句模式说明：跟着选中的态换，解释「选了它意味着什么」。 */
const modeHint = computed(() => MODE_HINTS[mode.value]);
/**
 * 会话一旦开始，模式就锁死：后端对同一会话换 mode 返回 409，
 * 所以胶囊分段只在「还没开始的新会话」首屏里可选，其余时候顶栏/状态条只读显示本会话的真实模式。
 */
const modeLocked = computed(() => sessionId.value !== null);
const modeLockHint = "这个会话已经开始了：后端对同一会话换模式会返回 409，换模式请点「新会话」";
/** chat 模式没有工具入口：把子智能体入口如实隐藏，不留一个点了没反应的按钮。 */
const hasTools = computed(() => mode.value !== "chat");
/**
 * 契约 v1.8.3 §3.9：chat + write 是 422（不是降级）。所以对话模式下权限控件直接禁用并钉死 read，
 * 不让用户先选到 write 再吃一次报错；真正发出去的权限只有 effectivePermission 这一份。
 */
const chatMode = computed(() => mode.value === "chat");
const effectivePermission = computed<AgentPermission>(() => (chatMode.value ? "read" : permission.value));
const permissionLabel = computed(() => PERMISSION_LABELS[effectivePermission.value]);
/** 会话开始后权限和模式一样锁死；chat 模式下即使还没开始也不可选。 */
const permissionLocked = computed(() => chatMode.value || modeLocked.value);
const permissionHint = computed(() =>
  chatMode.value ? CHAT_PERMISSION_HINT : PERMISSION_HINTS[effectivePermission.value],
);
const permissionLockHint = computed(() => (chatMode.value ? CHAT_PERMISSION_LOCK_HINT : modeLockHint));
/**
 * 首屏卡片底部那一枚权限 chip 的文案：chat 模式直接写「对话模式不写文件」，
 * 因为那时候它不是"当前档位"而是"为什么不给选"。
 */
const permissionChipLabel = computed(() => (chatMode.value ? CHAT_PERMISSION_HINT : permissionLabel.value));
/** 权限 chip 的菜单：两档，当前档位打勾（选中是状态，所以用对勾而不是另一套配色）。 */
const permissionMenuItems = computed<MenuProps["items"]>(() =>
  PERMISSION_OPTIONS.map((option) => ({
    key: option.value,
    label: option.label,
    icon: option.value === effectivePermission.value ? h(CheckOutlined) : undefined,
  })),
);
/** 「+」是真实按钮：点一下给出「暂未实现」的提示，不做点了没反应的假按钮。 */
const plusNotice = ref(false);
function togglePlusNotice(): void {
  plusNotice.value = !plusNotice.value;
}
/** 会话内的只读一行：模式和权限并列，都是本会话的真实值，不新增控件。 */
const sessionScopeText = computed(() => `模式 ${modeLabel.value} · ${permissionLabel.value}`);
/** 状态条只显示 /stats 的真值：没有会话时是破折号，不是 0。 */
const contextText = computed(() => (stats.value ? formatContext(stats.value.context) : "—"));
const tokensTotalText = computed(() => (stats.value ? formatCount(stats.value.tokens.total) : "—"));
const costText = computed(() => formatCost(stats.value?.cost ?? null));
const traceTurns = computed<TraceTurn[]>(() =>
  turns.value.map((turn) => ({ key: turn.key, prompt: turn.prompt, ended: turn.ended, items: traceItems(turn) })),
);
/** 左栏回合历史：真实 turns 数组，序号 + 截断 prompt + 终态 + 当前高亮。 */
const historyItems = computed<TurnHistoryItem[]>(() =>
  turns.value.map((turn, index) => ({
    key: turn.key,
    index: index + 1,
    prompt: turn.prompt,
    status: turn.status,
    active: turn.key === activeTurnKey.value,
  })),
);
const panelTitle = computed(() => (panelFocus.value === "usage" ? "用量与上下文" : "子智能体"));
/** 当前会话在 /sessions 里的 active：false=磁盘上有但未恢复（/stats 会 404），null=列表里查不到。 */
const currentSessionActive = computed<boolean | null>(() => {
  const id = sessionId.value;
  if (!id) return null;
  const entry = sessions.value.find((item) => item.session_id === id);
  return entry ? entry.active : null;
});

function buildRows(turn: Turn): Row[] {
  const rows: Row[] = [];
  for (const block of turn.blocks) {
    if (block.kind === "tool") {
      const last = rows[rows.length - 1];
      if (last && last.kind === "chain") {
        last.items.push(block);
        continue;
      }
      rows.push({ kind: "chain", key: block.key, items: [block] });
      continue;
    }
    if (block.kind === "text" || block.kind === "reasoning") {
      rows.push({ kind: "text", key: block.key, block });
      continue;
    }
    if (block.kind === "question") {
      rows.push({ kind: "question", key: block.key, block });
      continue;
    }
    if (block.kind === "toolResult") {
      rows.push({ kind: "toolResult", key: block.key, block });
      continue;
    }
    if (block.kind === "call") {
      rows.push({ kind: "call", key: block.key, block });
      continue;
    }
    rows.push({ kind: "error", key: block.key, block });
  }
  return rows;
}

function chainItems(items: ToolBlock[]): ChainItem[] {
  return items.map((item) => ({
    key: item.key,
    status: item.state === "running" ? "loading" : item.state === "done" ? "success" : "error",
    content: h(ToolStep, { name: item.name, args: item.args, state: item.state, preview: item.preview }),
  }));
}

const clip = (text: string, max: number): string => (text.length > max ? `${text.slice(0, max)}…` : text);

function describeTool(block: ToolBlock): string {
  const head = `arguments ${clip(JSON.stringify(block.args), 240)}`;
  return block.preview ? `${head}\n${clip(block.preview, 400)}` : head;
}

function describeQuestion(block: QuestionBlock, ended: boolean): string {
  if (block.outcome === "answered") return `${block.question.question} · 已提交：${block.detail}`;
  if (block.outcome === "failed") return `${block.question.question} · 提交失败：${block.detail}`;
  return `${block.question.question} · ${ended ? "本轮已结束，未回答" : "等待回答"}`;
}

/** 通话块在轨迹里的一行摘要：尾号 + 终态 + 句数（不编造号码与时长）。 */
function describeCall(call: CallView): string {
  const state = isCallOpen(call) ? "通话中" : describeCallOutcome(call.outcome ?? "error");
  return `尾号 ${callTail(call.callId)} · ${state} · ${call.turns.length} 句`;
}

/** 有未结束的通话才需要时钟：只在这期间跑 500ms 定时器。 */
function ensureClock(): void {
  clock.value = Date.now();
  if (clockTimer !== null) return;
  clockTimer = setInterval(() => {
    clock.value = Date.now();
  }, CLOCK_TICK_MS);
}

function stopClockIfIdle(): void {
  const busy = turns.value.some((turn) =>
    turn.blocks.some((block) => block.kind === "call" && isCallOpen(block.call)),
  );
  if (busy || clockTimer === null) return;
  clearInterval(clockTimer);
  clockTimer = null;
}

function findCallBlock(turn: Turn, callId: string): CallBlock | undefined {
  return turn.blocks.find((block): block is CallBlock => block.kind === "call" && block.call.callId === callId);
}

/** 轨迹行 = 回合块按到达顺序平铺（块顺序即接收顺序，后端没有更细的时间戳）。 */
function traceItems(turn: Turn): TraceItem[] {
  return turn.blocks.map((block): TraceItem => {
    switch (block.kind) {
      case "text":
        return { key: block.key, kind: "text", title: "助手文本", detail: clip(block.text, 400) };
      case "reasoning":
        return { key: block.key, kind: "reasoning", title: "思考", detail: clip(block.text, 400) };
      case "tool":
        return { key: block.key, kind: "tool", title: block.name, detail: describeTool(block), state: block.state };
      case "question":
        return {
          key: block.key,
          kind: "question",
          title: block.question.header ?? "提问",
          detail: describeQuestion(block, turn.ended),
        };
      case "toolResult":
        return {
          key: block.key,
          kind: "toolResult",
          title: block.name.length > 0 ? "工具结果 · " + block.name : "工具结果",
          detail: clip(block.text, 400),
        };
      case "call":
        return { key: block.key, kind: "call", title: "通话", detail: describeCall(block.call) };
      case "error":
        return { key: block.key, kind: "error", title: block.code, detail: block.message };
    }
  });
}

function useQuickPrompt(info: { data: { key: string } }): void {
  const text = QUICK_TEXT.get(info.data.key);
  if (!text || isStreaming.value) return;
  prompt.value = text;
}

function clearResetTimer(): void {
  if (resetTimer !== null) {
    clearTimeout(resetTimer);
    resetTimer = null;
  }
}

function describeError(cause: unknown): string {
  if (cause instanceof Error) return cause.message || cause.name;
  return String(cause);
}

function appendText(turn: Turn, kind: "text" | "reasoning", text: string): void {
  if (!text) return;
  const last = turn.blocks[turn.blocks.length - 1];
  if (last && last.kind === kind) {
    last.text += text;
    return;
  }
  turn.blocks.push(
    kind === "text" ? { kind: "text", key: nextKey(), text } : { kind: "reasoning", key: nextKey(), text },
  );
}

function findQuestionBlock(turn: Turn, questionId: string): QuestionBlock | undefined {
  return turn.blocks.find(
    (block): block is QuestionBlock => block.kind === "question" && block.question.question_id === questionId,
  );
}

function upsertQuestion(turn: Turn, question: QuestionData): void {
  const existing = findQuestionBlock(turn, question.question_id);
  if (existing) {
    existing.question = question;
    return;
  }
  turn.blocks.push({ kind: "question", key: nextKey(), question, outcome: "pending", detail: "" });
}

function answerQuestion(block: QuestionBlock, detail: string): void {
  block.outcome = "answered";
  block.detail = detail;
}

function failQuestion(block: QuestionBlock, detail: string): void {
  block.outcome = "failed";
  block.detail = detail;
}

function applyEvent(turn: Turn, event: AgentEvent): void {
  switch (event.type) {
    case "session":
      // 换了会话 id：上一条会话的 /state 快照立即作废，不能拿它当新会话的权威值。
      if (sessionId.value !== event.data.session_id) sessionState.value = null;
      sessionId.value = event.data.session_id;
      if (event.data.created) compactionTally.value = EMPTY_COMPACTION_TALLY;
      return;
    case "heartbeat":
      return;
    case "delta":
      appendText(turn, "text", event.data.text);
      return;
    case "reasoning":
      appendText(turn, "reasoning", event.data.text);
      return;
    case "tool_start":
      // 契约 §3.3：Agent 会为提问推一对 mcp/ask_user 工具卡，由提问卡片覆盖，不再重复显示。
      if (isAskUserToolStart(event.data.name, event.data.args)) {
        overriddenToolIds.set(event.data.id, { name: event.data.name, args: event.data.args });
        return;
      }
      turn.blocks.push({
        kind: "tool",
        key: nextKey(),
        toolId: event.data.id,
        name: event.data.name,
        args: event.data.args,
        state: "running",
        preview: "",
      });
      return;
    case "tool_end": {
      const suppressed = overriddenToolIds.get(event.data.id);
      if (suppressed) {
        overriddenToolIds.delete(event.data.id);
        // 兜底：后端若没推 question 帧，就别把这次 ask_user 调用整个吞掉（否则回合会静默卡住）。
        if (turn.blocks.some((block) => block.kind === "question")) return;
        turn.blocks.push({
          kind: "tool",
          key: nextKey(),
          toolId: event.data.id,
          name: suppressed.name,
          args: suppressed.args,
          state: event.data.is_error ? "error" : "done",
          preview: event.data.preview,
        });
        return;
      }
      const pending = turn.blocks.find(
        (block): block is ToolBlock => block.kind === "tool" && block.toolId === event.data.id && block.state === "running",
      );
      const state: ToolState = event.data.is_error ? "error" : "done";
      if (pending) {
        pending.state = state;
        pending.preview = event.data.preview;
        return;
      }
      turn.blocks.push({
        kind: "tool",
        key: nextKey(),
        toolId: event.data.id,
        name: event.data.name,
        args: {},
        state,
        preview: event.data.preview,
      });
      return;
    }
    case "queue":
      queued.value = event.data.steering;
      return;
    case "compaction":
      compactionTally.value = tallyCompaction(compactionTally.value, event.data);
      if (event.data.phase === "start") {
        compactionPhase.value = "start";
        return;
      }
      compactionPhase.value = "end";
      statsTick.value += 1;
      return;
    case "question":
      // 插入在回合中途（不是终态）：回合仍在 streaming，卡片就挂在当前回合里。
      upsertQuestion(turn, event.data);
      return;
    case "agent":
      // 契约 v1.4 §3.5：快照语义 —— 按 id 覆盖，不是追加。
      agents.value = upsertAgent(agents.value, event.data);
      agentsRunning.value = event.data.running;
      agentsLimit.value = event.data.limit;
      return;
    case "call_start":
      // 事件里没有被叫号码，就不显示号码：只给 call_id 尾号 + 计时。
      turn.blocks.push({ kind: "call", key: nextKey(), call: openCallView(event.data.call_id, Date.now()) });
      ensureClock();
      return;
    case "call_turn": {
      const block = findCallBlock(turn, event.data.call_id);
      if (!block) return;
      block.call.turns.push({
        key: nextKey(),
        role: event.data.role,
        text: event.data.text,
        audioPath: event.data.audio_path,
        atMs: event.data.at_ms,
      });
      return;
    }
    case "call_end": {
      const block = findCallBlock(turn, event.data.call_id);
      if (!block) return;
      block.call.endedAt = Date.now();
      block.call.outcome = event.data.outcome;
      block.call.durationMs = event.data.duration_ms;
      block.call.transcriptPath = event.data.transcript_path;
      stopClockIfIdle();
      return;
    }
    case "done":
      sessionId.value = event.data.session_id;
      return;
    case "error":
      errorMessage.value = event.data.message;
      turn.blocks.push({ kind: "error", key: nextKey(), code: event.data.code, message: event.data.message });
      return;
  }
}

/** 面板刷新：GET /agent/{sid}/agents 是唯一的重建来源（挂载 / 回合结束）。 */
async function refreshAgents(): Promise<void> {
  const id = sessionId.value;
  if (!id) return;
  const result = await fetchAgents(API_BASE, id);
  // 后端未就绪或接口缺失时静默：面板保留已有数据，不影响对话。
  if (!result.ok) return;
  if (sessionId.value !== id) return;
  agents.value = result.data.agents;
  agentsRunning.value = result.data.running;
  agentsLimit.value = result.data.limit;
}

function settleCancelled(): void {
  phase.value = "cancelled";
  clearResetTimer();
  resetTimer = setTimeout(() => {
    resetTimer = null;
    if (phase.value === "cancelled") phase.value = "idle";
  }, CANCELLED_RESET_MS);
}

async function send(): Promise<void> {
  const text = prompt.value.trim();
  if (!text || isStreaming.value) return;

  prompt.value = "";
  errorMessage.value = "";
  queued.value = [];
  steerError.value = "";
  compactionPhase.value = null;
  roundEnded.value = false;
  clearResetTimer();

  // 必须是响应式代理：流式期间 delta / tool_start / question 全是对 turn.blocks 的原地修改，
  // 直接改原始对象不触发依赖，模板永不重渲染（提问卡片也就永远不出现）。
  const turn = reactive<Turn>({ key: nextKey(), prompt: text, blocks: [], ended: false, status: "running" });
  turns.value.push(turn);
  activeTurnKey.value = turn.key;
  // 在"记录已丢失"的会话里开始新一轮：时间线已经有内容了，空态让位给这一轮。
  historyMissing.value = false;
  overriddenToolIds.clear();
  tab.value = "chat";
  void nextTick(scrollToBottom);

  const controller = new AbortController();
  activeController = controller;
  phase.value = "streaming";
  const token = ++runToken;

  try {
    const iterator = streamAgent({
      prompt: text,
      sessionId: sessionId.value,
      apiBase: API_BASE,
      signal: controller.signal,
      // work 是后端默认值：默认模式不发这个字段，请求体与契约 v1.x 的形状保持一致。
      mode: mode.value === DEFAULT_AGENT_MODE ? undefined : mode.value,
      // 同理：read 是后端默认值，省略不发；只有 write 才带，避免破坏既有请求体断言。
      permission: effectivePermission.value === DEFAULT_AGENT_PERMISSION ? undefined : effectivePermission.value,
    });

    let outcome: Awaited<ReturnType<typeof iterator.next>>["value"] | null = null;
    for (;;) {
      const step = await iterator.next();
      if (step.done) {
        outcome = step.value;
        break;
      }
      applyEvent(turn, step.value);
      void nextTick(followScroll);
    }

    if (token !== runToken) return;
    if (outcome.sessionId) sessionId.value = outcome.sessionId;

    if (outcome.status === "done") {
      turn.status = "done";
      phase.value = "done";
    } else if (outcome.status === "aborted") {
      turn.status = "cancelled";
      settleCancelled();
    } else {
      turn.status = "error";
      phase.value = "error";
      if (!errorMessage.value) errorMessage.value = outcome.message;
    }
    statsTick.value += 1;
  } catch (cause) {
    if (token !== runToken) return;
    turn.status = "error";
    phase.value = "error";
    errorMessage.value = `未预期的错误：${describeError(cause)}`;
    statsTick.value += 1;
  } finally {
    // 回合结束（done/error/aborted/异常）后，任何仍未回答的提问都要显示"本轮已结束，未回答"并禁用。
    turn.ended = true;
    // 被更晚的回合抢走 token 时不留"永远进行中"的历史行。
    if (turn.status === "running") turn.status = "cancelled";
    if (token === runToken) {
      compactionPhase.value = null;
      // 仍 running 的子智能体在本端标成"未知结果"，随后用快照接口对齐后端真值。
      roundEnded.value = true;
      void refreshAgents();
      // 回合终态后刷新历史（首条消息会新建一条会话，标题/消息数都会变）。
      void loadSessions();
    }
    if (activeController === controller) activeController = null;
  }
}

function resendQueued(): void {
  const text = (queued.value[0] ?? "").trim();
  if (!text || isStreaming.value) return;
  prompt.value = text;
  queued.value = queued.value.slice(1);
  void send();
}

async function steer(): Promise<void> {
  const text = steerText.value.trim();
  const id = sessionId.value;
  if (!text || !id || phase.value !== "streaming") return;

  steerBusy.value = true;
  steerError.value = "";
  try {
    const response = await fetch(`${API_BASE}/agent/${encodeURIComponent(id)}/steer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text }),
    });
    if (!response.ok) {
      const detail = (await response.text()).trim();
      steerError.value =
        response.status === 409
          ? "插话失败：当前回合已经结束（HTTP 409）"
          : `插话失败（HTTP ${response.status}）${detail ? `：${detail.slice(0, 160)}` : ""}`;
      return;
    }
    steerText.value = "";
  } catch (cause) {
    steerError.value = `插话失败：${describeError(cause)}`;
  } finally {
    steerBusy.value = false;
  }
}

function cancel(): void {
  if (!activeController || phase.value !== "streaming") return;
  phase.value = "cancelled";
  activeController.abort();
}

interface ModelCard {
  id?: string;
  name?: string;
  contextWindow?: number;
}

function describeModel(card: ModelCard): string {
  const id = card.id ?? "";
  if (!id) return "";
  const window = typeof card.contextWindow === "number" ? `${card.contextWindow.toLocaleString("en-US")} ctx` : "";
  return window ? `${id} · ${window}` : id;
}

async function loadModel(): Promise<void> {
  try {
    const response = await fetch(`${API_BASE}/models`);
    if (!response.ok) return;
    const cards = (await response.json()) as ModelCard[];
    const first = Array.isArray(cards) ? cards[0] : undefined;
    if (first) modelLabel.value = describeModel(first);
  } catch {
    return;
  }
}

function onStats(value: SessionStats | null): void {
  stats.value = value;
}

async function probeHealth(): Promise<void> {
  try {
    const response = await fetch(`${API_BASE}/health`);
    health.value = response.ok ? "online" : "offline";
  } catch {
    health.value = "offline";
  }
}

function openPanel(target: "usage" | "agents"): void {
  panelFocus.value = target;
  panelOpen.value = true;
  void nextTick(() => scrollToPanel(target));
}

function scrollToPanel(target: "usage" | "agents"): void {
  const host = panelHostRef.value;
  const node = host?.querySelector<HTMLElement>(`[data-panel="${target}"]`);
  if (!node) return;
  if (typeof node.scrollIntoView === "function") {
    node.scrollIntoView({ block: "start", behavior: "smooth" });
    return;
  }
  if (host) host.scrollTop = node.offsetTop;
}

/** 左栏点击历史回合：切回对话 Tab 并滚动定位到该回合。 */
function selectTurn(key: string): void {
  activeTurnKey.value = key;
  navOpen.value = false;
  tab.value = "chat";
  void nextTick(() => {
    const host = scrollerRef.value;
    const node = host?.querySelector<HTMLElement>(`[data-turn="${key}"]`);
    if (!node) return;
    if (typeof node.scrollIntoView === "function") {
      node.scrollIntoView({ block: "start", behavior: "smooth" });
      return;
    }
    if (host) host.scrollTop = node.offsetTop;
  });
}

async function loadSessions(): Promise<void> {
  sessionsLoading.value = true;
  // 后端重启/代理抖动时首屏那一次请求很容易失败；失败一次就停在"共 0 条 + 红条"会让人
  // 以为历史真的没了。自动重试一次（800ms），仍失败才把错误摆出来等人工点「重试」。
  let result = await fetchSessions(API_BASE);
  for (let attempt = 0; !result.ok && attempt < 1; attempt += 1) {
    await new Promise((resolve) => setTimeout(resolve, 800));
    result = await fetchSessions(API_BASE);
  }
  sessionsLoading.value = false;
  if (!result.ok) {
    // 失败保留旧列表，只报错（后端未就绪时不把左栏清空）。
    sessionsError.value = result.error.message;
    return;
  }
  sessions.value = result.data.sessions;
  sessionsRetentionDays.value = result.data.retention_days;
  sessionsTotalBytes.value = result.data.total_bytes;
  sessionsError.value = "";
  syncSessionPermission();
}

/**
 * 会话建立后权限是后端真值：本地选过的只是"这次请求发了什么"。
 * 列表刷新后对齐一次，但 /state 已经给过值就以它为准 —— 列表行可能缺失或过期，不能反过来盖掉权威值。
 */
function syncSessionPermission(): void {
  const id = sessionId.value;
  if (!id) return;
  const authoritative = sessionState.value?.permission;
  if (authoritative) {
    permission.value = authoritative;
    return;
  }
  const entry = sessions.value.find((item) => item.session_id === id);
  if (entry) permission.value = entry.permission;
}

function onSessionsRenamed(): void {
  void loadSessions();
}

/** 删除成功（或 404 幽灵行）：刷列表；删的正是当前会话就必须回空态，不留在一个已删除的会话上。 */
function onSessionDeleted(id: string): void {
  if (id === sessionId.value) newSession();
  void loadSessions();
}

/** 清理过期：被清掉的会话里若有当前会话，同样回空态（prune 永不碰正在流式的会话）。 */
function onSessionsPruned(removedIds: string[]): void {
  if (sessionId.value !== null && removedIds.includes(sessionId.value)) newSession();
  void loadSessions();
}

/**
 * 切工作模式：只允许在还没开始的空会话首屏里选。会话已开始就不许改（后端会 409），
 * 想换模式先点「新会话」，再在首屏的胶囊分段里选。
 */
function changeMode(value: string | number): void {
  if (modeLocked.value || !isAgentMode(value) || value === mode.value || isStreaming.value) return;
  mode.value = value;
}

/**
 * 切工作权限：和模式一样只允许在还没开始的新会话首屏里选。
 * chat 模式下面板已禁用（并发 write 会被后端 422），这里再兜一层守卫。
 */
function changePermission(value: string | number): void {
  if (permissionLocked.value || !isAgentPermission(value) || value === permission.value || isStreaming.value) return;
  permission.value = value;
}

/** Dropdown 菜单回传的是 key 字符串，落到 changePermission 之前先把坏值挡掉。 */
const onPermissionMenuClick: MenuProps["onClick"] = (info) => {
  const key = String(info.key);
  if (isAgentPermission(key)) changePermission(key);
};

/** 输入框里的草稿属于哪条会话就用哪条：切会话 / 新建会话一律清掉，避免草稿串到别的会话。 */
function clearComposer(): void {
  prompt.value = "";
  steerText.value = "";
  queued.value = [];
}

/** 新会话：只清本地（sessionId/turns/面板），不调删除接口 —— 旧会话仍在历史里。 */
function newSession(): void {
  if (isStreaming.value) return;
  sessionId.value = null;
  turns.value = [];
  historyMissing.value = false;
  sessionState.value = null;
  clearComposer();
  steerError.value = "";
  errorMessage.value = "";
  sessionSwitchError.value = "";
  activeTurnKey.value = null;
  phase.value = "idle";
  compactionPhase.value = null;
  compactionTally.value = EMPTY_COMPACTION_TALLY;
  agents.value = [];
  agentsRunning.value = 0;
  agentsLimit.value = 0;
  roundEnded.value = true;
  stats.value = null;
  statsTick.value += 1;
  clearResetTimer();
  if (clockTimer !== null) {
    clearInterval(clockTimer);
    clockTimer = null;
  }
  void refreshAgents();
}

/** 历史消息 → 只读回合：user 消息开新回合，assistant 的 tools/text 进块（ThoughtChain 只展示不可交互）。 */
function rebuildTurns(messages: HistoryMessage[]): Turn[] {
  const built: Turn[] = [];
  let current: Turn | null = null;
  const ensureTurn = (): Turn => {
    if (current) return current;
    current = { key: nextKey(), prompt: "", blocks: [], ended: true, status: "done" };
    built.push(current);
    return current;
  };
  for (const message of messages) {
    if (message.role === "user") {
      current = { key: nextKey(), prompt: message.text, blocks: [], ended: true, status: "done" };
      built.push(current);
      continue;
    }
    const turn = ensureTurn();
    if (message.role === "toolResult") {
      turn.blocks.push({
        kind: "toolResult",
        key: nextKey(),
        name: message.tool?.name ?? "",
        isError: message.tool?.is_error === true,
        text: message.text,
      });
      continue;
    }
    for (const tool of message.tools) {
      const key = nextKey();
      turn.blocks.push({
        kind: "tool",
        key,
        toolId: "hist-" + key,
        name: tool.name,
        args: tool.args,
        state: tool.is_error ? "error" : "done",
        preview: tool.preview,
      });
    }
    if (message.text.length > 0) turn.blocks.push({ kind: "text", key: nextKey(), text: message.text });
  }
  return built;
}

/**
 * 这条历史会话的模式只能取自它自己（/sessions 的 mode，契约 v1.8.2），
 * 绝不沿用本地残留的 mode：否则又会出现「界面写着执行、实际是 chat」的错配。
 */
function resolveSessionMode(target: string): AgentMode {
  const entry = sessions.value.find((item) => item.session_id === target);
  return entry ? entry.mode : DEFAULT_AGENT_MODE;
}

/** 同上，权限也只认这条会话自己的那一行；列表里查不到就按后端默认 read。 */
function resolveSessionPermission(target: string): AgentPermission {
  const entry = sessions.value.find((item) => item.session_id === target);
  return entry ? entry.permission : DEFAULT_AGENT_PERMISSION;
}

/**
 * 切换会话：并发取 `/state`（模式/权限的权威来源）与 `/messages`（只读历史），
 * 全部到手后一次性落地，不存在"换了一半"的中间态。
 * - `/state` 成功 → 采用它的 mode/permission；失败/缺字段 → 保留 /sessions 那一行的值；
 * - `/messages` 404（记录已不在磁盘上）→ 仍然切过去，但显示空态，不显示新会话首屏；
 * - 其它失败（409 / 网络）→ 原地不动，只报可读错误。
 */
async function switchSession(target: string): Promise<void> {
  if (isStreaming.value || switching.value || target === sessionId.value) return;
  sessionSwitchError.value = "";
  switchTarget.value = target;
  const [stateResult, messagesResult] = await Promise.all([
    fetchSessionState(API_BASE, target),
    fetchMessages(API_BASE, target),
  ]);
  switchTarget.value = null;
  let history: MessagesSnapshot | null = null;
  if (messagesResult.ok) {
    history = messagesResult.data;
  } else if (!isHistoryGone(messagesResult.error)) {
    // 409 / 网络：这条会话读不出来，原地不动（sessionId 仍是上一个）。
    sessionSwitchError.value = messagesResult.error.message;
    return;
  }
  sessionId.value = target;
  // 顶栏/状态条的模式与权限以 /state 为准；拿不到才回落到这条会话自己的 /sessions 行。
  const state = stateResult.ok ? stateResult.data : null;
  sessionState.value = state;
  mode.value = state?.mode ?? resolveSessionMode(target);
  permission.value = state?.permission ?? resolveSessionPermission(target);
  turns.value = history ? rebuildTurns(history.messages) : [];
  historyMissing.value = history === null;
  clearComposer();
  steerError.value = "";
  errorMessage.value = "";
  phase.value = "idle";
  compactionPhase.value = null;
  compactionTally.value = EMPTY_COMPACTION_TALLY;
  roundEnded.value = true;
  agents.value = [];
  agentsRunning.value = 0;
  agentsLimit.value = 0;
  stats.value = null;
  const last = turns.value[turns.value.length - 1];
  activeTurnKey.value = last ? last.key : null;
  // 让用量面板按新 sessionId 重新取 /stats（token/上下文/cost 跟着换）。
  statsTick.value += 1;
  clearResetTimer();
  void refreshAgents();
  tab.value = "chat";
  void nextTick(scrollToBottom);
}

/** 流式跟随：用户停在底部附近时自动贴底；手动上滚后不再打扰。 */
function followScroll(): void {
  const host = scrollerRef.value;
  if (!host) return;
  const nearBottom = host.scrollHeight - host.scrollTop - host.clientHeight < 120;
  if (!nearBottom) return;
  host.scrollTop = host.scrollHeight;
}

/** 发送后无条件贴底（新回合开始）。 */
function scrollToBottom(): void {
  const host = scrollerRef.value;
  if (host) host.scrollTop = host.scrollHeight;
}

function switchTab(value: string | number): void {
  tab.value = value === "trace" ? "trace" : "chat";
}

onMounted(() => {
  void loadModel();
  void probeHealth();
  void refreshAgents();
  void loadSessions();
});

onBeforeUnmount(() => {
  clearResetTimer();
  if (clockTimer !== null) {
    clearInterval(clockTimer);
    clockTimer = null;
  }
  activeController?.abort();
  activeController = null;
});
</script>

<template>
  <div class="layout">
    <!-- 面板的挂载点放在最前：Drawer 挂载时它已经在 DOM 里，getContainer 才能指回本组件树。 -->
    <div ref="panelHostRef" class="panelhost"></div>

    <aside class="layout__side">
      <SideNav
        :session-id="sessionId"
        :model-label="modelLabel"
        :health="health"
        :turns="historyItems"
        :stats="stats"
        :phase="phase"
        :status-label="statusLabel"
        :sessions="sessions"
        :sessions-loading="sessionsLoading"
        :sessions-error="sessionsError"
        :busy="switching"
        :switching-to="switchTarget"
        :api-base="API_BASE"
        :retention-days="sessionsRetentionDays"
        :total-bytes="sessionsTotalBytes"
        @select-turn="selectTurn"
        @probe-health="probeHealth"
        @new-session="newSession"
        @select-session="switchSession"
        @retry-sessions="loadSessions"
        @renamed="onSessionsRenamed"
        @deleted="onSessionDeleted"
        @pruned="onSessionsPruned"
      />
    </aside>

    <section class="layout__main">
      <header class="topbar">
        <Button class="topbar__menu" type="text" aria-label="打开会话侧栏" @click="navOpen = true">
          <template #icon><MenuOutlined /></template>
        </Button>
        <div class="topbar__head">
          <Tag class="pill" :data-phase="phase" :bordered="false">{{ statusLabel }}</Tag>
          <Tag v-if="modelLabel" class="model" :bordered="false">{{ modelLabel }}</Tag>
          <!--
            顶栏不再放模式切换控件：选模式是「开新会话」的动作，放在空会话首屏正中更显眼。
            这里只留一枚极小的只读文字，会话中也能随时看到自己是哪种模式；交互边界交给首屏。
          -->
          <Tag class="topbar__modeTag" :bordered="false" :data-mode="mode" :title="modeLocked ? modeLockHint : undefined">
            模式 {{ modeLabel }}
          </Tag>
          <!--
            会话内只读的权限文字：和模式并列，一组字而不是控件——会话建立后权限同样不可改（后端 409）。
          -->
          <Tag
            class="topbar__permissionTag"
            :bordered="false"
            :data-permission="effectivePermission"
            :title="permissionLockHint"
          >
            {{ permissionLabel }}
          </Tag>
        </div>
        <span class="spacer"></span>
        <Segmented class="topbar__tabs" :value="tab" :options="TAB_OPTIONS" @change="switchTab" />
        <Button
          v-if="hasTools"
          class="topbar__entry"
          :type="panelOpen && panelFocus === 'agents' ? 'primary' : 'default'"
          @click="openPanel('agents')"
        >
          <template #icon><TeamOutlined /></template>
          子智能体
          <Tag v-if="agentsLimit > 0" class="topbar__entryBadge" :bordered="false">
            {{ agentsRunningLabel }}/{{ agentsLimit }}
          </Tag>
        </Button>
        <Button class="topbar__entry" :type="panelOpen && panelFocus === 'usage' ? 'primary' : 'default'" @click="openPanel('usage')">
          <template #icon><BarChartOutlined /></template>
          用量与上下文
        </Button>
        <Button danger :disabled="!isStreaming" @click="cancel">
          <template #icon><StopOutlined /></template>
          取消
        </Button>
      </header>

      <div ref="scrollerRef" class="layout__scroll" :class="{ 'layout__scroll--centered': isEmpty }">
        <div class="column">
          <div v-show="tab === 'chat'" class="pane">
            <!-- 切换中先给骨架：不要先闪一下空页（那会被读成"会话被重置了"）。 -->
            <div v-if="switching" class="historyloading" data-testid="history-loading" aria-live="polite">
              <span class="historyloading__bar"></span>
              <span class="historyloading__bar historyloading__bar--short"></span>
              <span class="historyloading__text">加载中…</span>
            </div>
            <!-- 记录已不在磁盘上：只读空态，绝不是"新会话首屏"。 -->
            <div v-else-if="historyMissing" class="historymissing" data-testid="history-missing">
              <Typography.Text class="historymissing__title" strong>没有可回放的历史</Typography.Text>
              <Typography.Text class="historymissing__body" type="secondary">
                {{ HISTORY_GONE_COPY }}
              </Typography.Text>
              <Typography.Text class="historymissing__hint" type="secondary">
                会话 id 仍是 {{ sessionId }}：这条会话仍然可以继续对话，只是本地磁盘上已经没有它的旧记录了。
              </Typography.Text>
            </div>
            <ol v-else-if="turnViews.length" class="thread">
              <li
                v-for="view in turnViews"
                :key="view.key"
                class="turn"
                :data-turn="view.key"
                :data-tool-steps="view.toolSteps"
              >
                <Bubble v-if="view.prompt" class="turn__prompt" placement="end">
                  <template #content>
                    <p class="turn__promptText">{{ view.prompt }}</p>
                  </template>
                </Bubble>

                <!-- 历史回放的"用了几次工具"：一行实数，替代可交互的工具卡细节。 -->
                <Typography.Text v-if="view.toolSteps" class="turn__tools" type="secondary">
                  {{ view.toolSteps }} 个工具步骤
                </Typography.Text>

                <div class="turn__blocks">
                  <template v-for="row in view.rows" :key="row.key">
                    <Bubble v-if="row.kind === 'text'" class="block" placement="start" variant="borderless">
                      <template #content>
                        <pre v-if="row.block.kind === 'text'" class="text">{{ row.block.text }}</pre>
                        <pre v-else class="reasoning">{{ row.block.text }}</pre>
                      </template>
                    </Bubble>
                    <ThoughtChain v-else-if="row.kind === 'chain'" class="chain" :items="chainItems(row.items)" />
                    <QuestionCard
                      v-else-if="row.kind === 'question'"
                      :question="row.block.question"
                      :session-id="sessionId"
                      :api-base="API_BASE"
                      :outcome="row.block.outcome"
                      :detail="row.block.detail"
                      :turn-ended="view.ended"
                      :mode="mode"
                      @answered="answerQuestion(row.block, $event)"
                      @failed="failQuestion(row.block, $event)"
                    />
                    <details
                      v-else-if="row.kind === 'toolResult'"
                      class="toolresult"
                      :data-tone="row.block.isError ? 'err' : 'ok'"
                    >
                      <summary class="toolresult__head">
                        <span class="toolresult__title">
                          {{ row.block.name ? `工具结果 · ${row.block.name}` : "工具结果" }}
                        </span>
                        <span class="toolresult__meta">{{ row.block.text.length }} 字符</span>
                      </summary>
                      <pre class="toolresult__body">{{ row.block.text }}</pre>
                    </details>
                    <CallPanel
                      v-else-if="row.kind === 'call'"
                      class="block"
                      :call="row.block.call"
                      :api-base="API_BASE"
                      :now="clock"
                    />
                    <Alert
                      v-else
                      class="block__error"
                      type="error"
                      show-icon
                      :message="`[${row.block.code}] ${row.block.message}`"
                    />
                  </template>
                </div>

                <Typography.Text v-if="!view.rows.length && isStreaming" class="waiting" type="secondary">
                  等待首包…
                </Typography.Text>
              </li>
            </ol>

            <div v-else class="empty hero" :data-mode="mode" :data-permission="effectivePermission">
              <Welcome
                class="hero__welcome"
                variant="borderless"
                title="有什么我能帮你的吗？"
                description="工具调用、提问、子智能体、用量都在同一条时间线上实时回放；先选个模式，也可以直接点下面的快捷指令。"
              />
              <!-- 空会话里模式可选：胶囊分段，选中项白底 + 轻阴影，未选中透明落在灰底胶囊上。 -->
              <Segmented
                v-if="!modeLocked"
                class="hero__modes"
                :value="mode"
                :options="MODE_OPTIONS"
                aria-label="工作模式"
                @change="changeMode"
              />
              <!-- 会话已开始（含一条没有消息的历史会话）：模式锁死，只读说明为什么不给点。 -->
              <Typography.Text v-else class="hero__locked" type="secondary" :title="modeLockHint">
                模式 {{ modeLabel }}（会话内固定，换模式请新会话）
              </Typography.Text>
              <!-- 说明跟着选中档位走，模式一句、权限一句，各占一行不挤成一坨。 -->
              <div v-if="!modeLocked" class="hero__hints">
                <Typography.Text class="hero__hint" type="secondary" :data-mode="mode" aria-live="polite">
                  {{ modeHint }}
                </Typography.Text>
                <Typography.Text
                  class="hero__permissionHint"
                  type="secondary"
                  :data-permission="effectivePermission"
                  :data-locked="permissionLocked ? 'true' : undefined"
                  aria-live="polite"
                >
                  {{ permissionHint }}
                </Typography.Text>
              </div>
              <!--
                空会话的输入框就长在这一块里：标题 / 胶囊 / 说明 / 输入卡片 / 快捷指令作为整体居中。
                卡片本身只改形态（宽卡片 + 上行输入 / 下行工具条），提交逻辑仍是同一份 send。
                状态与提交逻辑跟会话态完全同一份（prompt、canSend、send），任一时刻 DOM 里只有一个 textarea。
              -->
              <form class="composer hero__composer" @submit.prevent="send">
                <Sender
                  v-model:value="prompt"
                  class="composer__sender"
                  :disabled="isStreaming"
                  :suffix="false"
                  :auto-size="COMPOSER_AUTO_SIZE"
                  :styles="HERO_INPUT_STYLES"
                  placeholder="描述你想要构建的内容，/ 调用指令，@ 文件或对话"
                  @submit="send"
                >
                  <!-- 下行工具条：左边是「+」和权限 chip，右边是模式 / 模型 chip 和圆形发送按钮。 -->
                  <template #footer>
                    <div class="composer__tools">
                      <div class="composer__toolsMain">
                        <Button
                          class="composer__plus"
                          shape="circle"
                          type="text"
                          aria-label="添加附件或引用"
                          title="暂未实现：附件与 @ 引用"
                          @click="togglePlusNotice"
                        >
                          <template #icon><PlusOutlined /></template>
                        </Button>
                        <!--
                          权限 chip：点开 Dropdown 选两档（当前档位打勾）。
                          chat 模式下面板禁用并钉死 read（后端 chat + write 是 422），chip 跟着禁用并写清原因。
                        -->
                        <Dropdown
                          :disabled="permissionLocked"
                          :trigger="['click']"
                          placement="topLeft"
                          overlay-class-name="composer__permissionOverlay"
                        >
                          <button
                            type="button"
                            class="composer__chip composer__permission"
                            :disabled="permissionLocked"
                            :title="permissionLockHint"
                            :data-permission="effectivePermission"
                            aria-label="工作权限"
                            aria-haspopup="menu"
                          >
                            <EditOutlined v-if="effectivePermission === 'write'" class="composer__chipIcon" />
                            <EyeOutlined v-else class="composer__chipIcon" />
                            <span class="composer__chipText">{{ permissionChipLabel }}</span>
                            <DownOutlined class="composer__chipCaret" />
                          </button>
                          <template #overlay>
                            <Menu
                              class="composer__permissionMenu"
                              :items="permissionMenuItems"
                              :selected-keys="[effectivePermission]"
                              @click="onPermissionMenuClick"
                            />
                          </template>
                        </Dropdown>
                      </div>
                      <div class="composer__toolsSide">
                        <!-- 模式在 hero 的胶囊里选，这里只读显示当前档位，不再放第二个可点的入口。 -->
                        <span class="composer__chip composer__mode" :data-mode="mode">{{ modeLabel }}</span>
                        <span v-if="modelLabel" class="composer__chip composer__model">{{ modelLabel }}</span>
                        <Button
                          class="composer__send"
                          shape="circle"
                          type="primary"
                          html-type="submit"
                          :disabled="!canSend"
                          :loading="isStreaming"
                          aria-label="发送"
                        >
                          <template #icon><ArrowUpOutlined /></template>
                        </Button>
                      </div>
                    </div>
                  </template>
                </Sender>
                <Typography.Text v-if="plusNotice" class="composer__notice" type="secondary" aria-live="polite">
                  「+」暂未实现：附件与 @ 引用会在后续版本接上；现在可以直接把内容写进输入框。
                </Typography.Text>
              </form>
              <Prompts :items="QUICK_ITEMS" :wrap="true" @item-click="useQuickPrompt" />
            </div>
          </div>

          <TracePanel
            v-show="tab === 'trace'"
            class="pane"
            :turns="traceTurns"
            :agents="agents"
            :running="agentsRunningLabel"
            :limit="agentsLimit"
            :round-ended="roundEnded"
          />
        </div>
      </div>

      <div class="dock" :class="{ 'dock--empty': isEmpty }">
        <div class="dock__card">
          <Alert v-if="phase === 'error' && errorMessage" class="banner" type="error" :message="errorMessage" show-icon />
          <Alert v-if="pendingQuestions.length" class="asking" type="info" :message="askingText" show-icon />

          <!-- 会话态（有回合）才在底部固定坞里放输入框；空会话首屏的那一个在 hero 里。 -->
          <form v-if="!isEmpty" class="composer" @submit.prevent="send">
            <Sender
              v-model:value="prompt"
              class="composer__input"
              :disabled="isStreaming"
              :auto-size="DOCK_AUTO_SIZE"
              :styles="DOCK_INPUT_STYLES"
              placeholder="输入任务，例如：列出当前目录的文件"
              @submit="send"
            >
              <template #suffix>
                <Button type="primary" html-type="submit" :disabled="!canSend" :loading="isStreaming">
                  <template #icon><SendOutlined /></template>
                  发送
                </Button>
              </template>
            </Sender>
          </form>

          <div v-if="isStreaming" class="steer">
            <Sender
              v-model:value="steerText"
              class="steer__input"
              :disabled="steerBusy"
              placeholder="边跑边插话：补充要求会进队列，模型在当前回合的工具调用之后立刻照做"
              @submit="steer"
            >
              <template #suffix>
                <Button :disabled="!steerText.trim() || steerBusy" :loading="steerBusy" @click="steer">
                  <template #icon><ThunderboltOutlined /></template>
                  插话
                </Button>
              </template>
            </Sender>
          </div>
          <Alert
            v-if="sessionSwitchError"
            class="switch__error"
            type="warning"
            show-icon
            :message="sessionSwitchError"
          />
          <Alert v-if="steerError" class="steer__error" type="error" :message="steerError" show-icon />

          <div v-if="queued.length" class="queue">
            <Typography.Text class="queue__label" type="secondary">插话队列 · {{ queued.length }}</Typography.Text>
            <Tag v-for="(item, index) in queued" :key="index" class="queue__chip" :bordered="false">{{ item }}</Tag>
            <Button v-if="!isStreaming" class="queue__send" size="small" @click="resendQueued">作为新回合发送</Button>
          </div>
          <Alert
            v-if="!isStreaming && queued.length"
            class="queue__warn"
            type="warning"
            show-icon
            :message="`本轮已结束，但上面 ${queued.length} 条插话没有被执行（SDK 在回合结束时就丢弃了它们）。用「作为新回合发送」补发。`"
          />
        </div>
      </div>

      <footer class="status">
        <span class="status__item status__mode" :data-mode="mode" :data-permission="effectivePermission">
          {{ sessionScopeText }}
        </span>
        <span class="status__item">上下文 {{ contextText }}</span>
        <span class="status__item">tokens {{ tokensTotalText }}</span>
        <span class="status__item">cost {{ costText }}</span>
        <span class="status__item status__session">session: {{ sessionId ?? "—" }}</span>
      </footer>
    </section>

    <!-- 右侧面板抽屉：容器常驻、只切换显隐类（不用 v-if），面板与测试钩子因此始终在 DOM 里。 -->
    <div class="paneldrawer" :class="{ 'paneldrawer--open': panelOpen }" :aria-hidden="panelOpen ? undefined : 'true'">
      <div class="paneldrawer__mask" @click="panelOpen = false"></div>
      <aside class="paneldrawer__panel" role="dialog" aria-modal="true" :aria-label="panelTitle">
        <header class="paneldrawer__head">
          <Typography.Text class="paneldrawer__title" strong>{{ panelTitle }}</Typography.Text>
          <Button class="paneldrawer__close" type="text" aria-label="关闭面板" @click="panelOpen = false">
            <template #icon><CloseOutlined /></template>
          </Button>
        </header>
        <div ref="panelHostRef" class="paneldrawer__body">
          <div class="panels">
            <div class="panels__item" data-panel="usage" :class="{ 'is-focus': panelFocus === 'usage' }">
              <UsagePanel
                :session-id="sessionId"
                :streaming="isStreaming"
                :compaction-phase="compactionPhase"
                :tally="compactionTally"
                :refresh-tick="statsTick"
                :api-base="API_BASE"
                :session-active="currentSessionActive"
                @update:stats="onStats"
              />
            </div>

            <div
              v-if="hasTools"
              class="panels__item"
              data-panel="agents"
              :class="{ 'is-focus': panelFocus === 'agents' }"
            >
              <AgentsPanel
                :agents="agents"
                :running="agentsRunningLabel"
                :limit="agentsLimit"
                :round-ended="roundEnded"
              />
            </div>
          </div>
        </div>
      </aside>
    </div>

    <Drawer class="navdrawer" placement="left" :width="288" :open="navOpen" :body-style="{ padding: 0 }" @close="navOpen = false">
      <SideNav
        :session-id="sessionId"
        :model-label="modelLabel"
        :health="health"
        :turns="historyItems"
        :stats="stats"
        :phase="phase"
        :status-label="statusLabel"
        :sessions="sessions"
        :sessions-loading="sessionsLoading"
        :sessions-error="sessionsError"
        :busy="switching"
        :switching-to="switchTarget"
        :api-base="API_BASE"
        :retention-days="sessionsRetentionDays"
        :total-bytes="sessionsTotalBytes"
        @select-turn="selectTurn"
        @probe-health="probeHealth"
        @new-session="newSession"
        @select-session="switchSession"
        @retry-sessions="loadSessions"
        @renamed="onSessionsRenamed"
        @deleted="onSessionDeleted"
        @pruned="onSessionsPruned"
      />
    </Drawer>
  </div>
</template>

<style scoped>
/* 三段式：左栏 260px 常驻 + 主区（顶栏 / 独立滚动的居中对话列 / 底部输入坞 / 状态条）。 */
.layout {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  height: 100vh;
  overflow: hidden;
  background: var(--ant-color-bg-layout);
  color: var(--ant-color-text);
}

.layout__side {
  min-height: 0;
  overflow-y: auto;
  border-right: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--ant-color-bg-layout);
}

.layout__main {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto auto;
  min-width: 0;
  min-height: 0;
}

.layout__scroll {
  min-height: 0;
  overflow-y: auto;
}

/*
 * 空会话首屏：滚动区改成 flex 列，column / pane 逐级撑满，hero 于是落在主区「中部」。
 * 用 flex + 各级 height:auto 的组合居中，不写死像素高度；内容比视口高时 column 会长高，
 * 滚动区照常滚到底，居中不会把底部裁掉。
 */
.layout__scroll--centered {
  display: flex;
  flex-direction: column;
}

.layout__scroll--centered .column {
  flex: 1 1 auto;
  justify-content: center;
}

.layout__scroll--centered .pane {
  flex: 1 1 auto;
  justify-content: center;
}

.column {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-md);
  max-width: 880px;
  margin: 0 auto;
  padding: var(--ant-padding-lg) var(--ant-padding);
}

.pane {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-md);
}

.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-xs) var(--ant-padding);
  border-bottom: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--ant-color-bg-container);
}

.topbar__menu {
  display: none;
}

.topbar__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.topbar__title {
  font-size: var(--ant-font-size-lg);
}

.topbar__tabs,
.topbar__entry {
  flex: none;
}

/* 顶栏那枚极小的只读模式文字：和状态标签同字号，弱化成辅助信息而不是控件。 */
.topbar__modeTag {
  flex: none;
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* 会话内的权限只读文字：与模式标签同字号同底色，看成一组信息，而不是多出来一个控件。 */
.topbar__permissionTag {
  flex: none;
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* write 是"多了一档写能力"，用主色底提示它比只读多挂了一个服务器（仍是只读文字，不可点）。 */
.topbar__permissionTag[data-permission="write"] {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.topbar__entryBadge {
  margin: 0 0 0 var(--ant-margin-xxs);
  padding: 0 var(--ant-padding-xxs);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.spacer {
  flex: 1;
}

.pill,
.model,
.badge {
  margin: 0;
  font-size: var(--ant-font-size-sm);
}

.pill {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

.pill[data-phase="streaming"] {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.pill[data-phase="done"] {
  color: var(--ant-color-success);
  background: var(--ant-color-success-bg);
}

.pill[data-phase="error"] {
  color: var(--ant-color-error);
  background: var(--ant-color-error-bg);
}

.pill[data-phase="cancelled"] {
  color: var(--ant-color-warning);
  background: var(--ant-color-warning-bg);
}

.model {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.badge {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* 抽屉：常驻容器 + visibility/transform 切换；关闭时内容不可聚焦、不可点击。 */
.panelhost {
  display: contents;
}

.paneldrawer {
  position: fixed;
  inset: 0;
  z-index: var(--ant-z-index-popup-base);
  visibility: hidden;
  pointer-events: none;
}

.paneldrawer--open {
  visibility: visible;
  pointer-events: auto;
}

.paneldrawer__mask {
  position: absolute;
  inset: 0;
  background: var(--ant-color-bg-mask);
  opacity: 0;
  transition: opacity var(--ant-motion-duration-mid) var(--ant-motion-ease-in-out);
}

.paneldrawer--open .paneldrawer__mask {
  opacity: 1;
}

.paneldrawer__panel {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  display: flex;
  flex-direction: column;
  width: min(440px, 100%);
  border-left: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--ant-color-bg-container);
  box-shadow: var(--ant-box-shadow-secondary);
  transform: translateX(100%);
  transition: transform var(--ant-motion-duration-mid) var(--ant-motion-ease-in-out);
}

.paneldrawer--open .paneldrawer__panel {
  transform: none;
}

.paneldrawer__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-sm) var(--ant-padding);
  border-bottom: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
}

.paneldrawer__title {
  font-size: var(--ant-font-size);
}

.paneldrawer__close {
  margin-left: auto;
}

.paneldrawer__body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: var(--ant-padding);
}

.panels {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin);
}

.panels__item {
  display: flex;
  flex-direction: column;
  min-width: 0;
  padding: var(--ant-padding-xxs);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius);
}

.panels__item.is-focus {
  border-color: var(--ant-color-primary-border);
}

.dock {
  padding: var(--ant-padding-xs) var(--ant-padding) var(--ant-padding-sm);
}

/* 空会话时输入坞里没东西（输入框在首屏），连卡片描边与留白一起收掉，主区才有完整高度居中。 */
.dock--empty {
  padding: 0;
}

.dock--empty .dock__card {
  padding: 0;
  border: 0;
  background: transparent;
  box-shadow: none;
}

.dock__card {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  max-width: 880px;
  margin: 0 auto;
  padding: var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius-lg);
  background: var(--ant-color-bg-container);
  box-shadow: var(--ant-box-shadow-tertiary);
}

.status {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-sm);
  padding: var(--ant-padding-xxs) var(--ant-padding);
  border-top: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--ant-color-bg-container);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.status__item {
  white-space: nowrap;
}

.status__mode[data-mode="outbound"] {
  color: var(--ant-color-primary);
}

.status__session {
  margin-left: auto;
  font-family: var(--ant-font-family-code, monospace);
}

.composer,
.steer {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
}

.steer__error,
.switch__error,
.queue__warn,
.banner,
.asking {
  margin: 0;
}

.queue {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xxs);
}

.queue__label {
  font-size: var(--ant-font-size-sm);
}

.queue__chip {
  margin: 0;
  max-width: 260px;
  overflow: hidden;
  font-size: var(--ant-font-size-sm);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.queue__send {
  margin-left: auto;
}

.thread {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-lg);
  margin: 0;
  padding: 0;
  list-style: none;
}

.turn {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
  scroll-margin-top: var(--ant-margin-md);
}

.turn__promptText {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.turn__blocks {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

/* 历史回放的工具步骤计数：一行次要小字，跟助手气泡左对齐，不抢正文。 */
.turn__tools {
  align-self: flex-start;
  font-size: var(--ant-font-size-sm);
}

/* 切换会话中的骨架：两条占位条 + 「加载中…」，只占位不承诺内容。 */
.historyloading {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
  width: 100%;
}

.historyloading__bar {
  height: var(--ant-control-height-sm, var(--ant-control-height));
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-fill-secondary);
}

.historyloading__bar--short {
  width: 60%;
}

.historyloading__text {
  color: var(--ant-color-text-secondary);
  font-size: var(--ant-font-size-sm);
}

/* 记录已不在磁盘上：一张安静的说明卡，明确"没有可回放的历史"，不冒充首屏。 */
.historymissing {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-lg);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius-lg, var(--ant-border-radius));
  background: var(--ant-color-bg-container);
}

.historymissing__title,
.historymissing__body,
.historymissing__hint {
  margin: 0;
}

.historymissing__hint {
  font-size: var(--ant-font-size-sm);
}

.block {
  max-width: 100%;
}

.text,
.reasoning {
  margin: 0;
  font-family: inherit;
  white-space: pre-wrap;
  word-break: break-word;
}

.reasoning {
  font-size: var(--ant-font-size-sm);
  font-style: italic;
  color: var(--ant-color-text-secondary);
}

.chain {
  margin: 0;
}

/* ThoughtChain 的内容盒默认按内容收缩，这里让它铺满整行，工具卡才不吃挤。 */
.chain :deep(.ant-thought-chain-node) {
  align-items: stretch;
}

.chain :deep(.ant-thought-chain-node-box) {
  flex: 1 1 auto;
  width: 100%;
  min-width: 0;
}

.block__error,
.waiting {
  margin: 0;
  font-size: var(--ant-font-size-sm);
}

/* 历史回放的工具结果：等宽、可折叠、只读（没有按钮、没有 hover 态）。 */
.toolresult {
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.toolresult[data-tone="err"] {
  border-color: var(--ant-color-error-border);
}

.toolresult__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.toolresult[data-tone="err"] .toolresult__head {
  color: var(--ant-color-error);
}

.toolresult__title {
  font-family: var(--ant-font-family-code, monospace);
}

.toolresult__meta {
  margin-left: auto;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.toolresult__body {
  overflow: auto;
  max-height: 16rem;
  margin: var(--ant-margin-xxs) 0 0;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text);
  white-space: pre-wrap;
  word-break: break-word;
}

.empty {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

/* 空会话首屏：标题居中、胶囊分段紧跟其下，把「选模式 + 输入」放进视线正中（顶栏太边缘，用户看不见）。 */
.hero {
  align-items: center;
  gap: var(--ant-margin-lg);
  text-align: center;
}

/*
 * 首屏输入卡片：一张宽卡（上行无边框输入区 + 下行工具条），描边 + 很轻的阴影，落在 hero 正中。
 * 宽度按 DSH 新建会话页 760–840px 的取值钉在 800px；圆角收到 lg 的两倍（≈16px），比会话态的坞更圆。
 * 空态的列放宽到能装下它，会话态仍是原来的阅读宽度。
 */
.layout__scroll--centered .column {
  width: 100%;
  max-width: 960px;
}

.hero__composer {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  width: 100%;
  max-width: 800px;
  padding: var(--ant-padding) var(--ant-padding) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: calc(var(--ant-border-radius-lg, var(--ant-border-radius)) * 2);
  background: var(--ant-color-bg-container);
  box-shadow: var(--ant-box-shadow-tertiary);
  text-align: left;
}

/* 卡片里的 Sender 只留输入区：内层不再自带描边和灰底，卡片本身才是那层壳。 */
.hero__composer :deep(.ant-sender) {
  padding: 0;
  border: 0;
  background: transparent;
  box-shadow: none;
}

.hero__composer :deep(.ant-sender-content) {
  padding: 0;
}

/*
 * 上行：大号 placeholder 的输入区，没有边框。
 * 最小高度（三行）由 HERO_INPUT_STYLES 的内联 min-height 定，autoSize 上限 8 行 ——
 * 这里只管排版，避免同一件事两处写死。
 */
.hero__composer :deep(.ant-sender-content textarea.ant-sender-input) {
  padding: 0;
  font-size: var(--ant-font-size-lg, var(--ant-font-size));
}

.hero__composer :deep(textarea::placeholder) {
  color: var(--ant-color-text-placeholder);
}

/* 下行工具条：左「+」+ 权限 chip，右 模式 / 模型 chip + 圆形发送。 */
.composer__tools {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding-top: var(--ant-padding-xxs);
}

.composer__toolsMain,
.composer__toolsSide {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: var(--ant-margin-xxs);
}

.composer__toolsSide {
  margin-left: auto;
}

/* chip 一律走 token：描边、圆角、次要文字色，小一号字。 */
.composer__chip {
  display: inline-flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  overflow: hidden;
  max-width: 100%;
  height: var(--ant-control-height);
  padding: 0 var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius-sm, var(--ant-border-radius));
  background: transparent;
  color: var(--ant-color-text-secondary);
  font-family: inherit;
  font-size: var(--ant-font-size-sm);
  line-height: 1;
  white-space: nowrap;
}

/* 权限 chip 可点：hover 才给底色，禁用时只压暗、不换配色。 */
.composer__permission {
  cursor: pointer;
}

.composer__permission:hover:not(:disabled) {
  background: var(--ant-color-fill-tertiary);
}

.composer__permission:disabled {
  cursor: not-allowed;
  color: var(--ant-color-text-disabled);
}

.composer__chipText {
  overflow: hidden;
  text-overflow: ellipsis;
}

.composer__chipIcon,
.composer__chipCaret {
  flex: none;
  font-size: var(--ant-font-size-sm);
}

/* 模式 / 模型 chip 是只读信息，不给可点的暗示。 */
.composer__mode,
.composer__model {
  cursor: default;
}

.composer__model {
  max-width: 240px;
  font-family: var(--ant-font-family-code, monospace);
}

.composer__send {
  flex: none;
  margin-left: var(--ant-margin-xxs);
}

.composer__notice {
  display: block;
  font-size: var(--ant-font-size-sm);
}

/* 标题与副文案之间给一点呼吸，30px 的标题贴着一行小字会显得挤。 */
.hero :deep(.ant-welcome-content-wrapper) {
  gap: var(--ant-margin-xs);
}

.hero :deep(.ant-welcome-title) {
  font-size: var(--ant-font-size-heading2, var(--ant-font-size-xl));
  line-height: var(--ant-line-height-heading2, var(--ant-line-height, normal));
}

/* 胶囊分段：外层是灰底胶囊，选中项贴在它上面的白底卡片（轻阴影），未选中项透出灰底。 */
.hero__modes :deep(.ant-segmented) {
  padding: var(--ant-padding-xxs);
  border-radius: var(--ant-border-radius-lg, var(--ant-border-radius));
  background: var(--ant-color-fill-secondary);
}

.hero__modes :deep(.ant-segmented-item) {
  border-radius: var(--ant-border-radius);
  color: var(--ant-color-text-secondary);
}

/* 三段各自给足够的横向留白，胶囊才不像一排小字。 */
.hero__modes :deep(.ant-segmented-item-label) {
  padding: 0 var(--ant-padding-lg);
  font-size: var(--ant-font-size);
  line-height: var(--ant-control-height-lg, var(--ant-control-height));
}

.hero__modes :deep(.ant-segmented-item-selected) {
  color: var(--ant-color-text);
  background: var(--ant-color-bg-container);
  box-shadow: var(--ant-box-shadow-tertiary, var(--ant-box-shadow));
}

.hero__hint,
.hero__locked {
  font-size: var(--ant-font-size-sm);
}

/*
 * 权限不再占 hero 的一整行：它搬进了输入卡片底部的 chip（Dropdown），
 * 这里只留下模式胶囊那一行，避免同一个开关出现两次。
 */

/* 两句说明各占一行：一行模式、一行权限，中间只留极小的行距。 */
.hero__hints {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  align-items: center;
  max-width: 640px;
}

.hero__permissionHint {
  font-size: var(--ant-font-size-sm);
}

.hero__permissionHint[data-locked="true"] {
  color: var(--ant-color-text-tertiary);
}

/* <1024px：左栏折叠进抽屉，主区全宽；输入坞与状态条不变。 */
@media (max-width: 1023.98px) {
  .layout {
    grid-template-columns: minmax(0, 1fr);
  }

  .layout__side {
    display: none;
  }

  .topbar__menu {
    display: inline-flex;
  }

  .column {
    padding: var(--ant-padding) var(--ant-padding-sm);
  }

  .dock {
    padding: var(--ant-padding-xs) var(--ant-padding-sm) var(--ant-padding-sm);
  }
}
</style>
