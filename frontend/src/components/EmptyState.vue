<script setup lang="ts">
/**
 * 统一空态（M4）：图标 + 一句主文案 + 一句说明 + 可选按钮。
 * 加载骨架 / 「记录已不在磁盘上」/ 正常列表（还没有回合）三处共用这一套视觉，不再各写一套。
 * 纯展示：props 进 / emits 出，状态留在父组件。
 */
interface Props {
  /** 一句主文案（唯一的标题，不许再叠第二个标题）。 */
  title: string;
  /** 一句说明：解释"为什么是空的"。 */
  description?: string;
  /** 可选的第二句补充（例如"会话 id 仍然可用"）。 */
  note?: string;
  /** 有按钮才画按钮；没给文案就是纯说明卡。 */
  actionLabel?: string;
  /** loading：图标位给骨架条，其余给图标插槽。 */
  skeleton?: boolean;
}

withDefaults(defineProps<Props>(), {
  description: "",
  note: "",
  actionLabel: "",
  skeleton: false,
});

const emit = defineEmits<{ (e: "action"): void }>();
</script>

<template>
  <div class="emptystate" :data-skeleton="skeleton ? 'true' : undefined" aria-live="polite">
    <div class="emptystate__icon" aria-hidden="true">
      <span v-if="skeleton" class="emptystate__bar"></span>
      <span v-else class="emptystate__glyph"><slot name="icon" /></span>
    </div>
    <div class="emptystate__text">
      <p class="emptystate__title">{{ title }}</p>
      <p v-if="description" class="emptystate__desc">{{ description }}</p>
      <p v-if="note" class="emptystate__note">{{ note }}</p>
    </div>
    <button v-if="actionLabel" type="button" class="emptystate__action" @click="emit('action')">
      {{ actionLabel }}
    </button>
  </div>
</template>

<style scoped>
/* 一张安静的说明卡：图标 + 三行字 + 可选按钮。左边对齐，不居中——它长在对话列里。 */
.emptystate {
  display: flex;
  align-items: flex-start;
  gap: var(--ant-margin-sm);
  padding: var(--ant-padding-lg);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius-lg, var(--ant-border-radius));
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
}

/* 图标位：一枚圆底，大小固定——三处空态的图标因此长得一样。 */
.emptystate__icon {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: var(--ant-control-height);
  height: var(--ant-control-height);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-fill-secondary);
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-lg, var(--ant-font-size));
}

/* 加载骨架：图标位里是一根占位条，再配一根长条，只占位不承诺内容。 */
.emptystate__bar {
  width: 60%;
  height: var(--ant-line-width, 1px);
  min-height: var(--ant-margin-xs);
  border-radius: var(--ant-border-radius);
  background: var(--ant-color-fill);
}

.emptystate__glyph {
  display: inline-flex;
  line-height: 1;
}

.emptystate__text {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  min-width: 0;
}

.emptystate__title,
.emptystate__desc,
.emptystate__note {
  margin: 0;
}

.emptystate__title {
  color: var(--ant-color-text);
  font-size: var(--ant-font-size);
  font-weight: 600;
}

.emptystate__desc {
  color: var(--ant-color-text-secondary);
  font-size: var(--ant-font-size-sm);
  white-space: pre-wrap;
  word-break: break-word;
}

.emptystate__note {
  color: var(--ant-color-text-tertiary);
  font-size: var(--ant-font-size-sm);
  word-break: break-word;
}

.emptystate__action {
  flex: none;
  align-self: center;
  height: var(--ant-control-height-sm, var(--ant-control-height));
  padding: 0 var(--ant-padding-sm);
  border: var(--ant-line-width, 1px) solid var(--sa-border-strong, var(--ant-color-border));
  border-radius: var(--ant-border-radius);
  background: transparent;
  color: var(--ant-color-text-secondary);
  font-family: inherit;
  font-size: var(--ant-font-size-sm);
  cursor: pointer;
}

.emptystate__action:hover {
  border-color: var(--ant-color-primary-border);
  color: var(--ant-color-primary);
}
</style>
