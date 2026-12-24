<script setup lang="ts">
import { computed, h, ref } from "vue";
import { Button, Dropdown, Menu, Typography } from "ant-design-vue";
import type { MenuProps } from "ant-design-vue";
import { Sender } from "ant-design-x-vue";
import {
  ArrowUpOutlined,
  CheckOutlined,
  DownOutlined,
  EditOutlined,
  EyeOutlined,
  FolderOutlined,
  PlusOutlined,
  SendOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons-vue";
import { PERMISSION_OPTIONS } from "../lib/permission";
import type { AgentPermission } from "../lib/permission";
import type { AgentMode } from "../types";

/**
 * 输入区：[变体] hero = 空会话首屏那张大卡片（上行输入区 + 下行工具条），
 * dock = 会话态底部固定坞里那条输入框。
 *
 * 空态卡片与底部坞共用这一个组件，任一时刻 DOM 里只有一个 textarea（谁出现由父组件的 v-if 决定）。
 * 输入内容本身不在本组件里：value 进来、update:value 出去，草稿仍然是父组件的状态。
 */
interface Props {
  variant?: "hero" | "dock";
  value: string;
  /** 流式接收中：输入框锁住，发送按钮转 loading。 */
  streaming?: boolean;
  /** 有内容且不在流式里才放行发送。 */
  canSend?: boolean;
  mode: AgentMode;
  modeLabel: string;
  /** 本会话真正生效的权限（chat 模式下面已被父组件钉成 read）。 */
  permission: AgentPermission;
  permissionLabel: string;
  /** chat 模式下这枚 chip 写的不是"当前档位"而是"为什么不给选"。 */
  permissionChipLabel: string;
  permissionLocked?: boolean;
  permissionLockHint?: string;
  modelLabel?: string;
  placeholder?: string;
  /** 「+」的「暂未实现」提示：开关在父组件，这里只画。 */
  plusNotice?: boolean;
  /** 工作目录（契约 v1.8.6）：chip 上显示的是目录名，title 是完整路径。 */
  workspaceLabel?: string;
  workspaceTitle?: string;
  /** 会话已开始：工作目录和模式/权限一样固定，chip 只读且不打开浏览器。 */
  workspaceLocked?: boolean;
}

const props = withDefaults(defineProps<Props>(), {
  variant: "dock",
  streaming: false,
  canSend: false,
  permissionLocked: false,
  permissionLockHint: undefined,
  modelLabel: "",
  placeholder: "",
  plusNotice: false,
  workspaceLabel: "",
  workspaceTitle: "",
  workspaceLocked: false,
});

const emit = defineEmits<{
  (e: "update:value", value: string): void;
  (e: "send"): void;
  (e: "perm-change", key: string | number): void;
  (e: "toggle-plus"): void;
  (e: "open-workspace"): void;
}>();

/** 还没选过目录时 chip 写功能名；选过就是目录名（父组件给的就是目录名）。 */
const workspaceText = computed(() => props.workspaceLabel || "工作目录");

/**
 * 高度：一行按 antd 的 control-height-lg（40px）算，首屏三行（120px）、会话非两行（80px）。
 * 高度靠内联 min-height 钉住（autoSize 只在内容超过它时才继续长，最多 8 行）——
 * 不交给 autoSize 的 minRows：它会把 min-height 改写成"行高 × 行数"的内联值，压掉这里的下限。
 */
const COMPOSER_LINE_PX = 40;
const HERO_MIN_ROWS = 3;
const DOCK_MIN_ROWS = 2;
const AUTO_SIZE = { maxRows: 8 };
const HERO_INPUT_STYLES = { input: { minHeight: `${COMPOSER_LINE_PX * HERO_MIN_ROWS}px` } };
const DOCK_INPUT_STYLES = { input: { minHeight: `${COMPOSER_LINE_PX * DOCK_MIN_ROWS}px` } };

const isHero = computed(() => props.variant === "hero");
const inputStyles = computed(() => (isHero.value ? HERO_INPUT_STYLES : DOCK_INPUT_STYLES));

/** chip 上的图标跟着档位换：看 / 改 / 跑，只换图标不换配色。 */
const permissionChipIcon = computed(() => {
  switch (props.permission) {
    case "full":
      return ThunderboltOutlined;
    case "write":
      return EditOutlined;
    default:
      return EyeOutlined;
  }
});

/** 权限 chip 的菜单：三档，当前档位打勾（选中是状态，所以用对勾而不是另一套配色）。 */
const permissionMenuItems = computed<MenuProps["items"]>(() =>
  PERMISSION_OPTIONS.map((option) => ({
    key: option.value,
    label: option.label,
    icon: option.value === props.permission ? h(CheckOutlined) : undefined,
  })),
);

function onSenderValue(value: string): void {
  emit("update:value", value);
}

/** form 元素：清 DOM 时用它找那个唯一的 textarea（hero/dock 任一时刻只存在一个）。 */
const formEl = ref<HTMLFormElement | null>(null);

/**
 * 提交入口（Enter / 发送按钮 / form submit 三条路都归这里）。
 *
 * 为什么发完还要自己清一次 DOM：Sender 是受控的，但里面 ant-design-vue 的 TextArea 还留着一层
 * stateValue，而浏览器会在 Enter 提交之后补发一次原生 `change`（e.target.value 仍是刚发出去的旧文本）。
 * 那一拍里组件树还没重渲染到「已清空」，antd 就把旧文本当成新输入经 `update:value` 回写给 v-model
 * —— 父组件刚清空的 prompt 又被填回旧文本，输入框永远清不掉。
 * 所以在提交的同时把 textarea 的 DOM 值先清成 ""：受控值随后由父组件清空，DOM 与状态始终一致，
 * 之后的 change 事件带的就是空字符串（也会被 antd 的 stateValue 判成"没变化"而直接 return），
 * 旧文本再也回写不进来。
 */
function onSenderSubmit(): void {
  emit("send");
  const el = formEl.value?.querySelector("textarea");
  // 没放行（流式中 / 只有空白）时 send() 会直接 return、prompt 不会被清，这里也不能动 DOM，免得吃掉草稿。
  if (!props.canSend || !el || el.value === "") return;
  el.value = "";
}
</script>

<template>
  <form ref="formEl" class="composer" :class="{ hero__composer: isHero }" @submit.prevent="onSenderSubmit">
    <!--
      工作目录（Codex 的「选择项目」）：空会话卡片顶部一枚 chip，点开服务端目录浏览器。
      会话开始后工作目录固定（后端 409），chip 只读——按钮禁用，不再渲染浏览器。
    -->
    <div class="composer__top">
      <button
        type="button"
        class="composer__chip composer__workspace"
        :disabled="workspaceLocked"
        :title="workspaceTitle || '选择工作目录（默认用仓库根）'"
        :aria-haspopup="workspaceLocked ? undefined : 'dialog'"
        aria-label="工作目录"
        @click="emit('open-workspace')"
      >
        <FolderOutlined class="composer__chipIcon" />
        <span class="composer__chipText">{{ workspaceText }}</span>
        <DownOutlined v-if="!workspaceLocked" class="composer__chipCaret" />
      </button>
      <Typography.Text v-if="workspaceLocked" class="composer__workspaceNote" type="secondary">
        会话内固定
      </Typography.Text>
    </div>

    <!-- 首屏卡片：上行一整块无边框输入区 + 下行工具条（「+」/ 权限 chip / 模式·模型 chip / 圆形发送）。 -->
    <Sender
      v-if="isHero"
      :value="value"
      class="composer__sender"
      :disabled="streaming"
      :suffix="false"
      :auto-size="AUTO_SIZE"
      :styles="inputStyles"
      :placeholder="placeholder"
      @update:value="onSenderValue"
      @submit="onSenderSubmit"
    >
      <template #footer>
        <div class="composer__tools">
          <div class="composer__toolsMain">
            <Button
              class="composer__plus"
              shape="circle"
              type="text"
              aria-label="添加附件或引用"
              title="暂未实现：附件与 @ 引用"
              @click="emit('toggle-plus')"
            >
              <template #icon><PlusOutlined /></template>
            </Button>
            <!--
              权限 chip：点开 Dropdown 选三档（当前档位打勾），overlay 走 #overlay 显式插槽。
              chat 模式下这一档禁用并钉死 read（后端 chat + write/full 都是 422），chip 跟着禁用并写清原因。
            -->
            <Dropdown
              :disabled="permissionLocked"
              :trigger="['click']"
              placement="topLeft"
              overlay-class-name="composer__permissionOverlay"
            >
              <button
                type="button"
                class="composer__chip composer__permission"
                :disabled="permissionLocked"
                :title="permissionLockHint"
                :data-permission="permission"
                aria-label="工作权限"
                aria-haspopup="menu"
              >
                <component :is="permissionChipIcon" class="composer__chipIcon" />
                <span class="composer__chipText">{{ permissionChipLabel }}</span>
                <DownOutlined class="composer__chipCaret" />
              </button>
              <template #overlay>
                <Menu
                  class="composer__permissionMenu"
                  :items="permissionMenuItems"
                  :selected-keys="[permission]"
                  @click="emit('perm-change', $event.key)"
                />
              </template>
            </Dropdown>
          </div>
          <div class="composer__toolsSide">
            <!-- 模式在 hero 的胶囊里选，这里只读显示当前档位，不再放第二个可点的入口。 -->
            <span class="composer__chip composer__mode" :data-mode="mode">{{ modeLabel }}</span>
            <span v-if="modelLabel" class="composer__chip composer__model">{{ modelLabel }}</span>
            <Button
              class="composer__send"
              shape="circle"
              type="primary"
              html-type="submit"
              :disabled="!canSend"
              :loading="streaming"
              aria-label="发送"
            >
              <template #icon><ArrowUpOutlined /></template>
            </Button>
          </div>
        </div>
      </template>
    </Sender>

    <!-- 会话态底部坞：一条输入框 + 右下角的发送按钮，形态与首屏卡片不同，提交逻辑同一份。 -->
    <Sender
      v-else
      :value="value"
      class="composer__input"
      :disabled="streaming"
      :auto-size="AUTO_SIZE"
      :styles="inputStyles"
      :placeholder="placeholder"
      @update:value="onSenderValue"
      @submit="onSenderSubmit"
    >
      <template #suffix>
        <Button type="primary" html-type="submit" :disabled="!canSend" :loading="streaming">
          <template #icon><SendOutlined /></template>
          发送
        </Button>
      </template>
    </Sender>

    <Typography.Text v-if="isHero && plusNotice" class="composer__notice" type="secondary" aria-live="polite">
      「+」暂未实现：附件与 @ 引用会在后续版本接上；现在可以直接把内容写进输入框。
    </Typography.Text>
  </form>
</template>

<style scoped>
.composer {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xs);
}

/*
 * 首屏输入卡片：一张宽卡（上行无边框输入区 + 下行工具条），描边 + 很轻的阴影，落在 hero 正中。
 * 宽度按 DSH 新建会话页 760–840px 的取值钉在 800px；圆角收到 lg 的两倍（≈16px），比会话态的坞更圆。
 * 空态的列放宽到能装下它，会话态仍是原来的阅读宽度。
 */
.hero__composer {
  display: flex;
  flex-direction: column;
  gap: var(--ant-margin-xxs);
  width: 100%;
  max-width: 800px;
  padding: var(--ant-padding) var(--ant-padding) var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: calc(var(--ant-border-radius-lg, var(--ant-border-radius)) * 2);
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
  box-shadow: var(--sa-elev-1, var(--ant-box-shadow-tertiary));
  text-align: left;
}

/* 卡片里的 Sender 只留输入区：内层不再自带描边和灰底，卡片本身才是那层壳。 */.hero__composer :deep(.ant-sender) {
  padding: 0;
  border: 0;
  background: transparent;
  box-shadow: none;
}

.hero__composer :deep(.ant-sender-content) {
  padding: 0;
}

/*
 * 上行：大号 placeholder 的输入区，没有边框。
 * 最小高度（三行）由 HERO_INPUT_STYLES 的内联 min-height 定，autoSize 上限 8 行 ——
 * 这里只管排版，避免同一件事两处写死。
 */
.hero__composer :deep(.ant-sender-content textarea.ant-sender-input) {
  padding: 0;
  font-size: var(--ant-font-size-lg, var(--ant-font-size));
}

.hero__composer :deep(textarea::placeholder) {
  color: var(--ant-color-text-placeholder);
}

/* 下行工具条：左「+」+ 权限 chip，右 模式 / 模型 chip + 圆形发送。 */
.composer__tools {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding-top: var(--ant-padding-xxs);
}

.composer__toolsMain,
.composer__toolsSide {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: var(--ant-margin-xxs);
}

.composer__toolsSide {
  margin-left: auto;
}

/* 工作目录那一行：chip 贴左，右边留一句只读说明（会话内固定）。 */
.composer__top {
  display: flex;
  align-items: center;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.composer__workspace {
  cursor: pointer;
}

.composer__workspace:hover:not(:disabled) {
  background: var(--ant-color-fill-tertiary);
}

.composer__workspace:disabled {
  cursor: default;
  color: var(--ant-color-text-tertiary);
}

.composer__workspaceNote {
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-tertiary);
}

/* chip 一律走 token：描边、圆角、次要文字色，小一号字。 */
.composer__chip {
  display: inline-flex;
  align-items: center;
  gap: var(--ant-margin-xxs);
  overflow: hidden;
  max-width: 100%;
  height: var(--ant-control-height);
  padding: 0 var(--ant-padding-xs);
  border: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  border-radius: var(--ant-border-radius-sm, var(--ant-border-radius));
  background: transparent;
  color: var(--ant-color-text-secondary);
  font-family: inherit;
  font-size: var(--ant-font-size-sm);
  line-height: 1;
  white-space: nowrap;
}

/* 权限 chip 可点：hover 才给底色，禁用时只压暗、不换配色。 */
.composer__permission {
  cursor: pointer;
}

.composer__permission:hover:not(:disabled) {
  background: var(--ant-color-fill-tertiary);
}

.composer__permission:disabled {
  cursor: not-allowed;
  color: var(--ant-color-text-disabled);
}

.composer__chipText {
  overflow: hidden;
  text-overflow: ellipsis;
}

.composer__chipIcon,
.composer__chipCaret {
  flex: none;
  font-size: var(--ant-font-size-sm);
}

/* 模式 / 模型 chip 是只读信息，不给可点的暗示。 */
.composer__mode,
.composer__model {
  cursor: default;
}

.composer__model {
  max-width: 240px;
  font-family: var(--ant-font-family-code, monospace);
}

.composer__send {
  flex: none;
  margin-left: var(--ant-margin-xxs);
}

.composer__notice {
  display: block;
  font-size: var(--ant-font-size-sm);
}
</style>
