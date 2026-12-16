<script setup lang="ts">
import { computed, ref } from "vue";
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

const expanded = ref<string[]>([]);

const stat = computed(() => summarizeAgents(props.agents));
const title = computed(() => concurrencyLabel(props.running, props.limit));

const isOpen = (id: string): boolean => expanded.value.includes(id);
const toggle = (id: string): void => {
  expanded.value = isOpen(id) ? expanded.value.filter((item) => item !== id) : [...expanded.value, id];
};
const tone = (agent: AgentInfo): string => describeAgentStatus(agent, props.roundEnded).tone;
const label = (agent: AgentInfo): string => describeAgentStatus(agent, props.roundEnded).label;
const failure = (agent: AgentInfo): string | null => describeAgentFailure(agent);
const displayName = (agent: AgentInfo): string => agent.name ?? agent.id;
</script>

<template>
  <section class="agents" data-testid="agents-panel">
    <header class="agents__head">
      <h3 class="agents__title">子智能体 · {{ title }}</h3>
      <span v-if="stat.total > 0" class="agents__badges">
        <span class="badge" data-tone="finished">完成 {{ stat.finished }}</span>
        <span class="badge" data-tone="failed">失败 {{ stat.failed }}</span>
      </span>
    </header>

    <p v-if="agents.length === 0" class="agents__empty">还没有子智能体（主智能体可以自己决定派发）</p>

    <ul v-else class="agents__list">
      <li v-for="agent in agents" :key="agent.id" class="agent" :data-state="tone(agent)">
        <button
          type="button"
          class="agent__row"
          :aria-expanded="isOpen(agent.id) ? 'true' : 'false'"
          @click="toggle(agent.id)"
        >
          <span class="agent__name">{{ displayName(agent) }}</span>
          <span class="agent__state" :data-state="tone(agent)">{{ label(agent) }}</span>
          <span class="agent__meta">{{ formatAgentMeta(agent) }}</span>
          <span class="agent__toggle">{{ isOpen(agent.id) ? "收起" : "展开" }}</span>
        </button>

        <p v-if="failure(agent)" class="agent__error">{{ failure(agent) }}</p>

        <div v-if="isOpen(agent.id)" class="agent__detail">
          <p class="agent__label">任务</p>
          <pre class="agent__text">{{ agent.task ?? "—" }}</pre>
          <p class="agent__label">结果</p>
          <pre class="agent__text">{{ truncateText(agent.result, 300) || "—" }}</pre>
        </div>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.agents {
  border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--line));
  border-radius: 12px;
  background: var(--panel);
  padding: 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.agents__head {
  display: flex;
  align-items: center;
  gap: 10px;
}

.agents__title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--accent);
}

.agents__badges {
  display: flex;
  gap: 6px;
  margin-left: auto;
}

.badge {
  font-size: 11px;
  border-radius: 999px;
  padding: 1px 9px;
  border: 1px solid var(--line);
  color: var(--muted);
}

.badge[data-tone="finished"] {
  color: var(--ok);
  border-color: color-mix(in srgb, var(--ok) 40%, var(--line));
}

.badge[data-tone="failed"] {
  color: var(--err);
  border-color: color-mix(in srgb, var(--err) 40%, var(--line));
}

.agents__empty {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}

.agents__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.agent {
  border-left: 2px solid var(--line);
  padding-left: 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.agent[data-state="running"] {
  border-left-color: var(--accent);
}

.agent[data-state="finished"] {
  border-left-color: var(--ok);
}

.agent[data-state="failed"] {
  border-left-color: var(--err);
}

.agent[data-state="unknown"] {
  border-left-color: var(--warn);
}

.agent__row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  border: none;
  background: transparent;
  color: inherit;
  font: inherit;
  padding: 2px 0;
  text-align: left;
  cursor: pointer;
}

.agent__name {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 13px;
}

.agent__state {
  font-size: 11px;
  border-radius: 999px;
  padding: 1px 8px;
  border: 1px solid var(--line);
  color: var(--muted);
}

/* 四色状态徽标：spawned 灰 / running 蓝 / finished 绿 / failed 红 */
.agent__state[data-state="spawned"] {
  color: var(--muted);
  border-color: var(--line);
}

.agent__state[data-state="running"] {
  color: var(--accent);
  border-color: color-mix(in srgb, var(--accent) 55%, var(--line));
}

.agent__state[data-state="finished"] {
  color: var(--ok);
  border-color: color-mix(in srgb, var(--ok) 50%, var(--line));
}

.agent__state[data-state="failed"] {
  color: var(--err);
  border-color: color-mix(in srgb, var(--err) 50%, var(--line));
}

.agent__state[data-state="unknown"] {
  color: var(--warn);
  border-style: dashed;
  border-color: color-mix(in srgb, var(--warn) 50%, var(--line));
}

.agent__meta {
  font-size: 11px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.agent__toggle {
  margin-left: auto;
  font-size: 11px;
  color: var(--muted);
}

.agent__error {
  margin: 0;
  font-size: 12px;
  color: var(--err);
  white-space: pre-wrap;
  word-break: break-word;
}

.agent__detail {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 6px 0 2px;
}

.agent__label {
  margin: 0;
  font-size: 11px;
  color: var(--muted);
}

.agent__text {
  margin: 0;
  font-family: inherit;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
