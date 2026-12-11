import { defineConfig } from "vite";

export default defineConfig({
  root: "kamten_ui",
  server: {
    host: "127.0.0.1",
    port: 5176,
    strictPort: true,
    cors: false,
    proxy: {
      // 保留 Host 和 Origin，后端据此校验请求来源。
      "/api": { target: "http://127.0.0.1:8766", changeOrigin: false },
    },
  },
  build: {
    outDir: "../dist",
    emptyOutDir: true,
  },
});
