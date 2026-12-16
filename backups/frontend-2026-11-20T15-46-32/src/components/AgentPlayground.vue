<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import AgentsPanel from "./AgentsPanel.vue";
import QuestionCard from "./QuestionCard.vue";
import UsagePanel from "./UsagePanel.vue";
import { summarizeAgents, upsertAgent } from "../lib/agents";
import { fetchAgents } from "../lib/agentsApi";
import { isAskUserToolStart } from "../lib/question";
import type { QuestionOutcome } from "../lib/question";
import { streamAgent } from "../lib/sseClient";
import { EMPTY_COMPACTION_TALLY, tallyCompaction } from "../lib/usage";
import type { CompactionTally } from "../lib/usage";
import type { AgentEvent, AgentInfo, QuestionData } from "../types";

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
type Block = TextBlock | ReasoningBlock | ToolBlock | ErrorBlock | QuestionBlock;

interface Turn {
  key: string;
  prompt: string;
  blocks: Block[];
  /** done/error/abort 之后置 true：未回答的提问据此标成"本轮已结束，未回答"。 */
  ended: boolean;
}

const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/+$/, "");
const CANCELLED_RESET_MS = 900;

const phase = ref<Phase>("idle");
const sessionId = ref<string | null>(null);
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

let sequence = 0;
let runToken = 0;
let activeController: AbortController | null = null;
let resetTimer: ReturnType<typeof setTimeout> | null = null;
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

function formatArgs(args: Record<string, unknown>): string {
  try {
    const json = JSON.stringify(args);
    if (!json || json === "{}") return "—";
    return json.length > 160 ? `${json.slice(0, 160)}…` : json;
  } catch {
    return "—";
  }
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
  const turn = reactive<Turn>({ key: nextKey(), prompt: text, blocks: [], ended: false });
  turns.value.push(turn);
  overriddenToolIds.clear();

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
    });

    let outcome: Awaited<ReturnType<typeof iterator.next>>["value"] | null = null;
    for (;;) {
      const step = await iterator.next();
      if (step.done) {
        outcome = step.value;
        break;
      }
      applyEvent(turn, step.value);
    }

    if (token !== runToken) return;
    if (outcome.sessionId) sessionId.value = outcome.sessionId;

    if (outcome.status === "done") {
      phase.value = "done";
    } else if (outcome.status === "aborted") {
      settleCancelled();
    } else {
      phase.value = "error";
      if (!errorMessage.value) errorMessage.value = outcome.message;
    }
    statsTick.value += 1;
  } catch (cause) {
    if (token !== runToken) return;
    phase.value = "error";
    errorMessage.value = `未预期的错误：${describeError(cause)}`;
    statsTick.value += 1;
  } finally {
    // 回合结束（done/error/aborted/异常）后，任何仍未回答的提问都要显示"本轮已结束，未回答"并禁用。
    turn.ended = true;
    if (token === runToken) {
      compactionPhase.value = null;
      // 仍 running 的子智能体在本端标成"未知结果"，随后用快照接口对齐后端真值。
      roundEnded.value = true;
      void refreshAgents();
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

onMounted(() => {
  void loadModel();
  void refreshAgents();
});

onBeforeUnmount(() => {
  clearResetTimer();
  activeController?.abort();
  activeController = null;
});
</script>

<template>
  <section class="playground">
    <form class="composer" @submit.prevent="send">
      <textarea
        v-model="prompt"
        :disabled="isStreaming"
        rows="3"
        placeholder="输入任务，例如：列出当前目录的文件"
        @keydown.enter.exact.prevent="send"
      ></textarea>
      <div v-if="isStreaming" class="steer">
        <input
          v-model="steerText"
          class="steer__input"
          placeholder="边跑边插话：补充要求会进队列，模型在当前回合的工具调用之后立刻照做"
          @keydown.enter.exact.prevent="steer"
        />
        <button type="button" :disabled="!steerText.trim() || steerBusy" @click="steer">插话</button>
      </div>
      <p v-if="steerError" class="steer__error">{{ steerError }}</p>
      <div v-if="queued.length" class="queue">
        <span class="queue__label">插话队列 · {{ queued.length }}</span>
        <span v-for="(item, index) in queued" :key="index" class="queue__chip">{{ item }}</span>
        <button v-if="!isStreaming" type="button" class="queue__send" @click="resendQueued">
          作为新回合发送
        </button>
      </div>
      <p v-if="!isStreaming && queued.length" class="queue__warn">
        本轮已结束，但上面 {{ queued.length }} 条插话没有被执行（SDK 在回合结束时就丢弃了它们）。用「作为新回合发送」补发。
      </p>

      <div class="composer__bar">
        <span class="pill" :data-phase="phase">{{ statusLabel }}</span>
        <span v-if="modelLabel" class="model">{{ modelLabel }}</span>
        <span v-if="sessionId" class="session">session: {{ sessionId }}</span>
        <span class="spacer"></span>
        <button type="submit" :disabled="!canSend">发送</button>
        <button type="button" class="danger" :disabled="!isStreaming" @click="cancel">取消</button>
      </div>
    </form>

    <p v-if="phase === 'error' && errorMessage" class="banner">{{ errorMessage }}</p>

    <p v-if="pendingQuestions.length" class="asking">
      AI 正在等你回答 · {{ pendingQuestions.length }} 个提问（回合仍在流式接收中，回答后它会继续这一回合）
    </p>

    <UsagePanel
      :session-id="sessionId"
      :streaming="isStreaming"
      :compaction-phase="compactionPhase"
      :tally="compactionTally"
      :refresh-tick="statsTick"
      :api-base="API_BASE"
    />

    <AgentsPanel
      :agents="agents"
      :running="agentsRunningLabel"
      :limit="agentsLimit"
      :round-ended="roundEnded"
    />

    <ol v-if="turns.length" class="turns">
      <li v-for="turn in turns" :key="turn.key" class="turn">
        <p class="turn__prompt">{{ turn.prompt }}</p>

        <div v-for="block in turn.blocks" :key="block.key" class="block">
          <pre v-if="block.kind === 'text'" class="text">{{ block.text }}</pre>
          <pre v-else-if="block.kind === 'reasoning'" class="reasoning">{{ block.text }}</pre>
          <div v-else-if="block.kind === 'tool'" class="tool" :data-state="block.state">
            <div class="tool__head">
              <span class="tool__name">{{ block.name }}</span>
              <span class="tool__state" :data-state="block.state">{{ block.state }}</span>
            </div>
            <p class="tool__args">{{ formatArgs(block.args) }}</p>
            <pre v-if="block.preview" class="tool__preview">{{ block.preview }}</pre>
          </div>
          <QuestionCard
            v-else-if="block.kind === 'question'"
            :question="block.question"
            :session-id="sessionId"
            :api-base="API_BASE"
            :outcome="block.outcome"
            :detail="block.detail"
            :turn-ended="turn.ended"
            @answered="answerQuestion(block, $event)"
            @failed="failQuestion(block, $event)"
          />
          <p v-else class="block__error">[{{ block.code }}] {{ block.message }}</p>
        </div>

        <p v-if="!turn.blocks.length && isStreaming" class="waiting">等待首包…</p>
      </li>
    </ol>
    <p v-else class="empty">还没有回合。输入任务开始。</p>
  </section>
</template>

<style scoped>
.playground {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.composer {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.composer__bar {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  color: var(--muted);
}

.spacer {
  flex: 1;
}

.steer {
  display: flex;
  gap: 8px;
  align-items: center;
}

.steer__input {
  flex: 1;
  background: var(--panel);
  border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
  border-radius: 8px;
  color: inherit;
  padding: 7px 10px;
  font: inherit;
  font-size: 13px;
}

.steer__error {
  margin: 0;
  color: var(--err);
  font-size: 12px;
}

.queue {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  font-size: 12px;
}

.queue__label {
  color: var(--accent);
}

.queue__send {
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
}

.queue__warn {
  margin: 0;
  color: var(--warn);
  font-size: 12px;
}

.queue__chip {
  border: 1px dashed color-mix(in srgb, var(--accent) 45%, var(--line));
  border-radius: 999px;
  padding: 2px 9px;
  color: var(--muted);
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.session {
  font-family: ui-monospace, Consolas, monospace;
}

.model {
  font-family: ui-monospace, Consolas, monospace;
  color: var(--accent);
}

.pill {
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 2px 10px;
  color: var(--muted);
}

.pill[data-phase="streaming"] {
  color: var(--accent);
  border-color: color-mix(in srgb, var(--accent) 50%, var(--line));
}

.pill[data-phase="done"] {
  color: var(--ok);
}

.pill[data-phase="error"] {
  color: var(--err);
}

.pill[data-phase="cancelled"] {
  color: var(--warn);
}

button.danger:not(:disabled) {
  color: var(--err);
  border-color: color-mix(in srgb, var(--err) 40%, var(--line));
}

.banner {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--err) 45%, var(--line));
  border-radius: 10px;
  background: color-mix(in srgb, var(--err) 12%, transparent);
  color: var(--err);
  font-size: 13px;
}

.asking {
  margin: 0;
  padding: 10px 12px;
  border: 2px solid color-mix(in srgb, var(--accent) 55%, var(--line));
  border-radius: 10px;
  background: color-mix(in srgb, var(--accent) 12%, transparent);
  color: var(--accent);
  font-size: 13px;
  font-weight: 600;
}

.turns {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 22px;
}

.turn {
  border-left: 2px solid var(--line);
  padding-left: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.turn__prompt {
  margin: 0;
  font-weight: 600;
  color: var(--accent);
  white-space: pre-wrap;
}

.block {
  display: flex;
  flex-direction: column;
}

.text,
.reasoning,
.tool__preview {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
}

.reasoning {
  color: var(--muted);
  font-style: italic;
  font-size: 13px;
}

.tool {
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--panel);
  padding: 8px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tool[data-state="error"] {
  border-color: color-mix(in srgb, var(--err) 50%, var(--line));
}

.tool__head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.tool__name {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 13px;
}

.tool__state {
  font-size: 11px;
  border-radius: 999px;
  padding: 1px 8px;
  border: 1px solid var(--line);
  color: var(--muted);
}

.tool__state[data-state="running"] {
  color: var(--warn);
}

.tool__state[data-state="done"] {
  color: var(--ok);
}

.tool__state[data-state="error"] {
  color: var(--err);
}

.tool__args,
.tool__preview {
  margin: 0;
  font-size: 12px;
  color: var(--muted);
  white-space: pre-wrap;
  word-break: break-word;
}

.block__error {
  margin: 0;
  color: var(--err);
  font-size: 13px;
}

.waiting,
.empty {
  margin: 0;
  color: var(--muted);
  font-size: 13px;
}
</style>
