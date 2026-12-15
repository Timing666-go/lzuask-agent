import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// 代理目标写死 127.0.0.1 而不是 localhost：
// Windows 上 localhost 会同时解析到 ::1 和 127.0.0.1，而 node 的 http 客户端
// 在 IPv6 优先时可能先试 ::1。后端监听的是 Go 默认的 :8080（IPv6 双栈），
// 两边恰好一致时没问题；一旦后端被绑到纯 IPv4，"localhost" 先试 ::1 就会得到
// ECONNREFUSED，浏览器看到的是 502 Bad Gateway —— 前端看起来"打开了但没数据"。
// 显式 127.0.0.1 可以彻底避开这个协议族歧义。
const BACKEND = "http://127.0.0.1:8080";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": BACKEND,
      "/healthz": BACKEND,
      "/ops": { target: "http://127.0.0.1:3000", ws: true },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: "./src/test/setup.ts",
    globals: true,
    css: false,
  },
});
