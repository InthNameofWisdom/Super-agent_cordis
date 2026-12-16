<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { fetchStats, requestCompact, setAutoCompaction } from "../lib/usageApi";
import {
  contextBarPercent,
  describeCompactResult,
  describeCompactionTally,
  formatContext,
  formatCost,
  formatCount,
  formatPercent,
} from "../lib/usage";
import type { CompactionTally, PanelFeedback } from "../lib/usage";
import type { SessionStats } from "../types";

const props = withDefaults(
  defineProps<{
    sessionId?: string | null;
    streaming?: boolean;
    compactionPhase?: "start" | "end" | null;
    refreshTick?: number;
    apiBase?: string;
    tally: CompactionTally;
  }>(),
  { sessionId: null, streaming: false, compactionPhase: null, refreshTick: 0, apiBase: "" },
);

const stats = ref<SessionStats | null>(null);
const loadError = ref("");
const loading = ref(false);
const compactBusy = ref(false);
const compactNote = ref<PanelFeedback | null>(null);
const autoBusy = ref(false);
const autoError = ref("");
const autoEnabled = ref(true);
let loadToken = 0;

const compacting = computed(() => compactBusy.value || props.compactionPhase === "start");
const tallyText = computed(() => describeCompactionTally(props.tally));
const tallyTone = computed(() => (props.tally.lastReason !== null ? "warn" : "muted"));
const canCompact = computed(() => Boolean(props.sessionId) && !props.streaming && !compactBusy.value);
const canToggleAuto = computed(() => Boolean(props.sessionId) && !props.streaming && !autoBusy.value);
const barPercent = computed(() => (stats.value ? contextBarPercent(stats.value.context) : 0));
const tokensLine = computed(() => {
  const tokens = stats.value?.tokens;
  if (!tokens) return "";
  return `in ${formatCount(tokens.input)} · out ${formatCount(tokens.output)}`;
});
const tokensSub = computed(() => {
  const tokens = stats.value?.tokens;
  if (!tokens) return "";
  return `cache read ${formatCount(tokens.cache_read)} · total ${formatCount(tokens.total)}`;
});
const messagesLine = computed(() => {
  const messages = stats.value?.messages;
  if (!messages) return "";
  return `user ${formatCount(messages.user)} · assistant ${formatCount(messages.assistant)}`;
});
const toolsLine = computed(() => {
  const tools = stats.value?.tools;
  if (!tools) return "";
  return `calls ${formatCount(tools.calls)} · results ${formatCount(tools.results)}`;
});

async function load(): Promise<void> {
  const id = props.sessionId;
  if (!id) {
    stats.value = null;
    loadError.value = "";
    loading.value = false;
    return;
  }
  const token = ++loadToken;
  loading.value = true;
  const result = await fetchStats(props.apiBase, id);
  if (token !== loadToken) return;
  loading.value = false;
  if (result.ok) {
    stats.value = result.data;
    autoEnabled.value = result.data.auto_compaction;
    loadError.value = "";
    return;
  }
  loadError.value = result.error.message;
}

function reload(): void {
  void load();
}

async function compact(): Promise<void> {
  const id = props.sessionId;
  if (!id || compactBusy.value) return;
  compactBusy.value = true;
  compactNote.value = null;
  const result = await requestCompact(props.apiBase, id);
  compactBusy.value = false;
  if (!result.ok) {
    compactNote.value = { tone: "err", title: "压缩失败", detail: result.error.message };
    return;
  }
  compactNote.value = describeCompactResult(result.data);
  void load();
}

async function toggleAuto(): Promise<void> {
  const id = props.sessionId;
  if (!id || autoBusy.value) return;
  const next = !autoEnabled.value;
  const previous = autoEnabled.value;
  autoEnabled.value = next;
  autoBusy.value = true;
  autoError.value = "";
  const result = await setAutoCompaction(props.apiBase, id, next);
  autoBusy.value = false;
  if (!result.ok) {
    autoEnabled.value = previous;
    autoError.value = result.error.message;
    return;
  }
  autoEnabled.value = result.data.auto_compaction;
}

watch(
  () => props.sessionId,
  () => {
    compactNote.value = null;
    autoError.value = "";
    loadToken += 1;
    void load();
  },
);

watch(
  () => props.refreshTick,
  () => void load(),
);

onMounted(() => void load());
</script>

<template>
  <section class="usage" aria-label="用量面板">
    <header class="usage__head">
      <h2 class="usage__title">用量与上下文</h2>
      <span v-if="compacting" class="usage__badge">压缩中…</span>
      <span v-else-if="loading" class="usage__badge usage__badge--muted">刷新中</span>
      <span v-if="tallyText" class="usage__tally" :data-tone="tallyTone">{{ tallyText }}</span>
      <span class="usage__spacer"></span>
      <button type="button" class="usage__ghost" :disabled="!sessionId || loading" @click="reload">刷新</button>
    </header>

    <p v-if="!sessionId" class="usage__empty">还没有会话（先发一条消息）</p>

    <p v-else-if="loadError" class="usage__error">{{ loadError }}</p>

    <p v-else-if="!stats" class="usage__empty">读取用量中…</p>

    <dl v-else class="usage__grid">
      <div class="usage__cell usage__cell--wide">
        <dt>上下文占用</dt>
        <dd>{{ formatContext(stats.context) }}</dd>
        <div class="usage__bar" :data-percent="barPercent">
          <span class="usage__barFill" :style="{ width: barPercent + '%' }"></span>
        </div>
      </div>
      <div class="usage__cell">
        <dt>tokens</dt>
        <dd>{{ tokensLine }}</dd>
        <dd class="usage__sub">{{ tokensSub }}</dd>
      </div>
      <div class="usage__cell">
        <dt>messages</dt>
        <dd>{{ messagesLine }}</dd>
        <dd class="usage__sub">total {{ formatCount(stats.messages.total) }}</dd>
      </div>
      <div class="usage__cell">
        <dt>tools</dt>
        <dd>{{ toolsLine }}</dd>
        <dd class="usage__sub">cost {{ formatCost(stats.cost) }}</dd>
      </div>
      <div class="usage__cell">
        <dt>自动压缩</dt>
        <dd class="usage__switch">
          <input
            type="checkbox"
            :checked="autoEnabled"
            :disabled="!canToggleAuto"
            aria-label="自动压缩"
            @change="toggleAuto"
          />
          <span>{{ autoEnabled ? "已开启" : "已关闭" }}</span>
        </dd>
        <dd v-if="autoBusy" class="usage__sub">提交中…</dd>
      </div>
    </dl>

    <div class="usage__actions">
      <button type="button" :disabled="!canCompact" @click="compact">
        {{ compacting ? "压缩中…" : "压缩上下文" }}
      </button>
      <span v-if="!sessionId" class="usage__hint">还没有会话</span>
      <span v-else-if="streaming" class="usage__hint">回合进行中，结束后可压缩</span>
    </div>

    <p v-if="compactNote" class="usage__note" :data-tone="compactNote.tone">
      <strong>{{ compactNote.title }}</strong>
      <span v-if="compactNote.detail">{{ compactNote.detail }}</span>
    </p>
    <p v-if="autoError" class="usage__note" data-tone="err">{{ autoError }}</p>
    <p v-if="stats" class="usage__foot">percent {{ formatPercent(stats.context.percent) }}</p>
  </section>
</template>

<style scoped>
.usage {
  border: 1px solid var(--line);
  border-radius: 12px;
  background: var(--panel);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
}

.usage__head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.usage__title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.3px;
  color: var(--text);
}

.usage__spacer {
  flex: 1;
}

.usage__badge {
  border-radius: 999px;
  padding: 1px 9px;
  font-size: 11px;
  color: var(--warn);
  border: 1px solid color-mix(in srgb, var(--warn) 45%, var(--line));
}

.usage__badge--muted {
  color: var(--muted);
  border-color: var(--line);
}

.usage__tally {
  font-size: 11px;
  color: var(--muted);
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.usage__tally[data-tone="warn"] {
  color: var(--warn);
}

.usage__ghost {
  padding: 2px 10px;
  font-size: 12px;
  border-radius: 999px;
}

.usage__grid {
  margin: 0;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 10px;
}

.usage__cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.usage__cell--wide {
  grid-column: span 2;
}

.usage__cell dt {
  color: var(--muted);
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
}

.usage__cell dd {
  margin: 0;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 12px;
}

.usage__sub {
  color: var(--muted);
}

.usage__switch {
  display: flex;
  align-items: center;
  gap: 6px;
}

.usage__switch input {
  accent-color: var(--accent);
}

.usage__bar {
  height: 6px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--line) 80%, transparent);
  overflow: hidden;
  margin-top: 4px;
}

.usage__barFill {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent), var(--ok));
  transition: width 240ms ease;
}

.usage__actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.usage__hint,
.usage__foot {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}

.usage__empty {
  margin: 0;
  color: var(--muted);
}

.usage__error {
  margin: 0;
  color: var(--err);
}

.usage__note {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}

.usage__note[data-tone="ok"] {
  color: var(--ok);
}

.usage__note[data-tone="warn"] {
  color: var(--warn);
}

.usage__note[data-tone="err"] {
  color: var(--err);
}
</style>
