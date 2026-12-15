import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// 本机预览用：8080 被其他项目的容器占着，后端临时跑在 18081。
const BACKEND = "http://127.0.0.1:18081";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": BACKEND,
      "/healthz": BACKEND,
      "/readyz": BACKEND,
    },
  },
});
