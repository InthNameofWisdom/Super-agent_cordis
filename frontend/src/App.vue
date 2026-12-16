<script setup lang="ts">
import { ConfigProvider } from "ant-design-vue";
import { XProvider } from "ant-design-x-vue";
import AgentPlayground from "./components/AgentPlayground.vue";
import ThemeVars from "./theme/ThemeVars";
import { appTheme } from "./theme/appTheme";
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