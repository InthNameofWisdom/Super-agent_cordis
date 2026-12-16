<script setup lang="ts">
import { computed } from "vue";
import { Tag, Typography } from "ant-design-vue";
import {
  basename,
  callElapsedMs,
  callTail,
  describeCallOutcome,
  formatCallClock,
  voiceAudioUrl,
} from "../lib/call";
import type { CallTurnView, CallView } from "../lib/call";

const props = withDefaults(
  defineProps<{
    call: CallView;
    apiBase?: string;
    /** 通话中的计时靠外部时钟推进（父组件每 500ms 更新一次），结束后不再需要。 */
    now?: number;
  }>(),
  { apiBase: "", now: 0 },
);

const open = computed(() => props.call.endedAt === null);
const tail = computed(() => callTail(props.call.callId));
const elapsed = computed(() => callElapsedMs(props.call, props.now));
const clock = computed(() => formatCallClock(elapsed.value));
const stateLabel = computed(() => (open.value ? "通话中" : "通话已结束"));
const outcomeLabel = computed(() => (props.call.outcome ? describeCallOutcome(props.call.outcome) : ""));
const transcriptName = computed(() => (props.call.transcriptPath ? basename(props.call.transcriptPath) : ""));

function turnAudio(turn: CallTurnView): string | null {
  return voiceAudioUrl(props.apiBase, props.call.callId, turn.audioPath);
}
</script>

<template>
  <section class="call" :data-open="open" :data-call="call.callId">
    <header class="call__head">
      <Tag class="call__state" :data-open="open" :bordered="false">{{ stateLabel }}</Tag>
      <Typography.Text class="call__tail" type="secondary">尾号 {{ tail }}</Typography.Text>
      <Typography.Text class="call__timer">{{ clock }}</Typography.Text>
    </header>

    <ol v-if="call.turns.length" class="call__turns">
      <li v-for="turn in call.turns" :key="turn.key" class="call__turn" :data-role="turn.role">
        <Typography.Text class="call__who" type="secondary">{{ turn.role === "merchant" ? "对方" : "助手" }}</Typography.Text>
        <p class="call__text">{{ turn.text }}</p>
        <audio v-if="turnAudio(turn)" class="call__audio" controls preload="none" :src="turnAudio(turn) ?? undefined"></audio>
      </li>
    </ol>
    <Typography.Text v-else class="call__waiting" type="secondary">等待第一句对话…</Typography.Text>

    <footer v-if="!open" class="call__result">
      <Tag class="call__outcome" :bordered="false">{{ outcomeLabel }}</Tag>
      <span class="call__duration">时长 {{ clock }}</span>
      <span v-if="transcriptName" class="call__transcript">录音文本 {{ transcriptName }}</span>
    </footer>
  </section>
</template>

<style scoped>
.call {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.call__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.call__state {
  margin: 0;
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

.call__state[data-open="true"] {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.call__tail,
.call__timer {
  font-size: var(--ant-font-size-sm);
  font-family: var(--ant-font-family-code, monospace);
}

.call__timer {
  margin-left: auto;
}

.call__turns {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.call__turn {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  max-width: 76%;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius-lg);
  background: var(--ant-color-fill-quaternary);
}

.call__turn[data-role="assistant"] {
  align-self: flex-start;
}

/* 对方（商家）在右侧：位置 + 标签双保险，不靠颜色区分主体。 */
.call__turn[data-role="merchant"] {
  align-self: flex-end;
  border-color: var(--ant-color-primary-border);
  background: var(--ant-color-primary-bg);
  text-align: right;
}

.call__who {
  font-size: var(--ant-font-size-sm);
}

.call__text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.call__audio {
  width: 100%;
  max-width: 260px;
}

.call__turn[data-role="merchant"] .call__audio {
  margin-left: auto;
}

.call__waiting {
  font-size: var(--ant-font-size-sm);
}

.call__result {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.call__outcome {
  margin: 0;
  color: var(--ant-color-text);
  background: var(--ant-color-fill-secondary);
}

.call__transcript {
  margin-left: auto;
  font-family: var(--ant-font-family-code, monospace);
}
</style>
