<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { Alert, Button, Drawer, Modal, Segmented, Spin, Tag, Typography } from "ant-design-vue";
import { Prompts, Sender, Welcome } from "ant-design-x-vue";
import { CloseOutlined, FolderOutlined, ThunderboltOutlined } from "@ant-design/icons-vue";
import AgentsPanel from "./AgentsPanel.vue";
import CallPanel from "./CallPanel.vue";
import Composer from "./Composer.vue";
import SideNav from "./SideNav.vue";
import Timeline from "./Timeline.vue";
import TopBar from "./TopBar.vue";
import TracePanel from "./TracePanel.vue";
import UsagePanel from "./UsagePanel.vue";
import type { TraceItem, TraceTurn, TurnHistoryItem } from "../viewModels";
import type { CallBlock, QuestionBlock, ToolBlock, ToolState, Turn, TurnView } from "../lib/turnModel";
import { buildRows } from "../lib/turnModel";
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
  isAgentPermission,
} from "../lib/permission";
import type { AgentPermission } from "../lib/permission";
import { isAskUserToolStart } from "../lib/question";
import { streamAgent } from "../lib/sseClient";
import { EMPTY_COMPACTION_TALLY, formatContext, formatCost, formatCount, tallyCompaction } from "../lib/usage";
import type { CompactionTally } from "../lib/usage";
import { fetchMessages, fetchSessionState, fetchSessions, isHistoryGone } from "../lib/sessions";
import type { HistoryMessage, MessagesSnapshot, SessionEntry, SessionStateSnapshot } from "../lib/sessions";
import { workspaceName, workspaceTitle } from "../lib/sessions";
import { fetchFsBrowse } from "../lib/fsBrowse";
import type { FsEntry } from "../lib/fsBrowse";
import type { AgentEvent, AgentInfo, AgentMode, QuestionData, SessionStats } from "../types";

type Phase = "idle" | "streaming" | "done" | "error" | "cancelled";

/* 回合 / 块 / 渲染行的类型与 buildRows / chainItems 都在 lib/turnModel.ts：
   Timeline 也要用同一份，放父组件里会逼展示组件反向依赖它。 */

const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/+$/, "");
const CANCELLED_RESET_MS = 900;
/** 通话计时的刷新间隔：半秒足够，且不会让 DOM 每秒抖两次。 */
const CLOCK_TICK_MS = 500;
/* 输入框高度（120px 首屏 / 80px 底部坞）与 autoSize 都归 Composer.vue：
   两处输入共用同一个组件，行高与下限只在那里写一次。 */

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

/**
 * 右侧面板的四个 tab：轨迹 / 子智能体 / 用量 / 通话 —— 四个都是真实存在的组件，
 * 顶栏不再放它们的入口（M2 瘦身），Alt+1..4 切 tab。
 */
type PanelTab = "trace" | "agents" | "usage" | "call";
const PANEL_TAB_KEYS: PanelTab[] = ["trace", "agents", "usage", "call"];
const PANEL_TAB_LABELS: Record<PanelTab, string> = {
  trace: "轨迹",
  agents: "子智能体",
  usage: "用量",
  call: "通话",
};
/** 主区只有一个视图：回合时间线（对话）；轨迹/子智能体/用量/通话都在右侧面板。 */

const phase = ref<Phase>("idle");
const sessionId = ref<string | null>(null);
/** 本会话的工作模式：切换模式必须新会话（后端对同会话换 mode 返回 409）。 */
const mode = ref<AgentMode>(DEFAULT_AGENT_MODE);
/**
 * 工作目录（契约 v1.8.6）：null = 后端默认的仓库根（发送时整个字段都不写）。
 * 会话建立后它和 mode / permission 一样固定 —— 换目录必须开新会话（后端 409）。
 */
const workspace = ref<string | null>(null);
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
/** 左侧栏折叠态（Ctrl+B 切）：默认展开。 */
const sideCollapsed = ref(false);
/** <1024px 时左栏折叠进 Drawer。 */
const navOpen = ref(false);
/** 用量面板回报的 /stats 真值：状态条与左栏进度条同读这一份，不重复请求。 */
const stats = ref<SessionStats | null>(null);
const scrollerRef = ref<HTMLElement | null>(null);
/** 右侧面板：默认收起；收起时四个 tab 的内容仍挂载（v-show），只是容器不显示。 */
const panelOpen = ref(false);
const panelTab = ref<PanelTab>("trace");
/** 子智能体接口失败（只在列表为空时摆出来，有数据就静默保留）。 */
const agentsError = ref("");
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

/* ── 工作目录的目录浏览器（GET /fs/browse，服务端目录选择）────────────────────── */
const browseOpen = ref(false);
/** 正在浏览的目录（"" = 根列表：Windows 盘符 / POSIX `/`，此时不能"选定当前目录"）。 */
const browseCurrent = ref("");
const browseParent = ref<string | null>(null);
const browseEntries = ref<FsEntry[]>([]);
const browseLoading = ref(false);
const browseError = ref("");
let browseToken = 0;

async function loadBrowse(path: string): Promise<void> {
  const token = ++browseToken;
  browseLoading.value = true;
  browseError.value = "";
  const result = await fetchFsBrowse(path, API_BASE);
  if (token !== browseToken) return;
  browseLoading.value = false;
  if (!result.ok) {
    // 失败保留上一次的列表不动，只把错误摆出来 + 「重试」。
    browseError.value = result.error.message;
    return;
  }
  browseCurrent.value = result.data.path ?? "";
  browseParent.value = result.data.parent;
  browseEntries.value = result.data.entries;
}

/** 打开浏览器：已经选过目录就从那儿开始，没选过就先给根列表（盘符）。 */
function openWorkspacePicker(): void {
  if (workspaceLocked.value) return;
  browseOpen.value = true;
  browseEntries.value = [];
  browseParent.value = null;
  browseCurrent.value = workspace.value ?? "";
  void loadBrowse(workspace.value ?? "");
}

function closeWorkspacePicker(): void {
  browseOpen.value = false;
}

function enterDirectory(path: string): void {
  void loadBrowse(path);
}

function browseUp(): void {
  if (browseParent.value === null) return;
  void loadBrowse(browseParent.value);
}

/** 选定当前目录：workspace 只记绝对路径，chip 文案由 workspaceName 推。 */
function chooseWorkspace(): void {
  if (!browseCurrent.value) return;
  workspace.value = browseCurrent.value;
  browseOpen.value = false;
}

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
    status: turn.status,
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
/** 「+」是真实按钮：点一下给出「暂未实现」的提示，不做点了没反应的假按钮。 */
const plusNotice = ref(false);
function togglePlusNotice(): void {
  plusNotice.value = !plusNotice.value;
}
/** 会话内的只读一行：模式和权限并列，都是本会话的真实值，不新增控件。 */
const sessionScopeText = computed(() => `模式 ${modeLabel.value} · ${permissionLabel.value}`);
/** 会话一开始工作目录就固定（后端对同会话换 workspace 返回 409），chip 从这一刻起只读。 */
const workspaceLocked = computed(() => sessionId.value !== null);
const workspaceLabel = computed(() => (workspace.value === null ? "" : workspaceName(workspace.value)));
const workspaceFullTitle = computed(() => workspaceTitle(workspace.value));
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
/**
 * 右侧面板 tab 的可选项：chat 模式没有工具入口（后端不给子智能体），
 * 所以那一档 tab 如实隐藏 —— 不留一个点了永远空白的页。
 */
const panelTabOptions = computed(() =>
  PANEL_TAB_KEYS.filter((key) => key !== "agents" || hasTools.value).map((key) => ({
    label: key === "agents" && agentsLimit.value > 0 ? `${PANEL_TAB_LABELS[key]} ${agentsRunningLabel.value}/${agentsLimit.value}` : PANEL_TAB_LABELS[key],
    value: key,
  })),
);
/** 面板标题（dialog 的可读名）：跟着当前 tab 走。 */
const panelTitle = computed(() => `右侧面板 · ${PANEL_TAB_LABELS[panelTab.value]}`);
/** 本会话里所有通话块（右侧「通话」tab 的真实数据源：回合里的 call 块）。 */
const calls = computed<CallBlock[]>(() =>
  turns.value.flatMap((turn) => turn.blocks.filter((block): block is CallBlock => block.kind === "call")),
);

function pickPanelTab(value: string | number): void {
  if (PANEL_TAB_KEYS.includes(value as PanelTab)) panelTab.value = value as PanelTab;
}

/** 面板开关（顶栏按钮 / Alt+N 都走这里）：展开并切到指定 tab。 */
function openPanelTab(tab: PanelTab): void {
  if (tab === "agents" && !hasTools.value) return;
  panelTab.value = tab;
  panelOpen.value = true;
}

function togglePanel(): void {
  panelOpen.value = !panelOpen.value;
}

function toggleSide(): void {
  sideCollapsed.value = !sideCollapsed.value;
}

/** 左栏两处实例（宽屏侧栏 / 窄屏抽屉）都要能接住 Ctrl+K 的聚焦。 */
const sideNavRef = ref<InstanceType<typeof SideNav> | null>(null);
const drawerNavRef = ref<InstanceType<typeof SideNav> | null>(null);

/** 输入框已专注时不再重复拦截：Ctrl+K 只在「没有输入框在输入」时才接管。 */
function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

/**
 * Ctrl+K：聚焦会话搜索框。侧栏被折叠先展开；宽屏那一份拿不到焦点（窄屏布局里它被藏了）
 * 就退到抽屉里那一份。
 */
async function focusSessionSearch(): Promise<void> {
  if (sideCollapsed.value) sideCollapsed.value = false;
  await nextTick();
  if (sideNavRef.value?.focusSearch()) return;
  navOpen.value = true;
  await nextTick();
  drawerNavRef.value?.focusSearch();
}

/**
 * 全局快捷键（挂在 window 上，输入框聚焦时也生效）：
 *   Ctrl+K 聚焦会话搜索、Ctrl+B 折叠/展开左侧栏、Alt+1..4 切右侧面板 tab（并自动展开）、
 *   Esc 收起已打开的面板。没有 preventDefault 的按键一律不拦，正常打字不受影响。
 */
function onKeydown(event: KeyboardEvent): void {
  const key = event.key.toLowerCase();
  if (event.ctrlKey && !event.altKey && !event.metaKey && key === "k") {
    // 输入框里已经在打字：不抢（浏览器/编辑器的 Ctrl+K 归它自己）。
    if (isTypingTarget(event.target)) return;
    event.preventDefault();
    void focusSessionSearch();
    return;
  }
  if (event.ctrlKey && !event.altKey && !event.metaKey && key === "b") {
    event.preventDefault();
    toggleSide();
    return;
  }
  if (event.altKey && !event.ctrlKey && !event.metaKey) {
    const slot = ["1", "2", "3", "4"].indexOf(event.key);
    const target = slot >= 0 ? panelTabOptions.value[slot]?.value : undefined;
    if (target) {
      event.preventDefault();
      openPanelTab(target);
    }
    return;
  }
  // Esc 只在面板打开时生效；目录浏览器自己开着时让它先关（Modal 的 @cancel 已经处理）。
  if (event.key === "Escape" && panelOpen.value && !browseOpen.value) panelOpen.value = false;
}
/** 当前会话在 /sessions 里的 active：false=磁盘上有但未恢复（/stats 会 404），null=列表里查不到。 */
const currentSessionActive = computed<boolean | null>(() => {
  const id = sessionId.value;
  if (!id) return null;
  const entry = sessions.value.find((item) => item.session_id === id);
  return entry ? entry.active : null;
});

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
  if (!id) {
    agentsError.value = "";
    return;
  }
  const result = await fetchAgents(API_BASE, id);
  // 后端未就绪或接口缺失时不动已有数据（不打断对话）；失败原因留给「子智能体」tab 的空态摆出来。
  if (sessionId.value !== id) return;
  if (!result.ok) {
    agentsError.value = result.status === null ? "读取子智能体失败：无法连接后端" : `读取子智能体失败（HTTP ${result.status}）`;
    return;
  }
  agentsError.value = "";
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
      // v1.8.6：仓库根是后端默认值 —— 没选目录就不写这个字段（既有 body 断言不受影响）。
      workspace: workspace.value ?? undefined,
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

/**
 * 整轮失败后的「重试这一轮」：把那一轮原来的 prompt 原样再发一次。
 * 走的就是 send 这一条发送路径（同一个输入框、同一份请求体），不另开一条特供的重试接口。
 */
function retryTurn(text: string): void {
  const trimmed = text.trim();
  if (!trimmed || isStreaming.value) return;
  prompt.value = trimmed;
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

/** 左栏点击历史回合：滚动定位到该回合（主区只有对话这一列，不切视图）。 */
function selectTurn(key: string): void {
  activeTurnKey.value = key;
  navOpen.value = false;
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
  // 新会话可以重新挑目录：清掉上一条会话的 workspace，回到后端默认的仓库根。
  workspace.value = null;
  browseOpen.value = false;
  agentsError.value = "";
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
 * 工作目录同理：只认这条会话自己的值，绝不沿用本地残留 ——
 * 否则会出现「界面写着 docs、实际在仓库根」的错配（/state 权威，行兜底）。
 */
function resolveSessionWorkspace(target: string): string | null {
  const entry = sessions.value.find((item) => item.session_id === target);
  return entry ? entry.workspace : null;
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
  // 工作目录也一样：/state 权威，拿不到才回落到这条会话自己的 /sessions 行。
  workspace.value = state?.workspace ?? resolveSessionWorkspace(target);
  agentsError.value = "";
  browseOpen.value = false;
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

onMounted(() => {
  void loadModel();
  void refreshAgents();
  void loadSessions();
  window.addEventListener("keydown", onKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", onKeydown);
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
  <div class="layout" :class="{ 'layout--side-off': sideCollapsed }">
    <aside v-show="!sideCollapsed" class="layout__side" aria-label="左侧栏">
      <SideNav
        ref="sideNavRef"
        :session-id="sessionId"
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
        @new-session="newSession"
        @select-session="switchSession"
        @retry-sessions="loadSessions"
        @renamed="onSessionsRenamed"
        @deleted="onSessionDeleted"
        @pruned="onSessionsPruned"
      />
    </aside>

    <section class="layout__main">
      <!-- 顶栏（瘦身）：状态灯 / 模式·权限只读 Tag / 模型徽标 / 右侧面板开关 / 设置齿轮 / 取消。 -->
      <TopBar
        :phase="phase"
        :status-label="statusLabel"
        :model-label="modelLabel"
        :mode="mode"
        :mode-label="modeLabel"
        :mode-locked="modeLocked"
        :mode-lock-hint="modeLockHint"
        :permission="effectivePermission"
        :permission-label="permissionLabel"
        :permission-lock-hint="permissionLockHint"
        :panel-open="panelOpen"
        :streaming="isStreaming"
        @open-nav="navOpen = true"
        @toggle-panel="togglePanel"
        @cancel="cancel"
      />

      <div ref="scrollerRef" class="layout__scroll" :class="{ 'layout__scroll--centered': isEmpty }">
        <div class="column">
          <div class="pane">
            <!--
              时间线（回合 / 工具步骤计数 / 切换骨架 / 记录已丢失空态）。
              空会话时整块让位给首屏 hero：两者互斥，同一时刻只有一份视图。
            -->
            <Timeline
              v-if="!isEmpty"
              :turns="turnViews"
              :loading="switching"
              :history-missing="historyMissing"
              :session-id="sessionId"
              :mode="mode"
              :api-base="API_BASE"
              :now="clock"
              :streaming="isStreaming"
              @answer-question="answerQuestion"
              @fail-question="failQuestion"
              @retry="retryTurn"
            />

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
              <Composer
                v-model:value="prompt"
                variant="hero"
                :streaming="isStreaming"
                :can-send="canSend"
                :mode="mode"
                :mode-label="modeLabel"
                :permission="effectivePermission"
                :permission-label="permissionLabel"
                :permission-chip-label="permissionChipLabel"
                :permission-locked="permissionLocked"
                :permission-lock-hint="permissionLockHint"
                :model-label="modelLabel"
                :plus-notice="plusNotice"
                :workspace-label="workspaceLabel"
                :workspace-title="workspaceFullTitle"
                :workspace-locked="workspaceLocked"
                placeholder="描述你想要构建的内容，/ 调用指令，@ 文件或对话"
                @send="send"
                @perm-change="changePermission"
                @toggle-plus="togglePlusNotice"
                @open-workspace="openWorkspacePicker"
              />
              <Prompts :items="QUICK_ITEMS" :wrap="true" @item-click="useQuickPrompt" />
            </div>
          </div>
        </div>
      </div>

      <div class="dock" :class="{ 'dock--empty': isEmpty }">
        <div class="dock__card">
          <Alert v-if="phase === 'error' && errorMessage" class="banner" type="error" :message="errorMessage" show-icon />
          <Alert v-if="pendingQuestions.length" class="asking" type="info" :message="askingText" show-icon />

          <!-- 会话态（有回合）才在底部固定坞里放输入框；空会话首屏的那一个在 hero 里。 -->
          <Composer
            v-if="!isEmpty"
            v-model:value="prompt"
            variant="dock"
            :streaming="isStreaming"
            :can-send="canSend"
            :mode="mode"
            :mode-label="modeLabel"
            :permission="effectivePermission"
            :permission-label="permissionLabel"
            :permission-chip-label="permissionChipLabel"
            :permission-locked="permissionLocked"
            :permission-lock-hint="permissionLockHint"
            :model-label="modelLabel"
            :workspace-label="workspaceLabel"
            :workspace-title="workspaceFullTitle"
            :workspace-locked="workspaceLocked"
            placeholder="输入任务，例如：列出当前目录的文件"
            @send="send"
            @perm-change="changePermission"
            @open-workspace="openWorkspacePicker"
          />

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

    <!--
      右侧面板（Codex 式侧列，不是遮罩抽屉）：默认收起，四个 tab 的内容始终挂载（v-show），
      这样隐藏时也不丢状态（子智能体/通话说到底都是本会话的实时数据）。
      Alt+1..4 切 tab 并自动展开，Esc 收起。
    -->
    <aside v-show="panelOpen" class="layout__panel" role="complementary" :aria-label="panelTitle">
      <header class="panel__head">
        <Segmented
          class="paneltabs"
          size="small"
          :value="panelTab"
          :options="panelTabOptions"
          aria-label="右侧面板"
          @change="pickPanelTab"
        />
        <Button class="panel__close" type="text" aria-label="关闭面板" @click="panelOpen = false">
          <template #icon><CloseOutlined /></template>
        </Button>
      </header>

      <div class="panel__body">
        <!-- 轨迹：TracePanel 自己有空态文案（还没回合时），这里不重复造一套。 -->
        <div v-show="panelTab === 'trace'" class="panelpane" data-tab="trace">
          <TracePanel
            :turns="traceTurns"
            :agents="agents"
            :running="agentsRunningLabel"
            :limit="agentsLimit"
            :round-ended="roundEnded"
          />
        </div>

        <!-- 子智能体：面板自己的空态是「还没有子智能体…」，接口失败只在没数据时摆出来 + 重试。 -->
        <div v-if="hasTools" v-show="panelTab === 'agents'" class="panelpane" data-tab="agents">
          <Alert v-if="agentsError && !agents.length" class="panelpane__error" type="warning" :message="agentsError" show-icon>
            <template #action>
              <button type="button" class="panelpane__link" @click="refreshAgents">重试</button>
            </template>
          </Alert>
          <AgentsPanel :agents="agents" :running="agentsRunningLabel" :limit="agentsLimit" :round-ended="roundEnded" />
        </div>

        <!-- 用量：加载 / 空态 / 错误重试都在 UsagePanel 内部（读的是同一份 /stats 真值）。 -->
        <div v-show="panelTab === 'usage'" class="panelpane" data-tab="usage">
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

        <!-- 通话：本会话回合里的 call 块（外呼模式才会有），没有就如实说没有。 -->
        <div v-show="panelTab === 'call'" class="panelpane" data-tab="call">
          <Typography.Text v-if="!calls.length" class="panelpane__empty" type="secondary">
            这次会话还没有通话（外呼模式下发起电话后会出现在这里）
          </Typography.Text>
          <CallPanel
            v-for="block in calls"
            :key="block.key"
            :call="block.call"
            :api-base="API_BASE"
            :now="clock"
          />
        </div>
      </div>
    </aside>

    <!--
      工作目录浏览器（GET /fs/browse）：只列目录，点一行进去，或用「选定当前目录」定下来。
      get-container=false：就地挂在本组件里（不 teleport 到 body），样式与测试都好办。
    -->
    <Modal
      :open="browseOpen"
      title="选择工作目录"
      :footer="null"
      :get-container="false"
      wrap-class-name="browse__wrap"
      @cancel="closeWorkspacePicker"
    >
      <div class="browse">
        <div class="browse__bar">
          <Button class="browse__up" size="small" :disabled="browseParent === null" @click="browseUp">上一级</Button>
          <code class="browse__path" :title="browseCurrent || undefined">
            {{ browseCurrent || "根目录（选一个盘符）" }}
          </code>
        </div>

        <div v-if="browseLoading" class="browse__state">
          <Spin size="small" />
          <Typography.Text type="secondary">读取目录…</Typography.Text>
        </div>
        <Alert v-else-if="browseError" class="browse__error" type="warning" :message="browseError" show-icon>
          <template #action>
            <button type="button" class="browse__retry" @click="loadBrowse(browseCurrent)">重试</button>
          </template>
        </Alert>
        <Typography.Text v-else-if="!browseEntries.length" class="browse__state" type="secondary">
          这个目录下没有子目录
        </Typography.Text>
        <ul v-else class="browse__list">
          <li v-for="entry in browseEntries" :key="entry.path">
            <button
              type="button"
              class="browse__entry"
              :data-path="entry.path"
              :title="entry.path"
              @click="enterDirectory(entry.path)"
            >
              <FolderOutlined class="browse__icon" />
              <span class="browse__name">{{ entry.name }}</span>
            </button>
          </li>
        </ul>

        <div class="browse__foot">
          <Button size="small" @click="closeWorkspacePicker">取消</Button>
          <Button class="browse__choose" size="small" type="primary" :disabled="!browseCurrent" @click="chooseWorkspace">
            选定当前目录
          </Button>
        </div>
      </div>
    </Modal>

    <Drawer class="navdrawer" placement="left" :width="288" :open="navOpen" :body-style="{ padding: 0 }" @close="navOpen = false">
      <SideNav
        ref="drawerNavRef"
        :session-id="sessionId"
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
/* 三段式：左栏 260px（可折叠）+ 主区（顶栏 / 独立滚动的居中对话列 / 底部输入坞 / 状态条）+ 右侧面板列。 */
.layout {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr) auto;
  height: 100vh;
  overflow: hidden;
  background: var(--sa-surface, var(--ant-color-bg-layout));
  color: var(--ant-color-text);
}

/* Ctrl+B：左栏整列收掉（v-show 已经把它藏了，这里再把那 260px 让给主区）。 */
.layout--side-off {
  grid-template-columns: minmax(0, 1fr) auto;
}

.layout__side {
  min-height: 0;
  overflow-y: auto;
  border-right: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--sa-surface, var(--ant-color-bg-layout));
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

/* 右侧面板：贴在主区右边的常驻列（不是遮罩抽屉），默认收起；展开时 380px，滚动在面板内部。 */
.layout__panel {
  display: flex;
  flex-direction: column;
  width: clamp(320px, 30vw, 420px);
  min-height: 0;
  border-left: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
}

.panel__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border-bottom: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
}

.paneltabs {
  min-width: 0;
  max-width: 100%;
}

.panel__close {
  flex: none;
  margin-left: auto;
}

.panel__body {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 0;
  overflow-y: auto;
  padding: var(--ant-padding-sm);
}

.panelpane {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.panelpane__empty,
.panelpane__error {
  margin: 0;
  font-size: var(--ant-font-size-sm);
}

.panelpane__link {
  padding: 0;
  border: none;
  background: transparent;
  color: var(--ant-color-primary);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

/* 目录浏览器：一行路径 + 可滚动的目录列表 + 两个动作按钮。 */
.browse {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

.browse__bar {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.browse__up {
  flex: none;
}

.browse__path {
  min-width: 0;
  overflow: hidden;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.browse__list {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  max-height: 320px;
  margin: 0;
  padding: 0;
  overflow-y: auto;
  list-style: none;
}

.browse__entry {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  width: 100%;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid transparent;
  border-radius: var(--ant-border-radius-sm);
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  text-align: left;
  cursor: pointer;
}

.browse__entry:hover {
  border-color: var(--ant-color-border-secondary);
  background: var(--ant-color-fill-secondary);
}

.browse__icon {
  flex: none;
  color: var(--ant-color-text-tertiary);
}

.browse__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.browse__state {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  font-size: var(--ant-font-size-sm);
}

.browse__error {
  margin: 0;
}

.browse__retry {
  padding: 0;
  border: none;
  background: transparent;
  color: var(--ant-color-primary);
  font: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.browse__foot {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--ant-margin-xs);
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

  /* 窄屏：右侧面板改成贴右边的一列浮层，不挤走主区（左栏这时本来就在抽屉里）。 */
  .layout__panel {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    z-index: var(--ant-z-index-popup-base);
    width: min(360px, 100%);
    box-shadow: var(--ant-box-shadow-secondary);
  }

  .column {
    padding: var(--ant-padding) var(--ant-padding-sm);
  }

  .dock {
    padding: var(--ant-padding-xs) var(--ant-padding-sm) var(--ant-padding-sm);
  }
}
</style>
