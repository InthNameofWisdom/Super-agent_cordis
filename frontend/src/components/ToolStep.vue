<script setup lang="ts">
import { computed } from "vue";
import { Tag, Typography } from "ant-design-vue";

const props = defineProps<{
  name: string;
  args: Record<string, unknown>;
  state: "running" | "done" | "error";
  preview: string;
}>();

const stateLabel = computed(() => {
  switch (props.state) {
    case "running":
      return "运行中";
    case "done":
      return "已完成";
    case "error":
      return "失败";
  }
});

const argsLine = computed(() => {
  try {
    const json = JSON.stringify(props.args);
    if (!json || json === "{}") return "—";
    return json.length > 160 ? `${json.slice(0, 160)}…` : json;
  } catch {
    return "—";
  }
});
</script>

<template>
  <div class="tool" :data-state="state">
    <div class="tool__head">
      <Typography.Text class="tool__name" code>{{ name }}</Typography.Text>
      <Tag class="tool__state" :data-state="state" :bordered="false">{{ stateLabel }}</Tag>
    </div>
    <p class="tool__args">{{ argsLine }}</p>
    <pre v-if="preview" class="tool__preview">{{ preview }}</pre>
  </div>
</template>

<style scoped>
.tool {
  width: 100%;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--ant-color-border-secondary);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-bg-container);
}

.tool[data-state="running"] {
  border-color: var(--ant-color-primary-border);
}

.tool[data-state="error"] {
  border-color: var(--ant-color-error-border);
}

.tool__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
}

.tool__name {
  font-size: var(--ant-font-size-sm);
}

.tool__state {
  margin: 0;
  color: var(--ant-color-text-secondary);
}

.tool__state[data-state="running"] {
  color: var(--ant-color-primary);
}

.tool__state[data-state="done"] {
  color: var(--ant-color-success);
}

.tool__state[data-state="error"] {
  color: var(--ant-color-error);
}

.tool__args,
.tool__preview {
  margin: 0;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
