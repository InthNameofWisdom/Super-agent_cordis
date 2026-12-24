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
      // 契约 v1.6 §3.7：会话历史两个端点也必须走代理，否则前端拿到的是 Vite 的 404。
      "/sessions": { target: BACKEND, changeOrigin: true },
      // 契约 §3.9：通话录音 GET /voice/audio/{call_id}/{name}，不代理就是 404。
      "/voice": { target: BACKEND, changeOrigin: true },
      // 契约 v1.8.6：GET /fs/browse（选工作目录的服务端目录浏览器）。不代理 → Vite 自己 404。
      "/fs": { target: BACKEND, changeOrigin: true },
      // 契约 v1.8.8：GET /media/{sid}/comfy_out/...（ComfyUI 产物预览）。不代理 → 图/视频加载失败。
      "/media": { target: BACKEND, changeOrigin: true },
    },
  },
  test: {
    // 组件用例需要 DOM；纯逻辑用例（sseClient/usage/question）在文件头显式声明 node。
    environment: "happy-dom",
    include: ["tests/**/*.spec.ts"],
    pool: "threads",
    // antd / ant-design-x-vue 的 ES 产物是省略扩展名的相对导入，Node ESM 直接加载会失败；
    // inline 后交给 Vite 的解析器处理（只影响测试环境，构建不受影响）。
    server: { deps: { inline: ["ant-design-vue", "ant-design-x-vue", "@ant-design/icons-vue"] } },
  },
});
