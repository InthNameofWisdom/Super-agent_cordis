<script setup lang="ts">
import { Alert, Typography } from "ant-design-vue";
import { Bubble, ThoughtChain } from "ant-design-x-vue";
import CallPanel from "./CallPanel.vue";
import QuestionCard from "./QuestionCard.vue";
import { HISTORY_GONE_COPY } from "../lib/sessions";
import { chainItems } from "../lib/turnModel";
import type { QuestionBlock, TurnView } from "../lib/turnModel";
import type { AgentMode } from "../types";

/**
 * 回合时间线：消息、工具步骤计数、两种空态（加载中 / 记录已不在磁盘上）。
 * 纯展示：turns 与 loading/historyMissing 都是 props，本组件不持有任何会话状态。
 */
interface Props {
  turns: TurnView[];
  /** 正在切换会话：给骨架，不要先闪一下空页（那会被读成"会话被重置了"）。 */
  loading?: boolean;
  /** 记录已不在磁盘上：只读空态，绝不是"新会话首屏"。 */
  historyMissing?: boolean;
  sessionId?: string | null;
  mode?: AgentMode;
  apiBase?: string;
  /** 通话块的计时时钟（由父组件按需跑 500ms 定时器）。 */
  now?: number;
  streaming?: boolean;
}

withDefaults(defineProps<Props>(), {
  loading: false,
  historyMissing: false,
  sessionId: null,
  mode: "work",
  apiBase: "",
  now: 0,
  streaming: false,
});

const emit = defineEmits<{
  (e: "answer-question", block: QuestionBlock, detail: string): void;
  (e: "fail-question", block: QuestionBlock, detail: string): void;
  (e: "retry"): void;
}>();
</script>

<template>
  <div v-if="loading" class="historyloading" data-testid="history-loading" aria-live="polite">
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
  <ol v-else-if="turns.length" class="thread">
    <li v-for="view in turns" :key="view.key" class="turn" :data-turn="view.key" :data-tool-steps="view.toolSteps">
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
            :api-base="apiBase"
            :outcome="row.block.outcome"
            :detail="row.block.detail"
            :turn-ended="view.ended"
            :mode="mode"
            @answered="emit('answer-question', row.block, $event)"
            @failed="emit('fail-question', row.block, $event)"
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
          <CallPanel v-else-if="row.kind === 'call'" class="block" :call="row.block.call" :api-base="apiBase" :now="now" />
          <Alert
            v-else
            class="block__error"
            type="error"
            show-icon
            :message="`[${row.block.code}] ${row.block.message}`"
          />
        </template>
      </div>

      <Typography.Text v-if="!view.rows.length && streaming" class="waiting" type="secondary">
        等待首包…
      </Typography.Text>
    </li>
  </ol>
</template>

<style scoped>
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
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius-lg, var(--ant-border-radius));
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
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
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius);
  background: var(--sa-code-bg, var(--ant-color-bg-container));
}

.toolresult[data-tone="err"] {
  border-color: var(--sa-err-fg, var(--ant-color-error-border));
}

.toolresult__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.toolresult[data-tone="err"] .toolresult__head {
  color: var(--sa-err-fg, var(--ant-color-error));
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
  color: var(--sa-code-fg, var(--ant-color-text));
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
