<script setup lang="ts">
import { computed } from "vue";
import { Button, Dropdown, Menu, Tag } from "ant-design-vue";
import { MenuOutlined, ProfileOutlined, SettingOutlined, StopOutlined } from "@ant-design/icons-vue";
import { applySettingsChoice, settingsMenuItems } from "../theme/settingsMenu";
import type { AgentPermission } from "../lib/permission";
import type { AgentMode } from "../types";

/**
 * 顶栏（M2 瘦身）：状态灯、模式/权限两枚只读 Tag、模型徽标、右侧面板开关、设置齿轮、取消。
 * 「对话/轨迹」与「子智能体/用量/通话」都搬进了右侧面板的 tab —— 顶栏只留"本会话是什么状态"。
 * 全部是 props 进 / emits 出：顶栏不持有本会话的任何状态。
 */
interface Props {
  /** 当前回合阶段：状态灯的颜色与文案都由它决定。 */
  phase: string;
  statusLabel: string;
  modelLabel?: string;
  mode: AgentMode;
  modeLabel: string;
  /** 会话已开始：模式锁死，Tag 的 title 说明为什么不能换。 */
  modeLocked?: boolean;
  modeLockHint?: string;
  /** 本会话真正生效的权限（chat 模式下已被父组件钉成 read）。 */
  permission: AgentPermission;
  permissionLabel: string;
  permissionLockHint?: string;
  /** 右侧面板是否展开：面板开关按钮的按压态。 */
  panelOpen?: boolean;
  streaming?: boolean;
}

withDefaults(defineProps<Props>(), {
  modelLabel: "",
  modeLocked: false,
  modeLockHint: undefined,
  permissionLockHint: undefined,
  panelOpen: false,
  streaming: false,
});

const emit = defineEmits<{
  (e: "open-nav"): void;
  (e: "toggle-panel"): void;
  (e: "cancel"): void;
}>();

/** 菜单勾选态读 themeStore（用户偏好，不属于会话状态），所以设置入口直接写 store。 */
const settingsItems = computed(() => settingsMenuItems());
</script>

<template>
  <header class="topbar">
    <Button class="topbar__menu" type="text" aria-label="打开会话侧栏" @click="emit('open-nav')">
      <template #icon><MenuOutlined /></template>
    </Button>
    <div class="topbar__head">
      <Tag class="pill" :data-phase="phase" :bordered="false">{{ statusLabel }}</Tag>
      <Tag v-if="modelLabel" class="model" :bordered="false">{{ modelLabel }}</Tag>
      <!--
        顶栏不放模式切换控件：选模式是「开新会话」的动作，放在空会话首屏正中更显眼。
        这里只留一枚极小的只读文字，会话中也能随时看到自己是哪种模式；交互边界交给首屏。
      -->
      <Tag class="topbar__modeTag" :bordered="false" :data-mode="mode" :title="modeLocked ? modeLockHint : undefined">
        模式 {{ modeLabel }}
      </Tag>
      <!--
        会话内只读的权限文字：和模式并列，一组字而不是控件——会话建立后权限同样不可改（后端 409）。
      -->
      <Tag
        class="topbar__permissionTag"
        :bordered="false"
        :data-permission="permission"
        :title="permissionLockHint"
      >
        {{ permissionLabel }}
      </Tag>
    </div>
    <span class="spacer"></span>
    <!--
      右侧面板开关：轨迹 / 子智能体 / 用量 / 通话 四个 tab 都收在面板里（Alt+1..4 切，Esc 收）。
      按钮只报告"我要折叠/展开"，开关状态仍在父组件。
    -->
    <Button
      class="topbar__panel"
      :type="panelOpen ? 'primary' : 'default'"
      :aria-pressed="panelOpen"
      aria-label="右侧面板"
      title="右侧面板（Alt+1..4 切换，Esc 收起）"
      @click="emit('toggle-panel')"
    >
      <template #icon><ProfileOutlined /></template>
      面板
    </Button>
    <!--
      停止按钮：流式中是唯一的实心红主按钮（type=primary + danger），不流式就是一枚禁用的灰按钮 ——
      和旁边的「面板」开关、设置齿轮在形状与重量上都分得开。
    -->
    <Button
      class="topbar__cancel"
      danger
      :type="streaming ? 'primary' : 'default'"
      :disabled="!streaming"
      :title="streaming ? '停止本轮输出（后端会收到 abort）' : '当前没有在跑的回合'"
      aria-label="停止本轮输出"
      @click="emit('cancel')"
    >
      <template #icon><StopOutlined /></template>
      取消
    </Button>
    <Dropdown :trigger="['click']" placement="bottomRight" overlay-class-name="topbar__settingsOverlay">
      <Button class="topbar__settings" type="text" aria-label="外观与字号" title="外观 / 字号 / 密度">
        <template #icon><SettingOutlined /></template>
      </Button>
      <template #overlay>
        <Menu class="topbar__settingsMenu" :items="settingsItems" @click="applySettingsChoice" />
      </template>
    </Dropdown>
  </header>
</template>

<style scoped>
.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
  padding: var(--ant-padding-xs) var(--ant-padding);
  border-bottom: var(--ant-line-width, 1px) solid var(--sa-border-subtle, var(--ant-color-border-secondary));
  background: var(--sa-surface-raised, var(--ant-color-bg-container));
}

.topbar__menu {
  display: none;
}

.topbar__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ant-margin-xs);
  min-width: 0;
}

.topbar__panel,
.topbar__cancel,
.topbar__settings {
  flex: none;
}

/*
 * 停止按钮不做过场：流式一开始它就得是那枚实心红主按钮。
 * 保留 antd 的 0.2s 过渡会让「灰→红」被拖住（还没过渡完这一轮就结束了），所以这里直接切换。
 */
.topbar__cancel {
  transition: none;
}

/* 顶栏那枚极小的只读模式文字：和状态标签同字号，弱化成辅助信息而不是控件。 */
.topbar__modeTag {
  flex: none;
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* 会话内的权限只读文字：与模式标签同字号同底色，看成一组信息，而不是多出来一个控件。 */
.topbar__permissionTag {
  flex: none;
  margin: 0;
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* write 是"多了一档写能力"，用主色底提示它比只读多挂了一个服务器（仍是只读文字，不可点）。 */
.topbar__permissionTag[data-permission="write"] {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

/* full 再多一个 shell：升到警示色，因为它的每条非白名单命令都要人点确认（同样只是只读文字）。 */
.topbar__permissionTag[data-permission="full"] {
  color: var(--sa-warn-fg, var(--ant-color-warning));
  background: var(--sa-warn-bg, var(--ant-color-warning-bg));
}

.spacer {
  flex: 1;
}

.pill,
.model {
  margin: 0;
  font-size: var(--ant-font-size-sm);
}

.pill {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

.pill[data-phase="streaming"] {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.pill[data-phase="done"] {
  color: var(--sa-ok-fg, var(--ant-color-success));
  background: var(--sa-ok-bg, var(--ant-color-success-bg));
}

.pill[data-phase="error"] {
  color: var(--sa-err-fg, var(--ant-color-error));
  background: var(--sa-err-bg, var(--ant-color-error-bg));
}

.pill[data-phase="cancelled"] {
  color: var(--sa-warn-fg, var(--ant-color-warning));
  background: var(--sa-warn-bg, var(--ant-color-warning-bg));
}

.model {
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

/* <1024px：左栏折叠进抽屉，主区全宽；顶栏那枚汉堡按钮才出现。 */
@media (max-width: 1023.98px) {
  .topbar__menu {
    display: inline-flex;
  }
}
</style>
