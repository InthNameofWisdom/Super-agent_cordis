<script setup lang="ts">
import { computed, ref, watch } from "vue";
import {
  CaretDownOutlined,
  CaretRightOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  LoadingOutlined,
} from "@ant-design/icons-vue";

/**
 * 工具步骤卡片（M4）：一张可折叠卡 = 状态图标 + 一行摘要（工具名 / 参数摘要）+ 可展开的完整输出。
 * 失败态一眼可分：error 色描边 + --sa-err-bg 底 + 失败图标，并且默认展开。
 *
 * 事件里**没有**耗时字段（tool_start = id/name/args，tool_end = id/name/is_error/preview），
 * 所以这里不画"耗时"——宁可少一行，也不编一个数。
 */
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

/** 参数摘要：一行、等宽、够看就行（完整 JSON 走 title，不铺开）。 */
const ARGS_LIMIT = 120;
const argsJson = computed(() => {
  try {
    const json = JSON.stringify(props.args ?? {});
    if (!json || json === "{}") return "—";
    return json;
  } catch {
    return "—";
  }
});
const argsLine = computed(() =>
  argsJson.value.length > ARGS_LIMIT ? `${argsJson.value.slice(0, ARGS_LIMIT)}…` : argsJson.value,
);

/** 失败默认展开（用户要的就是"为什么错了"）；成功/运行中默认折叠。 */
const open = ref(props.state === "error");
watch(
  () => props.state,
  (next) => {
    open.value = next === "error";
  },
);

const emptyText = computed(() => {
  switch (props.state) {
    case "running":
      return "等待工具返回…";
    case "error":
      return "后端没有给出输出预览";
    default:
      return "这次调用没有输出";
  }
});

function toggle(): void {
  open.value = !open.value;
}
</script>

<template>
  <div class="tool" :data-state="state" :data-open="open ? 'true' : 'false'">
    <button type="button" class="tool__head" :aria-expanded="open" @click="toggle">
      <span class="tool__icon" :data-state="state" aria-hidden="true">
        <LoadingOutlined v-if="state === 'running'" spin />
        <CheckCircleOutlined v-else-if="state === 'done'" />
        <CloseCircleOutlined v-else />
      </span>
      <code class="tool__name">{{ name }}</code>
      <span class="tool__args" :title="argsJson">{{ argsLine }}</span>
      <span class="tool__state" :data-state="state">{{ stateLabel }}</span>
      <CaretDownOutlined v-if="open" class="tool__caret" />
      <CaretRightOutlined v-else class="tool__caret" />
    </button>
    <div v-if="open" class="tool__body">
      <pre v-if="preview" class="tool__preview">{{ preview }}</pre>
      <p v-else class="tool__empty">{{ emptyText }}</p>
    </div>
  </div>
</template>

<style scoped>
/* 一张卡：描边 + 轻海拔。失败态换描边色与底色，和成功态一眼可分。 */
.tool {
  width: 100%;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius);
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
}

.tool[data-state="running"] {
  border-color: var(--ant-color-primary-border);
}

.tool[data-state="error"] {
  border-color: var(--sa-err-fg, var(--ant-color-error));
  background: var(--sa-err-bg, var(--ant-color-error-bg));
}

/* 头行就是折叠开关：整行可点，键盘可达（button 自带）。 */
.tool__head {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  width: 100%;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
}

.tool__icon {
  display: inline-flex;
  flex: none;
  align-items: center;
  font-size: var(--ant-font-size);
  line-height: 1;
}

.tool__icon[data-state="running"] {
  color: var(--ant-color-primary);
}

.tool__icon[data-state="done"] {
  color: var(--sa-ok-fg, var(--ant-color-success));
}

.tool__icon[data-state="error"] {
  color: var(--sa-err-fg, var(--ant-color-error));
}

.tool__name {
  flex: none;
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  color: var(--sa-code-fg, var(--ant-color-text));
}

/* 参数摘要：一行截断，挤到就收 ellipsis——不换行、不铺开、不抢工具名。 */
.tool__args {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  color: var(--ant-color-text-secondary);
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  white-space: nowrap;
  text-overflow: ellipsis;
}

.tool__state {
  flex: none;
  color: var(--ant-color-text-secondary);
  font-size: var(--ant-font-size-sm);
}

.tool__state[data-state="running"] {
  color: var(--ant-color-primary);
}

.tool__state[data-state="done"] {
  color: var(--sa-ok-fg, var(--ant-color-success));
}

.tool__state[data-state="error"] {
  color: var(--sa-err-fg, var(--ant-color-error));
}

.tool__caret {
  flex: none;
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
}

.tool__body {
  min-width: 0;
}

/* 完整输出：等宽 + 代码底色，长内容自己滚，不把整页拉长。 */
.tool__preview {
  overflow: auto;
  max-height: 16rem;
  margin: 0;
  padding: var(--ant-padding-xs) var(--ant-padding-sm);
  border-radius: var(--ant-border-radius-sm, var(--ant-border-radius));
  background: var(--sa-code-bg, var(--ant-color-fill-secondary));
  color: var(--sa-code-fg, var(--ant-color-text));
  font-family: var(--ant-font-family-code, monospace);
  font-size: var(--ant-font-size-sm);
  white-space: pre-wrap;
  word-break: break-word;
}

.tool__empty {
  margin: 0;
  padding: var(--ant-padding-xxs) var(--ant-padding-xs);
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
}
</style>
