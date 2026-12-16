<script setup lang="ts">
import { computed, ref } from "vue";
import { Card, Collapse, CollapsePanel, Tag, Typography } from "ant-design-vue";
import {
  concurrencyLabel,
  describeAgentFailure,
  describeAgentStatus,
  formatAgentMeta,
  summarizeAgents,
  truncateText,
} from "../lib/agents";
import type { AgentInfo } from "../types";

/** 只做展示：数据全部来自父组件的 SSE 快照 reducer / GET 重建结果。 */
const props = defineProps<{
  agents: AgentInfo[];
  running: number;
  limit: number;
  /** 父回合已结束：仍 running 的条目在本端标成"回合已结束，未知结果"（不改后端数据）。 */
  roundEnded: boolean;
}>();

/** 展开的卡片按 agent id 记账，Collapse 负责展开动画与懒渲染。 */
const expanded = ref<string[]>([]);

const stat = computed(() => summarizeAgents(props.agents));
const title = computed(() => concurrencyLabel(props.running, props.limit));

const tone = (agent: AgentInfo): string => describeAgentStatus(agent, props.roundEnded).tone;
const label = (agent: AgentInfo): string => describeAgentStatus(agent, props.roundEnded).label;
const failure = (agent: AgentInfo): string | null => describeAgentFailure(agent);
const displayName = (agent: AgentInfo): string => agent.name ?? agent.id;
</script>

<template>
  <Card class="agents" size="small" data-testid="agents-panel">
    <template #title>
      <div class="agents__head">
        <Typography.Text class="agents__title" strong>子智能体 · {{ title }}</Typography.Text>
        <span v-if="stat.total > 0" class="agents__badges">
          <Tag class="badge" data-tone="finished" :bordered="false">完成 {{ stat.finished }}</Tag>
          <Tag class="badge" data-tone="failed" :bordered="false">失败 {{ stat.failed }}</Tag>
        </span>
      </div>
    </template>

    <Typography.Text v-if="agents.length === 0" class="agents__empty" type="secondary">
      还没有子智能体（主智能体可以自己决定派发）
    </Typography.Text>

    <Collapse v-else v-model:activeKey="expanded" class="agents__list" ghost>
      <CollapsePanel v-for="agent in agents" :key="agent.id" class="agent" :data-state="tone(agent)">
        <template #header>
          <div class="agent__head">
            <button type="button" class="agent__row">
              <span class="agent__name">{{ displayName(agent) }}</span>
              <Tag class="agent__state" :data-state="tone(agent)" :bordered="false">{{ label(agent) }}</Tag>
              <span class="agent__meta">{{ formatAgentMeta(agent) }}</span>
            </button>
            <!-- 失败原因不折叠：不点开也要能看见 -->
            <Typography.Text v-if="failure(agent)" class="agent__error" type="danger">{{ failure(agent) }}</Typography.Text>
          </div>
        </template>

        <div class="agent__detail">
          <p class="agent__label">任务</p>
          <pre class="agent__text">{{ agent.task ?? "—" }}</pre>
          <p class="agent__label">结果</p>
          <pre class="agent__text">{{ truncateText(agent.result, 300) || "—" }}</pre>
        </div>
      </CollapsePanel>
    </Collapse>
  </Card>
</template>

<style scoped>
.agents {
  border-color: var(--ant-color-border-secondary);
}

.agents__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-sm);
}

.agents__title {
  font-size: var(--ant-font-size-sm);
}

.agents__badges {
  display: flex;
  gap: var(--ant-margin-xxs);
  margin-left: auto;
}

.badge {
  margin: 0;
  font-size: var(--ant-font-size-sm);
}

.badge[data-tone="finished"] {
  color: var(--ant-color-success);
}

.badge[data-tone="failed"] {
  color: var(--ant-color-error);
}

.agents__empty {
  font-size: var(--ant-font-size-sm);
}

.agents__list {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
}

.agent {
  border-left: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
}

.agent[data-state="running"] {
  border-left-color: var(--ant-color-primary);
}

.agent[data-state="finished"] {
  border-left-color: var(--ant-color-success);
}

.agent[data-state="failed"] {
  border-left-color: var(--ant-color-error);
}

.agent[data-state="unknown"] {
  border-left-color: var(--ant-color-warning);
}

.agent__head {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
}

.agent__row {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  width: 100%;
  border: none;
  background: transparent;
  color: var(--ant-color-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.agent__name {
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
}

.agent__state {
  margin: 0;
  color: var(--ant-color-text-secondary);
}

.agent__state[data-state="running"] {
  color: var(--ant-color-primary);
}

.agent__state[data-state="finished"] {
  color: var(--ant-color-success);
}

.agent__state[data-state="failed"] {
  color: var(--ant-color-error);
}

.agent__state[data-state="unknown"] {
  color: var(--ant-color-warning);
}

.agent__meta {
  overflow: hidden;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.agent__detail {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
}

.agent__error {
  font-size: var(--ant-font-size-sm);
  white-space: pre-wrap;
  word-break: break-word;
}

.agent__label {
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

.agent__text {
  margin: 0;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
