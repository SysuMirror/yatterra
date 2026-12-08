/**
 * Pod 文件下载:GET /api/pods/<pod>/files/download 拉成 blob 再存盘。
 *
 * 不直接 window.open:错误响应是 JSON(带 error 字段),直接打开会把
 * JSON 当页面显示;fetch 才能拦截 4xx 并 toast 出后端的中文原因
 * (超限/路径不存在等)。Cookie 同源鉴权,无需额外头。
 *
 * onProgress:0-100 百分比;响应没带 Content-Length 时给 -1(不定长,
 * 调用方展示已收字节即可)。
 */
export async function downloadPodFile(
  podName: string,
  path: string,
  isDir: boolean,
  onProgress?: (pct: number, receivedBytes?: number) => void,
): Promise<void> {
  const res = await fetch(
    `/api/pods/${encodeURIComponent(podName)}/files/download?path=${encodeURIComponent(path)}`,
    { credentials: 'same-origin' },
  )
  if (!res.ok) {
    const j = await res.json().catch(() => null)
    throw new Error(j?.error || `下载失败 (HTTP ${res.status})`)
  }
  let blob: Blob
  const total = Number(res.headers.get('Content-Length') || 0)
  if (onProgress && res.body && total > 0) {
    // 流式读:边收边报进度,收完再拼 blob
    const reader = res.body.getReader()
    const chunks: Uint8Array[] = []
    let received = 0
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      chunks.push(value)
      received += value.length
      // 卡在 99:收完还有拼 blob/存盘一步,别提前报满
      onProgress(Math.min(99, (received / total) * 100), received)
    }
    blob = new Blob(chunks as BlobPart[], { type: res.headers.get('Content-Type') || 'application/octet-stream' })
    onProgress(100, received)
  } else if (onProgress && res.body) {
    // 无 Content-Length:不定长,只报已收字节
    const reader = res.body.getReader()
    const chunks: Uint8Array[] = []
    let received = 0
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      chunks.push(value)
      received += value.length
      onProgress(-1, received)
    }
    blob = new Blob(chunks as BlobPart[], { type: res.headers.get('Content-Type') || 'application/octet-stream' })
    onProgress(100, received)
  } else {
    blob = await res.blob()
  }
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  // 目录后端打的是 tar.gz,文件名补后缀;单文件用原名
  const base = path.split('/').pop() || 'download'
  a.download = isDir ? `${base}.tar.gz` : base
  document.body.appendChild(a)
  a.click()
  a.remove()
  URL.revokeObjectURL(url)
}

export interface UploadItem {
  file: File
  /** 相对目标目录的路径,文件夹上传时含子目录 */
  relPath: string
}

export interface UploadResult {
  ok: boolean
  saved: string[]
  skipped: { name: string; reason: string }[]
}

/**
 * Pod 文件/文件夹上传。用 XHR 而非 fetch:只有 XHR 的 upload 事件
 * 能拿到发送进度。CSRF 头与 apiFetch 同源(client.getCsrfToken)。
 */
export function uploadPodFiles(
  podName: string,
  dir: string,
  items: UploadItem[],
  onProgress?: (pct: number) => void,
): Promise<UploadResult> {
  return new Promise((resolve, reject) => {
    const fd = new FormData()
    fd.append('path', dir)
    for (const it of items) {
      fd.append('files', it.file)
      fd.append('paths', it.relPath)
    }
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `/api/pods/${encodeURIComponent(podName)}/files/upload`)
    xhr.withCredentials = true
    xhr.responseType = 'json'
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress((e.loaded / e.total) * 100)
    }
    // 发完了但服务端还在逐个落盘:停在 99,等响应回来再算 100
    xhr.upload.onload = () => onProgress?.(99)
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        onProgress?.(100)
        resolve(xhr.response as UploadResult)
      } else {
        reject(new Error(xhr.response?.error || `上传失败 (HTTP ${xhr.status})`))
      }
    }
    xhr.onerror = () => reject(new Error('网络错误,上传中断'))
    import('../api/client').then(({ getCsrfToken }) =>
      getCsrfToken().then((token) => {
        if (token) xhr.setRequestHeader('X-CSRF-Token', token)
        xhr.send(fd)
      }),
    ).catch(reject)
  })
}
