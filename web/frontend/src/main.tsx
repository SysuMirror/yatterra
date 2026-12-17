// PWA auto-update: reload once when a user-approved new service worker takes control.
// 首次安装 SW 时 controller 从 null 变为有值也会触发 controllerchange,
// 用启动时是否已被控制区分,避免首次访问白刷一次。
const __hadController = !!navigator.serviceWorker?.controller
let __swReloaded = false
navigator.serviceWorker?.addEventListener('controllerchange', () => {
  if (__swReloaded || !__hadController) return
  __swReloaded = true
  location.reload()
})

// A long-lived tab from an old deploy may request a lazy chunk whose hash was
// replaced. Reload once into the current build instead of leaving the route
// broken forever; the sessionStorage timestamp prevents reload loops.
const __chunkReloadKey = 'yatterra:chunk-reload-at'
window.addEventListener('vite:preloadError', (event) => {
  if (!navigator.onLine) return
  const now = Date.now()
  try {
    if (now - Number(sessionStorage.getItem(__chunkReloadKey) || 0) < 30_000) return
    sessionStorage.setItem(__chunkReloadKey, String(now))
  } catch {
    return
  }
  event.preventDefault()
  location.reload()
})

import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router'
import { QueryClient, QueryClientProvider, onlineManager } from '@tanstack/react-query'
import App from './App'
import { ToastContainer } from '@/components/ui/Toast'
import { NetworkStatusBanner } from '@/components/ui/NetworkStatusBanner'
import { SWUpdateNotifier } from '@/components/ui/SWUpdateNotifier'
import { initTheme } from '@/stores/theme'
import { initEditorPrefs } from '@/stores/editorPrefs'
import '@/lib/pwa-install'
import { initPwaEnhancements } from '@/lib/pwa-storage'
import './styles/globals.css'
import './styles/animations.css'

initTheme()
initEditorPrefs()
// 安装后立刻申请持久化存储，并在已授权推送时注册后台角标同步。
void initPwaEnhancements()

onlineManager.setEventListener((setOnline) => {
  const onOnline = () => setOnline(true)
  const onOffline = () => setOnline(false)
  window.addEventListener('online', onOnline)
  window.addEventListener('offline', onOffline)
  return () => {
    window.removeEventListener('online', onOnline)
    window.removeEventListener('offline', onOffline)
  }
})

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      gcTime: 300_000,
      retry: 1,
      refetchOnWindowFocus: false,
      refetchOnReconnect: true,
      networkMode: 'online',
    },
    mutations: { networkMode: 'online' },
  },
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
        <NetworkStatusBanner />
        <ToastContainer />
        <SWUpdateNotifier />
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
)
