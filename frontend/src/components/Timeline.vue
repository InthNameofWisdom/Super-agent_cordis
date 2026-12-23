<script setup lang="ts">
import { Alert, Button, Typography } from "ant-design-vue";
import { Bubble, ThoughtChain } from "ant-design-x-vue";
import { HistoryOutlined, MessageOutlined } from "@ant-design/icons-vue";
import CallPanel from "./CallPanel.vue";
import EmptyState from "./EmptyState.vue";
import MessageText from "./MessageText.vue";
import QuestionCard from "./QuestionCard.vue";
import { HISTORY_GONE_COPY } from "../lib/sessions";
import { chainItems } from "../lib/turnModel";
import type { QuestionBlock, TurnView } from "../lib/turnModel";
import type { AgentMode } from "../types";

/**
 * 回合时间线：消息、工具步骤、流式指示、整轮失败的重试，以及统一视觉的三种空态
 * （加载骨架 / 记录已不在磁盘上 / 还没有回合）。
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

const props = withDefaults(defineProps<Props>(), {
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
  /** 整轮失败后重试：把这一轮原来的 prompt 原样再发一次。 */
  (e: "retry", prompt: string): void;
}>();

/** 正在流式输出的那一轮：全局在流式 + 这一轮还没 ended（两个都是 props 里的真值）。 */
function isStreamingTurn(view: TurnView): boolean {
  return props.streaming && !view.ended;
}
</script>

<template>
  <!-- 三种空态共用 EmptyState 这一套视觉：图标 + 一句主文案 + 一句说明 + 可选按钮。 -->
  <EmptyState
    v-if="loading"
    data-testid="history-loading"
    skeleton
    title="加载中…"
    description="正在把这条会话的回合记录读回来。"
  />
  <!-- 记录已不在磁盘上：只读空态，绝不是"新会话首屏"。 -->
  <EmptyState
    v-else-if="historyMissing"
    data-testid="history-missing"
    title="没有可回放的历史"
    :description="HISTORY_GONE_COPY"
    :note="`会话 id 仍是 ${sessionId}：这条会话仍然可以继续对话，只是本地磁盘上已经没有它的旧记录了。`"
  >
    <template #icon><HistoryOutlined /></template>
  </EmptyState>
  <ol v-else-if="turns.length" class="thread">
    <li
      v-for="view in turns"
      :key="view.key"
      class="turn"
      :data-turn="view.key"
      :data-tool-steps="view.toolSteps"
      :data-turn-status="view.status ?? 'done'"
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
              <MessageText
                v-if="row.block.kind === 'text' || row.block.kind === 'reasoning'"
                :text="row.block.text"
                :reasoning="row.block.kind === 'reasoning'"
              />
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

      <!-- 流式指示：轻量（三点 + 一句），不是闪烁光标；停止按钮在顶栏「取消」。 -->
      <div v-if="isStreamingTurn(view)" class="streaming" data-testid="streaming-indicator" aria-live="polite">
        <span class="streaming__dots" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="streaming__text">{{ view.rows.length ? "正在输出…" : "等待首包…" }}</span>
      </div>

      <!-- 整轮失败才给重试：依据是后端 error 帧把这一轮标成了 status=error，不自己猜。 -->
      <div v-if="view.status === 'error' && view.prompt" class="turn__retry">
        <Button class="turn__retryBtn" size="small" data-testid="turn-retry" @click="emit('retry', view.prompt)">
          重试这一轮
        </Button>
      </div>
    </li>
  </ol>
  <!-- 正常列表的空态：不是加载、也不是记录丢失，就是还没有任何回合。 -->
  <EmptyState
    v-else
    data-testid="history-empty"
    title="还没有回合"
    description="发一条消息，工具步骤、提问卡片和回答都会出现在这条时间线上。"
  >
    <template #icon><MessageOutlined /></template>
  </EmptyState>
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

/* 流式指示：助手侧一枚轻量小条，三点同步呼吸（不做光标闪烁），reduced-motion 下静止。 */
.streaming {
  display: inline-flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  align-self: flex-start;
  color: var(--ant-color-text-secondary);
  font-size: var(--ant-font-size-sm);
}

.streaming__dots {
  display: inline-flex;
  gap: var(--ant-margin-xxs);
}

.streaming__dots i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ant-color-primary);
  animation: streaming-pulse 1.2s ease-in-out infinite;
}

.streaming__dots i:nth-child(2) {
  animation-delay: 0.2s;
}

.streaming__dots i:nth-child(3) {
  animation-delay: 0.4s;
}

@keyframes streaming-pulse {
  0%,
  100% {
    opacity: 0.25;
  }
  50% {
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .streaming__dots i {
    animation: none;
    opacity: 0.6;
  }
}

/* 重试：整轮失败后唯一的主操作，落在这一轮的正下方。 */
.turn__retry {
  align-self: flex-start;
}

.block {
  max-width: 100%;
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

.block__error {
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
