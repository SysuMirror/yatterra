/**
 * Shared loader for classic (non-module) vendored scripts, e.g. the files under
 * /static/vendor served by Flask (socket.io, echarts, …).
 *
 * These are loaded on demand rather than bundled, so a deploy that ships the
 * SPA but forgets the vendored assets shows up here as a 404. `<script>`
 * onerror gives no status, so on failure we probe the URL and surface the HTTP
 * code (or "unreachable") — otherwise the symptom is an opaque
 * "socket.io 加载失败" with no hint that the file is missing on the server.
 */

const pending = new Map<string, Promise<void>>()

/** Load `src` once; concurrent callers share the request. A failure forgets
 * the promise so a remount can retry. */
export function loadScript(src: string): Promise<void> {
  const inflight = pending.get(src)
  if (inflight) return inflight
  const p = new Promise<void>((resolve, reject) => {
    const s = document.createElement('script')
    s.src = src
    s.async = true
    s.dataset.yatterraScript = src
    s.onload = () => resolve()
    s.onerror = () => {
      // No status on <script> errors — ask the server so the message is useful.
      fetch(src, { method: 'HEAD' })
        .then((r) => reject(new Error(`脚本加载失败: ${src} (HTTP ${r.status})`)))
        .catch(() => reject(new Error(`脚本加载失败: ${src} (无法访问)`)))
    }
    document.head.appendChild(s)
  })
  pending.set(src, p)
  p.catch(() => { pending.delete(src) })
  return p
}

/** Load `src`, then return the global it is expected to define. */
export async function loadScriptGlobal<T = any>(src: string, globalName: string): Promise<T> {
  await loadScript(src)
  const value = (globalThis as any)[globalName]
  if (!value) throw new Error(`${src} 已加载但未定义 ${globalName}`)
  return value as T
}
