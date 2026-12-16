<script setup lang="ts">
import { Empty, Tag, Typography } from "ant-design-vue";
import { concurrencyLabel, describeAgentStatus, formatAgentMeta } from "../lib/agents";
import type { TraceItem, TraceKind, TraceTurn } from "../viewModels";
import type { AgentInfo } from "../types";

/** 只做展示：数据全部由 AgentPlayground 从回合块与子智能体快照推导。 */
const props = defineProps<{
  turns: TraceTurn[];
  agents: AgentInfo[];
  running: number;
  limit: number;
  roundEnded: boolean;
}>();

const KIND_LABEL: Record<TraceKind, string> = {
  text: "文本",
  reasoning: "思考",
  tool: "工具",
  toolResult: "工具结果",
  question: "提问",
  call: "通话",
  error: "错误",
};

const STATE_LABEL: Record<NonNullable<TraceItem["state"]>, string> = {
  running: "进行中",
  done: "成功",
  error: "失败",
};

const agentsTitle = (): string => concurrencyLabel(props.running, props.limit);
</script>

<template>
  <section class="trace" aria-label="轨迹">
    <Empty
      v-if="!turns.length"
      class="trace__empty"
      description="还没有回合：这里会按接收顺序平铺工具调用、提问与错误"
    />

    <article v-for="turn in turns" v-else :key="turn.key" class="trace__turn">
      <header class="trace__head">
        <Typography.Text class="trace__prompt" strong>{{ turn.prompt }}</Typography.Text>
        <Tag class="trace__run" :data-ended="turn.ended" :bordered="false">
          {{ turn.ended ? "本轮结束" : "进行中" }}
        </Tag>
      </header>

      <ol class="trace__items">
        <li
          v-for="(item, index) in turn.items"
          :key="item.key"
          class="step"
          :data-kind="item.kind"
          :data-state="item.state ?? 'none'"
        >
          <div class="step__head">
            <span class="step__ord">#{{ index + 1 }}</span>
            <span class="step__kind">{{ KIND_LABEL[item.kind] }}</span>
            <span class="step__title">{{ item.title }}</span>
            <Tag v-if="item.state" class="step__state" :data-state="item.state" :bordered="false">
              {{ STATE_LABEL[item.state] }}
            </Tag>
          </div>
          <pre v-if="item.detail" class="step__detail">{{ item.detail }}</pre>
        </li>
      </ol>

      <Typography.Text v-if="!turn.items.length" class="trace__note" type="secondary">
        这一回合还没有可展示的事件
      </Typography.Text>
    </article>

    <div class="trace__agents">
      <Typography.Text class="trace__title" strong>子智能体 · {{ agentsTitle() }}</Typography.Text>
      <Typography.Text v-if="!agents.length" class="trace__note" type="secondary">
        还没有子智能体（主智能体可以自己决定派发）
      </Typography.Text>
      <ul v-else class="trace__list">
        <li v-for="agent in agents" :key="agent.id" class="who" :data-state="describeAgentStatus(agent, roundEnded).tone">
          <span class="who__name">{{ agent.name ?? agent.id }}</span>
          <span class="who__state">{{ describeAgentStatus(agent, roundEnded).label }}</span>
          <span class="who__meta">{{ formatAgentMeta(agent) }}</span>
        </li>
      </ul>
    </div>
  </section>
</template>

<style scoped>
.trace {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-md);
}

.trace__empty {
  margin: var(--ant-margin-lg) 0;
}

.trace__turn {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.trace__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.trace__prompt {
  overflow: hidden;
  font-size: var(--ant-font-size);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace__run {
  flex: none;
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.trace__run[data-ended="true"] {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

.trace__items {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.step {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border-left: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
}

.step[data-state="running"] {
  border-left-color: var(--ant-color-primary);
}

.step[data-state="done"] {
  border-left-color: var(--ant-color-success);
}

.step[data-state="error"] {
  border-left-color: var(--ant-color-error);
}

.step__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.step__ord {
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.step__kind {
  padding: 0 var(--ant-padding-xs);
  border-radius: var(--ant-border-radius-sm);
  background: var(--ant-color-fill-secondary);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.step__title {
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text);
  word-break: break-word;
}

.step__state {
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
}

.step__state[data-state="running"] {
  color: var(--ant-color-primary);
}

.step__state[data-state="done"] {
  color: var(--ant-color-success);
}

.step__state[data-state="error"] {
  color: var(--ant-color-error);
}

.step__detail {
  overflow: hidden;
  max-height: 12em;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}

.trace__agents {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.trace__title {
  font-size: var(--ant-font-size-sm);
}

.trace__note {
  font-size: var(--ant-font-size-sm);
}

.trace__list {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  margin: 0;
  padding: 0;
  list-style: none;
}

.who {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding-left: var(--ant-padding-xs);
  border-left: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  font-size: var(--ant-font-size-sm);
}

.who[data-state="running"] {
  border-left-color: var(--ant-color-primary);
}

.who[data-state="finished"] {
  border-left-color: var(--ant-color-success);
}

.who[data-state="failed"] {
  border-left-color: var(--ant-color-error);
}

.who__name {
  font-family: var(--ant-font-family-code, monospace);
  color: var(--ant-color-text);
}

.who__state {
  color: var(--ant-color-text-secondary);
}

.who__meta {
  margin-left: auto;
  overflow: hidden;
  color: var(--ant-color-text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
