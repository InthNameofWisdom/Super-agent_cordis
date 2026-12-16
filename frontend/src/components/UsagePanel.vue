<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { Alert, Button, Card, Progress, Statistic, Switch, Tag, Typography } from "ant-design-vue";
import { ReloadOutlined, CompressOutlined } from "@ant-design/icons-vue";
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
    /** 当前会话在 GET /sessions 里的 active：true=在内存、false=只在磁盘（未恢复）、null=列表里没有。 */
    sessionActive?: boolean | null;
  }>(),
  { sessionId: null, streaming: false, compactionPhase: null, refreshTick: 0, apiBase: "", sessionActive: null },
);

/** 面板是 /stats 的唯一读取者：把真值同时交给状态条与左栏，避免第二次请求、两份口径。 */
const emit = defineEmits<{ "update:stats": [value: SessionStats | null] }>();

const stats = ref<SessionStats | null>(null);
const loadError = ref("");
const loadErrorStatus = ref<number | null>(null);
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
  return `cache read ${formatCount(tokens.cache_read)} · cache write ${formatCount(tokens.cache_write)}`;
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
const percentLine = computed(() => (stats.value ? formatPercent(stats.value.context.percent) : ""));
const autoLabel = computed(() => (autoEnabled.value ? "已开启" : "已关闭"));
/** 404 分两种：磁盘上还在（只是没恢复）说人话用 info，两边都没有才是真的不存在（warning）。 */
const loadFailure = computed<{ type: "error" | "info" | "warning"; message: string }>(() => {
  if (loadErrorStatus.value === 404) {
    if (props.sessionActive === false) return { type: "info", message: "该会话尚未恢复，发一条消息即可续聊" };
    return { type: "warning", message: loadError.value };
  }
  return { type: "error", message: loadError.value };
});

async function load(): Promise<void> {
  const id = props.sessionId;
  if (!id) {
    stats.value = null;
    loadError.value = "";
    loadErrorStatus.value = null;
    loading.value = false;
    emit("update:stats", null);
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
    loadErrorStatus.value = null;
    emit("update:stats", result.data);
    return;
  }
  loadError.value = result.error.message;
  loadErrorStatus.value = result.error.status;
  emit("update:stats", null);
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
  <Card class="usage" size="small" aria-label="用量面板">
    <template #title>
      <div class="usage__head">
        <Typography.Text class="usage__title" strong>用量与上下文</Typography.Text>
        <Tag v-if="compacting" class="usage__badge" data-tone="busy" :bordered="false">压缩中…</Tag>
        <Tag v-else-if="loading" class="usage__badge" data-tone="muted" :bordered="false">刷新中</Tag>
        <Typography.Text v-if="tallyText" class="usage__tally" :data-tone="tallyTone" type="secondary">
          {{ tallyText }}
        </Typography.Text>
        <Button class="usage__ghost" type="text" size="small" :disabled="!sessionId || loading" @click="reload">
          <template #icon><ReloadOutlined /></template>
          刷新
        </Button>
      </div>
    </template>

    <Typography.Text v-if="!sessionId" class="usage__empty" type="secondary">
      还没有会话（先发一条消息）
    </Typography.Text>

    <Alert
      v-else-if="loadError"
      class="usage__error"
      :type="loadFailure.type"
      :message="loadFailure.message"
      show-icon
    />

    <Typography.Text v-else-if="!stats" class="usage__empty" type="secondary">读取用量中…</Typography.Text>

    <div v-else class="usage__body">
      <div class="usage__grid">
        <div class="usage__cell usage__cell--wide">
          <Typography.Text class="usage__label" type="secondary">上下文占用</Typography.Text>
          <Typography.Text class="usage__value" strong>{{ formatContext(stats.context) }}</Typography.Text>
          <Progress :percent="barPercent" :show-info="false" size="small" />
        </div>

        <div class="usage__cell">
          <Statistic title="tokens 总量" :value="stats.tokens.total" />
          <Typography.Text class="usage__sub" type="secondary">{{ tokensLine }}</Typography.Text>
          <Typography.Text class="usage__sub" type="secondary">{{ tokensSub }}</Typography.Text>
        </div>

        <div class="usage__cell">
          <Statistic title="messages" :value="stats.messages.total" />
          <Typography.Text class="usage__sub" type="secondary">{{ messagesLine }}</Typography.Text>
        </div>

        <div class="usage__cell">
          <Statistic title="tools 调用" :value="stats.tools.calls" />
          <Typography.Text class="usage__sub" type="secondary">{{ toolsLine }}</Typography.Text>
          <Typography.Text class="usage__sub" type="secondary">cost {{ formatCost(stats.cost) }}</Typography.Text>
        </div>

        <div class="usage__cell">
          <Typography.Text class="usage__label" type="secondary">自动压缩</Typography.Text>
          <div class="usage__switch">
            <Switch :checked="autoEnabled" :disabled="!canToggleAuto" size="small" @change="toggleAuto" />
            <Typography.Text class="usage__sub" type="secondary">{{ autoLabel }}</Typography.Text>
          </div>
          <Typography.Text v-if="autoBusy" class="usage__sub" type="secondary">提交中…</Typography.Text>
        </div>
      </div>

      <div class="usage__actions">
        <Button type="default" :disabled="!canCompact" :loading="compacting" @click="compact">
          <template #icon><CompressOutlined /></template>
          {{ compacting ? "压缩中…" : "压缩上下文" }}
        </Button>
        <Typography.Text v-if="!sessionId" class="usage__hint" type="secondary">还没有会话</Typography.Text>
        <Typography.Text v-else-if="streaming" class="usage__hint" type="secondary">
          回合进行中，结束后可压缩
        </Typography.Text>
        <Typography.Text v-else class="usage__hint" type="secondary">percent {{ percentLine }}</Typography.Text>
      </div>

      <Alert
        v-if="compactNote"
        class="usage__note"
        :data-tone="compactNote.tone"
        :type="compactNote.tone === 'ok' ? 'success' : compactNote.tone === 'warn' ? 'warning' : 'error'"
        :message="compactNote.title"
        :description="compactNote.detail"
        show-icon
      />
      <Alert v-if="autoError" class="usage__note" data-tone="err" type="error" :message="autoError" show-icon />
    </div>
  </Card>
</template>

<style scoped>
.usage {
  border-color: var(--ant-color-border-secondary);
}

.usage__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.usage__title {
  font-size: var(--ant-font-size-sm);
}

.usage__badge {
  margin: 0;
  color: var(--ant-color-primary);
}

.usage__badge[data-tone="muted"] {
  color: var(--ant-color-text-tertiary);
}

.usage__tally {
  font-size: var(--ant-font-size-sm);
}

.usage__tally[data-tone="warn"] {
  color: var(--ant-color-warning);
}

.usage__ghost {
  margin-left: auto;
}

.usage__empty,
.usage__hint {
  font-size: var(--ant-font-size-sm);
}

.usage__body {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

.usage__grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 10rem), 1fr));
  gap: var(--ant-margin-sm);
}

.usage__cell {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-fill-quaternary);
}

.usage__cell--wide {
  grid-column: 1 / -1;
}

.usage__label,
.usage__sub {
  font-size: var(--ant-font-size-sm);
}

.usage__value {
  font-size: var(--ant-font-size-lg);
}

.usage__switch {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.usage__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-sm);
}

.usage__note {
  margin: 0;
}
</style>
