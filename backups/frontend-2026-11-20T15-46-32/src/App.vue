<script setup lang="ts">
import AgentPlayground from "./components/AgentPlayground.vue";
</script>

<template>
  <main class="shell">
    <header class="shell__head">
      <h1>Agent Playground</h1>
      <p>Vue 3 + TypeScript · 手写 SSE 解析 · POST /agent/stream</p>
    </header>
    <AgentPlayground />
  </main>
</template>

<style scoped>
.shell {
  max-width: 880px;
  margin: 0 auto;
  padding: 32px 20px 64px;
}

.shell__head h1 {
  margin: 0 0 6px;
  font-size: 22px;
  letter-spacing: 0.4px;
}

.shell__head p {
  margin: 0 0 24px;
  color: var(--muted);
  font-size: 13px;
}
</style>
