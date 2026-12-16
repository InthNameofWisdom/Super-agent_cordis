import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vitest/config";

const BACKEND = "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [vue()],
  server: {
    port: 5173,
    proxy: {
      "/agent": { target: BACKEND, changeOrigin: true },
      "/health": { target: BACKEND, changeOrigin: true },
      "/models": { target: BACKEND, changeOrigin: true },
    },
  },
  test: {
    // 组件用例需要 DOM；纯逻辑用例（sseClient/usage/question）在文件头显式声明 node。
    environment: "happy-dom",
    include: ["tests/**/*.spec.ts"],
    pool: "threads",
  },
});
