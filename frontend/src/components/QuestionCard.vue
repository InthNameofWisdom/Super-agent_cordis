<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { Button, Card, Checkbox, Input, Radio, Tag, Typography, message } from "ant-design-vue";
import { CheckOutlined, PhoneOutlined } from "@ant-design/icons-vue";
import {
  applyApprovalToken,
  buildCallBrief,
  questionPhone,
  requestVoiceApproval,
} from "../lib/call";
import {
  QUESTION_TURN_ENDED_NOTE,
  buildAnswerPayload,
  describeAnswerSummary,
  describeQuestionStatus,
  hasAnswer,
  submitAnswer,
} from "../lib/question";
import type { AnswerSelection, QuestionOutcome } from "../lib/question";
import type { AgentMode, QuestionData } from "../types";

const props = withDefaults(
  defineProps<{
    question: QuestionData;
    sessionId: string | null;
    apiBase?: string;
    outcome?: QuestionOutcome;
    detail?: string;
    turnEnded?: boolean;
    /** 只有 outbound 模式才可能出现外呼授权按钮（其余模式零变化）。 */
    mode?: AgentMode;
  }>(),
  { apiBase: "", outcome: "pending", detail: "", turnEnded: false, mode: "work" },
);

const emit = defineEmits<{
  answered: [detail: string];
  failed: [detail: string];
}>();

const selected = ref<string[]>([]);
const custom = ref("");
const submitting = ref(false);
const dialing = ref(false);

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
const emptyHint = computed(() =>
  props.question.allow_custom ? "没有可选项，只能直接输入回答。" : "这个问题没有可选项，也没有开放自由输入。",
);
const selectHint = computed(() => (props.question.multi_select ? "可以选多个" : "选一个选项，或直接输入"));
/** 号码只从问题正文与已选项里认；没有号码就完全不出现外呼入口。 */
const phone = computed(() => questionPhone(props.question, selected.value));
const canDial = computed(() => interactive.value && props.mode === "outbound" && phone.value !== null);
const dialBusy = computed(() => dialing.value || submitting.value);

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

/**
 * 「拨号并回答」：先取授权 token，拿到 token 才把回答（带 token）提交出去。
 * 授权失败一律不提交——否则模型会以为已经拿到外呼授权。
 */
async function dialAndSubmit(): Promise<void> {
  if (!canDial.value || dialBusy.value) return;
  const payload = buildAnswerPayload(props.question.question_id, selection.value);
  const to = phone.value;
  if (!payload || !to) return;
  const sessionId = props.sessionId;
  if (!sessionId) {
    emit("failed", "提交回答失败：还没有会话 ID，无法定位后端会话");
    return;
  }
  dialing.value = true;
  const approval = await requestVoiceApproval({
    sessionId,
    to,
    brief: buildCallBrief(props.question, selected.value, custom.value),
    apiBase: props.apiBase,
    fetchImpl: fetch,
  });
  dialing.value = false;
  if (!approval.ok) {
    message.error(approval.message);
    emit("failed", approval.message);
    return;
  }
  submitting.value = true;
  const result = await submitAnswer({
    sessionId,
    payload: applyApprovalToken(payload, approval.token),
    apiBase: props.apiBase,
    fetchImpl: fetch,
  });
  submitting.value = false;
  // 徽标只显示人类可读的答案，token 留在提交体里（对模型是黑盒凭证）。
  if (result.ok) emit("answered", describeAnswerSummary(payload));
  else emit("failed", result.message);
}
</script>

<template>
  <Card class="ask" :data-tone="status.tone" size="small">
    <template #title>
      <div class="ask__head">
        <Tag class="ask__badge" :data-tone="status.tone" :bordered="false">{{ status.label }}</Tag>
        <Typography.Text v-if="question.header" class="ask__header" strong>{{ question.header }}</Typography.Text>
        <Typography.Text class="ask__hint" type="secondary">{{ modeHint }}</Typography.Text>
      </div>
    </template>

    <div class="ask__body">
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
          <span class="ask__mark">
            <Checkbox v-if="question.multi_select" :checked="isSelected(option.label)" />
            <Radio v-else :checked="isSelected(option.label)" />
          </span>
          <span class="ask__option-text">
            <span class="ask__option-label">{{ option.label }}</span>
            <span v-if="option.description" class="ask__option-desc">{{ option.description }}</span>
          </span>
        </button>
      </div>
      <Typography.Text v-else-if="interactive" class="ask__empty" type="secondary">{{ emptyHint }}</Typography.Text>

      <Input
        v-if="question.allow_custom"
        v-model:value="custom"
        class="ask__input"
        :disabled="!interactive"
        placeholder="或者直接输入你的回答"
        @press-enter="submit"
      />

      <div v-if="interactive" class="ask__bar">
        <Button class="ask__submit" type="primary" :disabled="!canSubmit" :loading="submitting" @click="submit">
          <template #icon><CheckOutlined /></template>
          {{ submitting ? "提交中…" : "提交回答" }}
        </Button>
        <Button
          v-if="canDial"
          class="ask__dial"
          :disabled="!canSubmit || dialBusy"
          :loading="dialing"
          @click="dialAndSubmit"
        >
          <template #icon><PhoneOutlined /></template>
          {{ dialing ? "取授权中…" : "拨号并回答" }}
        </Button>
        <Typography.Text v-if="selectedSummary" class="ask__selected" type="secondary">{{ selectedSummary }}</Typography.Text>
        <Typography.Text v-else class="ask__selected ask__selected--hint" type="secondary" italic>
          {{ selectHint }}
        </Typography.Text>
      </div>

      <Typography.Text v-if="turnEnded && outcome === 'pending'" class="ask__note" type="warning">
        {{ QUESTION_TURN_ENDED_NOTE }}
      </Typography.Text>
    </div>
  </Card>
</template>

<style scoped>
.ask {
  border-color: var(--ant-color-primary-border);
  border-width: var(--ant-line-width, 1px);
  border-style: solid;
}

.ask[data-tone="ok"] {
  border-color: var(--ant-color-success-border);
}

.ask[data-tone="warn"] {
  border-color: var(--ant-color-warning-border);
}

.ask[data-tone="err"] {
  border-color: var(--ant-color-error-border);
}

.ask__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.ask__badge {
  margin: 0;
  color: var(--ant-color-text-light-solid);
  background: var(--ant-color-primary);
}

.ask__badge[data-tone="ok"] {
  background: var(--ant-color-success);
}

.ask__badge[data-tone="warn"] {
  background: var(--ant-color-warning);
}

.ask__badge[data-tone="err"] {
  background: var(--ant-color-error);
}

.ask__header {
  font-size: var(--ant-font-size-sm);
}

.ask__hint {
  margin-left: auto;
  font-size: var(--ant-font-size-sm);
}

.ask__body {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-sm);
}

.ask__question {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}

.ask__options {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
}

.ask__option {
  display: flex;
  align-items: flex-start;
  gap: var(--ant-margin-xs);
  width: 100%;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
  color: var(--ant-color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--ant-motion-duration-mid, 0.2s);
}

.ask__option:not(:disabled):hover {
  border-color: var(--ant-color-primary-border-hover, var(--ant-color-primary));
}

.ask__option[data-selected="true"] {
  border-color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.ask__option:disabled {
  cursor: not-allowed;
  color: var(--ant-color-text-disabled);
}

.ask__mark {
  display: inline-flex;
  pointer-events: none;
}

.ask__option-text {
  display: flex;
  flex-direction: column;
}

.ask__option-label {
  font-weight: var(--ant-font-weight-strong, 600);
}

.ask__option-desc {
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.ask__empty {
  font-size: var(--ant-font-size-sm);
}

.ask__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-sm);
}

.ask__selected {
  font-size: var(--ant-font-size-sm);
}

.ask__dial {
  border-color: var(--ant-color-primary-border);
}

.ask__note {
  font-size: var(--ant-font-size-sm);
}
</style>
