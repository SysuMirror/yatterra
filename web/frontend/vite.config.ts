import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react-swc'
import tailwindcss from '@tailwindcss/vite'
import { VitePWA } from 'vite-plugin-pwa'
import path from 'path'

const spaOutDir = process.env.SPA_OUT_DIR || '../.spa-staging/manual'

export default defineConfig({
  // CodeMirror extensions carry instanceof checks against shared state objects.
  // Dedupe the whole family so npm/pnpm peer resolution cannot split the graph.
  resolve: {
    dedupe: ['codemirror', '@codemirror/state', '@codemirror/view', '@codemirror/language'],
  },
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      registerType: 'prompt',
      injectRegister: 'auto',
      strategies: 'injectManifest',
      srcDir: 'src',
      filename: 'sw.ts',
      manifest: {
        id: '/',
        name: 'YatTerra',
        short_name: 'YatTerra',
        description: '普适性的技术基础设施',
        lang: 'zh-CN',
        dir: 'ltr',
        theme_color: '#0a84ff',
        background_color: '#070b17',
        display: 'standalone',
        // 桌面安装时优先独立窗口，退到 minimal-ui 而不是回到浏览器标签页
        display_override: ['standalone', 'minimal-ui'],
        orientation: 'any',
        start_url: '/console',
        scope: '/',
        categories: ['education', 'productivity', 'utilities'],
        // 从快捷方式/外部链接启动时复用已有窗口，而不是越开越多
        launch_handler: { client_mode: 'navigate-existing' },
        prefer_related_applications: false,
        handle_links: 'preferred',
        icons: [
          { src: '/icons/icon-48.png', sizes: '48x48', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-72.png', sizes: '72x72', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-96.png', sizes: '96x96', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-128.png', sizes: '128x128', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-512.png', sizes: '512x512', type: 'image/png', purpose: 'any' },
          { src: '/icons/icon-192-maskable.png', sizes: '192x192', type: 'image/png', purpose: 'maskable' },
          { src: '/icons/icon-512-maskable.png', sizes: '512x512', type: 'image/png', purpose: 'maskable' },
        ],
        shortcuts: [
          {
            name: '集群概览',
            short_name: '概览',
            description: '查看集群状态与资源概览',
            url: '/console',
            icons: [{ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }],
          },
          {
            name: '容器管理',
            short_name: 'Pod',
            description: '查看与管理 Pod 容器',
            url: '/pods',
            icons: [{ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }],
          },
          {
            name: '终端',
            short_name: '终端',
            description: '打开 Web 终端',
            url: '/pods',
            icons: [{ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }],
          },
          {
            name: '攻防演练',
            short_name: '攻防',
            description: '安全攻防演练靶场',
            url: '/threat-map',
            icons: [{ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }],
          },
        ],
      },
      injectManifest: {
        globPatterns: ['**/*.{js,css,html,ico,png,svg,ttf,woff2}'],
        // Heavy lazy route chunks are fetched on demand and cached at runtime
        // by the CacheFirst /assets/ rule; precaching them at install time
        // contradicted modulePreload: false and inflated first-visit install.
        globIgnores: [
          '**/reports-*.js',
          '**/docs-*.js',
          '**/scan-*.js',
          '**/ide-*.js',
          '**/ide-*.css',
          '**/vendor-charts-*.js',
          '**/vendor-codemirror-*.js',
          '**/vendor-highlight-*.js',
        ],
      },
    }),
  ],
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8090', changeOrigin: true },
      '/ws': { target: 'ws://127.0.0.1:8090', ws: true },
      '/socket.io': { target: 'ws://127.0.0.1:8090', ws: true },
    },
  },
  build: {
    outDir: spaOutDir,
    emptyOutDir: true,
    sourcemap: false,
    minify: 'terser',
    terserOptions: {
      compress: {
        drop_console: true,
        drop_debugger: true,
      },
    },
    // Disable modulepreload entirely — heavy vendor chunks (charts 411KiB,
    // xterm 332KiB, codemirror 546KiB) should only load on demand via
    // dynamic import, not be eagerly preloaded on every page.
    modulePreload: { polyfill: false },
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            // react-dom must NOT share a chunk name with react/react-router.
            // rolldown hoists the shared React runtime into whichever chunk
            // it merges them into, which dragged the whole recharts subtree
            // (549KiB) into the eagerly-loaded graph. Keeping react-dom in
            // its own chunk keeps react + react-dom eager (~184KiB) and
            // leaves recharts reachable only through React.lazy().
            if (id.includes('/react-dom/'))
              return 'reactdom'
            if (id.includes('/react/') || id.includes('/react-router/'))
              return 'vendor-react'
            if (id.includes('@tanstack/react-query'))
              return 'vendor-tanstack'
            // Heavy UI — loaded ONLY via dynamic import (React.lazy)
            if (id.includes('recharts'))
              return 'vendor-charts'
            if (id.includes('@xterm/'))
              return 'vendor-xterm'
            if (id.includes('framer-motion'))
              return 'vendor-motion'
            // Icons — large package
            if (id.includes('lucide-react'))
              return 'vendor-lucide'
            // Code editor — only used in files/shared/docs
            if (id.includes('codemirror') || id.includes('@codemirror'))
              return 'vendor-codemirror'
            // Syntax highlight — only used in docs/code
            if (id.includes('highlight.js') || id.includes('/highlight.js/'))
              return 'vendor-highlight'
            // Other node_modules (includes zustand, redux, reselect, immer, clsx, etc.)
            return 'vendor-misc'
          }
        },
      },
    },
  },
})
