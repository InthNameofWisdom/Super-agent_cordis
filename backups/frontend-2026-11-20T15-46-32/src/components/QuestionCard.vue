<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  QUESTION_TURN_ENDED_NOTE,
  buildAnswerPayload,
  describeAnswerSummary,
  describeQuestionStatus,
  hasAnswer,
  submitAnswer,
} from "../lib/question";
import type { AnswerSelection, QuestionOutcome } from "../lib/question";
import type { QuestionData } from "../types";

const props = withDefaults(
  defineProps<{
    question: QuestionData;
    sessionId: string | null;
    apiBase?: string;
    outcome?: QuestionOutcome;
    detail?: string;
    turnEnded?: boolean;
  }>(),
  { apiBase: "", outcome: "pending", detail: "", turnEnded: false },
);

const emit = defineEmits<{
  answered: [detail: string];
  failed: [detail: string];
}>();

const selected = ref<string[]>([]);
const custom = ref("");
const submitting = ref(false);

const interactive = computed(
  () => !props.turnEnded && (props.outcome === "pending" || props.outcome === "failed"),
);
const selection = computed<AnswerSelection>(() => ({ labels: selected.value, custom: custom.value }));
const canSubmit = computed(() => interactive.value && !submitting.value && hasAnswer(selection.value));
const status = computed(() => describeQuestionStatus(props.outcome, props.detail, props.turnEnded));
const modeHint = computed(() => {
  const many = props.question.multi_select ? "多选" : "单选";
  return props.question.allow_custom ? `${many}，也可以直接输入` : many;
});
const selectedSummary = computed(() => {
  if (selected.value.length === 0) return "";
  return `已选：${selected.value.join("、")}`;
});

watch(custom, (value) => {
  if (!interactive.value) return;
  if (!props.question.multi_select && value.trim().length > 0 && selected.value.length > 0) selected.value = [];
});

function isSelected(label: string): boolean {
  return selected.value.includes(label);
}

function pick(label: string): void {
  if (!interactive.value) return;
  if (props.question.multi_select) {
    selected.value = isSelected(label)
      ? selected.value.filter((item) => item !== label)
      : [...selected.value, label];
    return;
  }
  selected.value = [label];
  custom.value = "";
}

async function submit(): Promise<void> {
  if (!interactive.value || submitting.value) return;
  const payload = buildAnswerPayload(props.question.question_id, selection.value);
  if (!payload) return;
  const sessionId = props.sessionId;
  if (!sessionId) {
    emit("failed", "提交回答失败：还没有会话 ID，无法定位后端会话");
    return;
  }
  submitting.value = true;
  const result = await submitAnswer({
    sessionId,
    payload,
    apiBase: props.apiBase,
    fetchImpl: fetch,
  });
  submitting.value = false;
  if (result.ok) emit("answered", describeAnswerSummary(payload));
  else emit("failed", result.message);
}
</script>

<template>
  <section class="ask" :data-tone="status.tone">
    <header class="ask__head">
      <span class="ask__badge">{{ status.label }}</span>
      <span v-if="question.header" class="ask__header">{{ question.header }}</span>
      <span class="ask__hint">{{ modeHint }}</span>
    </header>

    <p class="ask__question">{{ question.question }}</p>

    <div v-if="question.options.length" class="ask__options">
      <button
        v-for="option in question.options"
        :key="option.label"
        type="button"
        class="ask__option"
        :data-selected="isSelected(option.label)"
        :disabled="!interactive"
        @click="pick(option.label)"
      >
        <span class="ask__option-label">{{ option.label }}</span>
        <span v-if="option.description" class="ask__option-desc">{{ option.description }}</span>
      </button>
    </div>
    <p v-else-if="interactive" class="ask__empty">
      {{ question.allow_custom ? "没有可选项，只能直接输入回答。" : "这个问题没有可选项，也没有开放自由输入。" }}
    </p>

    <div v-if="question.allow_custom" class="ask__custom">
      <input
        v-model="custom"
        class="ask__input"
        :disabled="!interactive"
        placeholder="或者直接输入你的回答"
        @keydown.enter.exact.prevent="submit"
      />
    </div>

    <div v-if="interactive" class="ask__bar">
      <button type="button" class="ask__submit" :disabled="!canSubmit" @click="submit">
        {{ submitting ? "提交中…" : "提交回答" }}
      </button>
      <span v-if="selectedSummary" class="ask__selected">{{ selectedSummary }}</span>
      <span v-else class="ask__selected ask__selected--hint">{{ question.multi_select ? "可以选多个" : "选一个选项，或直接输入" }}</span>
    </div>

    <p v-if="turnEnded && outcome === 'pending'" class="ask__note">{{ QUESTION_TURN_ENDED_NOTE }}</p>
  </section>
</template>

<style scoped>
.ask {
  display: flex;
  flex-direction: column;
  gap: 10px;
  border: 2px solid color-mix(in srgb, var(--accent) 55%, var(--line));
  border-radius: 12px;
  background: color-mix(in srgb, var(--accent) 9%, var(--panel));
  padding: 12px 14px;
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 12%, transparent);
}

.ask[data-tone="ask"] {
  animation: ask-pulse 1.8s ease-in-out infinite;
}

.ask[data-tone="ok"] {
  border-color: color-mix(in srgb, var(--ok) 55%, var(--line));
  background: color-mix(in srgb, var(--ok) 8%, var(--panel));
  box-shadow: none;
  animation: none;
}

.ask[data-tone="warn"] {
  border-color: color-mix(in srgb, var(--warn) 55%, var(--line));
  background: color-mix(in srgb, var(--warn) 8%, var(--panel));
  box-shadow: none;
  animation: none;
}

.ask[data-tone="err"] {
  border-color: color-mix(in srgb, var(--err) 55%, var(--line));
  background: color-mix(in srgb, var(--err) 8%, var(--panel));
  box-shadow: none;
  animation: none;
}

@keyframes ask-pulse {
  0%,
  100% {
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 12%, transparent);
  }
  50% {
    box-shadow: 0 0 0 6px color-mix(in srgb, var(--accent) 22%, transparent);
  }
}

.ask__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.ask__badge {
  border-radius: 999px;
  padding: 2px 10px;
  border: 1px solid color-mix(in srgb, var(--accent) 50%, var(--line));
  color: var(--accent);
  font-weight: 600;
}

.ask[data-tone="ok"] .ask__badge {
  color: var(--ok);
  border-color: color-mix(in srgb, var(--ok) 50%, var(--line));
}

.ask[data-tone="warn"] .ask__badge {
  color: var(--warn);
  border-color: color-mix(in srgb, var(--warn) 50%, var(--line));
}

.ask[data-tone="err"] .ask__badge {
  color: var(--err);
  border-color: color-mix(in srgb, var(--err) 50%, var(--line));
}

.ask__header {
  font-weight: 600;
  color: var(--muted);
}

.ask__hint {
  color: var(--muted);
  margin-left: auto;
}

.ask__question {
  margin: 0;
  font-size: 14px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.ask__options {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.ask__option {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
  text-align: left;
  padding: 8px 12px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: var(--panel);
  color: inherit;
  font: inherit;
  cursor: pointer;
}

.ask__option:not(:disabled):hover {
  border-color: color-mix(in srgb, var(--accent) 60%, var(--line));
}

.ask__option[data-selected="true"] {
  border-color: var(--accent);
  background: color-mix(in srgb, var(--accent) 16%, var(--panel));
}

.ask__option:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.ask__option-label {
  font-size: 13px;
  font-weight: 600;
}

.ask__option-desc {
  font-size: 12px;
  color: var(--muted);
}

.ask__empty {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}

.ask__custom {
  display: flex;
}

.ask__input {
  flex: 1;
  background: var(--panel);
  border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
  border-radius: 8px;
  color: inherit;
  padding: 7px 10px;
  font: inherit;
  font-size: 13px;
}

.ask__input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.ask__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.ask__submit {
  border-radius: 999px;
  padding: 4px 16px;
  border: 1px solid var(--accent);
  background: color-mix(in srgb, var(--accent) 18%, transparent);
  color: var(--accent);
  font-weight: 600;
}

.ask__submit:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.ask__selected {
  font-size: 12px;
  color: var(--muted);
}

.ask__selected--hint {
  font-style: italic;
}

.ask__note {
  margin: 0;
  font-size: 12px;
  color: var(--warn);
}
</style>
