<script setup lang="ts">
import { computed, h } from "vue";
import { Button, Dropdown, Menu, Segmented, Tag } from "ant-design-vue";
import type { MenuProps } from "ant-design-vue";
import {
  BarChartOutlined,
  CheckOutlined,
  MenuOutlined,
  SettingOutlined,
  StopOutlined,
  TeamOutlined,
} from "@ant-design/icons-vue";
import {
  DENSITY_KEYS,
  DENSITY_LABELS,
  FONT_SIZE_KEYS,
  FONT_SIZE_LABELS,
  THEME_MODES,
  THEME_MODE_LABELS,
  prefs,
  setDensity,
  setFontSize,
  setThemeMode,
} from "../theme/themeStore";
import type { DensityKey, FontSizeKey, ThemeMode } from "../theme/themeStore";
import type { AgentPermission } from "../lib/permission";
import type { AgentMode } from "../types";

/**
 * 顶栏：状态灯、模式/权限两枚只读 Tag、模型徽标、右侧面板入口、设置入口。
 * 全部是 props 进 / emits 出——顶栏不持有本会话的任何状态。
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
  tab: "chat" | "trace";
  tabOptions: { label: string; value: "chat" | "trace" }[];
  hasTools?: boolean;
  agentsLimit?: number;
  agentsRunningLabel?: number;
  panelOpen?: boolean;
  panelFocus?: "usage" | "agents";
  streaming?: boolean;
}

withDefaults(defineProps<Props>(), {
  modelLabel: "",
  modeLocked: false,
  modeLockHint: undefined,
  permissionLockHint: undefined,
  hasTools: false,
  agentsLimit: 0,
  agentsRunningLabel: 0,
  panelOpen: false,
  panelFocus: "usage",
  streaming: false,
});

const emit = defineEmits<{
  (e: "open-nav"): void;
  (e: "switch-tab", value: string | number): void;
  (e: "open-panel", tab: "usage" | "agents"): void;
  (e: "cancel"): void;
}>();

/**
 * 外观 / 字号 / 密度都在 themeStore 里（用户偏好，不属于会话状态），
 * 所以设置下拉直接读写 store，不经父组件转发。
 * 注意 ant-design-vue 4.2.6 的 Dropdown `:menu` 不生效，必须走 `#overlay` + <Menu :items>。
 */
const settingsItems = computed<MenuProps["items"]>(() => [
  {
    type: "group" as const,
    label: "外观",
    children: THEME_MODES.map((mode) => ({
      key: `appearance:${mode}`,
      label: THEME_MODE_LABELS[mode],
      icon: prefs.mode === mode ? h(CheckOutlined) : undefined,
    })),
  },
  {
    type: "group" as const,
    label: "字号",
    children: FONT_SIZE_KEYS.map((size) => ({
      key: `font-size:${size}`,
      label: FONT_SIZE_LABELS[size],
      icon: prefs.fontSize === size ? h(CheckOutlined) : undefined,
    })),
  },
  {
    type: "group" as const,
    label: "密度",
    children: DENSITY_KEYS.map((density) => ({
      key: `density:${density}`,
      label: DENSITY_LABELS[density],
      icon: prefs.density === density ? h(CheckOutlined) : undefined,
    })),
  },
]);

function onSettingsClick(info: { key: string | number }): void {
  const [group, value] = String(info.key).split(":");
  if (group === "appearance") setThemeMode(value as ThemeMode);
  else if (group === "font-size") setFontSize(value as FontSizeKey);
  else if (group === "density") setDensity(value as DensityKey);
}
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
        顶栏不再放模式切换控件：选模式是「开新会话」的动作，放在空会话首屏正中更显眼。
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
    <Segmented class="topbar__tabs" :value="tab" :options="tabOptions" @change="emit('switch-tab', $event)" />
    <Button
      v-if="hasTools"
      class="topbar__entry"
      :type="panelOpen && panelFocus === 'agents' ? 'primary' : 'default'"
      @click="emit('open-panel', 'agents')"
    >
      <template #icon><TeamOutlined /></template>
      子智能体
      <Tag v-if="agentsLimit > 0" class="topbar__entryBadge" :bordered="false">
        {{ agentsRunningLabel }}/{{ agentsLimit }}
      </Tag>
    </Button>
    <Button
      class="topbar__entry"
      :type="panelOpen && panelFocus === 'usage' ? 'primary' : 'default'"
      @click="emit('open-panel', 'usage')"
    >
      <template #icon><BarChartOutlined /></template>
      用量与上下文
    </Button>
    <Button danger :disabled="!streaming" @click="emit('cancel')">
      <template #icon><StopOutlined /></template>
      取消
    </Button>
    <Dropdown :trigger="['click']" placement="bottomRight" overlay-class-name="topbar__settingsOverlay">
      <Button class="topbar__settings" type="text" aria-label="外观与字号" title="外观 / 字号 / 密度">
        <template #icon><SettingOutlined /></template>
      </Button>
      <template #overlay>
        <Menu class="topbar__settingsMenu" :items="settingsItems" @click="onSettingsClick" />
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

.topbar__tabs,
.topbar__entry,
.topbar__settings {
  flex: none;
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

.topbar__entryBadge {
  margin: 0 0 0 var(--ant-margin-xxs);
  padding: 0 var(--ant-padding-xxs);
  font-size: var(--ant-font-size-sm);
  color: var(--ant-color-primary);
  background: var(--ant-color-primary-bg);
}

.spacer {
  flex: 1;
}

.pill,
.model,
.badge {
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

.badge {
  color: var(--ant-color-text-secondary);
  background: var(--ant-color-fill-secondary);
}

/* <1024px：左栏折叠进抽屉，主区全宽；顶栏那枚汉堡按钮才出现。 */
@media (max-width: 1023.98px) {
  .topbar__menu {
    display: inline-flex;
  }
}
</style>
