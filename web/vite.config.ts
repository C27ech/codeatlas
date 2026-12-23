import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// CodeAtlas Web 工作台：
// - 默认同源 `/api/*`（生产由 Python 后端提供静态文件）；
// - 开发 / 预览时将 /api 代理到本地 8765；
// - VITE_USE_MOCK=1 仅用于显式开启的开发 mock，生产构建默认关闭。
export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8765', changeOrigin: true },
    },
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8765', changeOrigin: true },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    target: 'es2020',
    chunkSizeWarningLimit: 900,
  },
});
