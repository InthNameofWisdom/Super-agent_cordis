<script setup lang="ts">
import { computed } from "vue";
import { ConfigProvider } from "ant-design-vue";
import { XProvider } from "ant-design-x-vue";
import AgentPlayground from "./components/AgentPlayground.vue";
import ThemeVars from "./theme/ThemeVars";
import { buildAppTheme } from "./theme/appTheme";
import { prefs, resolvedMode } from "./theme/themeStore";

/** 外观 / 字号 / 密度都来自 themeStore：用户改设置，这里算出的 theme 换，整棵树跟着换。 */
const appTheme = computed(() => buildAppTheme(resolvedMode.value, prefs.fontSize, prefs.density));
</script>

<template>
  <!-- ConfigProvider 在最外层表达主题意图；注意命令式弹层（Modal.confirm）**不会**继承这里的上下文，
       所以应用内的确认弹窗一律写组件内声明式 <Modal> / <Popconfirm>。 -->
  <ConfigProvider :theme="appTheme" :auto-insert-space-in-button="false">
    <XProvider :theme="appTheme" :auto-insert-space-in-button="false">
      <ThemeVars />
      <AgentPlayground />
    </XProvider>
  </ConfigProvider>
</template>
