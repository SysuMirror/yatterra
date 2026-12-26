import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Folder, File, FilePlus, FolderPlus, Trash2, Save, ArrowLeft, RefreshCw, Sparkles, Loader2, Download, Upload, ChevronUp, ChevronDown } from 'lucide-react'
import { formatEpochDatetime } from '@/lib/format'
import { api } from '@/api/client'
import { aiApi } from '@/api/ai'
import { MarkdownContent } from '@/components/ai'
import { Button } from '@/components/ui/Button'
import { Skeleton } from '@/components/ui/Skeleton'
import { CodeEditor } from '@/components/terminal/CodeEditor'
import { useToastStore } from '@/stores/toast'
import { cn } from '@/lib/cn'
import { downloadPodFile, uploadPodFiles } from '@/lib/podDownload'
import { Progress } from '@/components/ui/Progress'

const HOME = '/home/cloud'
/** 与后端 GET files/content 的 head -c 262144 截断上限一致,超过即拒绝编辑 */
const MAX_EDIT_BYTES = 256 * 1024

// ── 预览类型:命中即走 files/raw 由浏览器原生渲染,不读文本 ──────────────
const IMAGE_EXT = /\.(png|jpe?g|gif|webp|svg|bmp|ico|avif|tiff?)$/i
const AUDIO_EXT = /\.(mp3|wav|ogg|oga|opus|flac|m4a|aac|weba)$/i
const VIDEO_EXT = /\.(mp4|webm|ogv|mov|m4v|mkv|avi)$/i
const PDF_EXT = /\.pdf$/i
const HTML_EXT = /\.html?$/i
const MD_EXT = /\.(md|markdown)$/i

type PreviewKind = 'image' | 'audio' | 'video' | 'pdf' | 'html' | 'md' | 'text'
function previewKind(path: string): PreviewKind {
  if (IMAGE_EXT.test(path)) return 'image'
  if (AUDIO_EXT.test(path)) return 'audio'
  if (VIDEO_EXT.test(path)) return 'video'
  if (PDF_EXT.test(path)) return 'pdf'
  if (HTML_EXT.test(path)) return 'html'
  if (MD_EXT.test(path)) return 'md'
  return 'text'
}

/** files/raw 同源直连,响应带会话 cookie,img/audio/video/iframe 均可 */
const rawUrl = (podName: string, path: string) =>
  `/api/pods/${encodeURIComponent(podName)}/files/raw?path=${encodeURIComponent(path)}`

/** 原生预览:图片/音视频/PDF/HTML 交给浏览器,md 走富文本渲染 */
function PreviewHost({ podName, path, kind, content }: {
  podName: string; path: string; kind: PreviewKind; content: string | null
}) {
  const url = rawUrl(podName, path)
  const frame = 'w-full h-[70vh] rounded-xl border-[0.5px] border-black/[0.06] bg-white'
  if (kind === 'image') {
    return (
      <div className="grid place-items-center p-4 min-h-[320px] rounded-xl bg-black/[0.03] border-[0.5px] border-black/[0.06]">
        <img src={url} alt={path} className="max-w-full max-h-[70vh] object-contain" />
      </div>
    )
  }
  if (kind === 'audio') {
    return (
      <div className="grid place-items-center p-6 rounded-xl bg-black/[0.03] border-[0.5px] border-black/[0.06]">
        <audio controls src={url} className="w-full max-w-lg" />
      </div>
    )
  }
  if (kind === 'video') {
    return (
      <div className="grid place-items-center p-2 rounded-xl bg-black/80">
        <video controls src={url} className="max-w-full max-h-[70vh]" />
      </div>
    )
  }
  if (kind === 'pdf') {
    return <iframe src={url} title={path} className={frame} />
  }
  if (kind === 'html') {
    // sandbox 不给 allow-same-origin:预览的 HTML 是 Pod 内任意代码,同源会
    // 拿到平台会话 cookie。opaque origin 挡住它冒充用户。
    return <iframe src={url} title={path} className={frame}
                   sandbox="allow-scripts allow-forms allow-popups" />
  }
  return (
    <div className="rounded-xl border-[0.5px] border-black/[0.06] px-5 py-4 text-sm min-h-[320px]">
      <MarkdownContent content={content ?? ''} />
    </div>
  )
}

interface Entry {
  name: string; path: string; is_dir: boolean; is_exec: boolean
  /** 字节；目录无意义 */
  size?: number
  /** epoch 秒 */
  mtime?: number
  ctime?: number
  /** 创建时间(epoch 秒)；FS 不支持时为 null */
  birth?: number | null
}

type SortKey = 'name' | 'size' | 'mtime' | 'birth'

/** 不定长下载时展示已收字节 */
function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function langOf(name: string): 'javascript' | 'python' | 'json' | 'text' {
  if (/\.json$/i.test(name)) return 'json'
  if (/\.(js|ts|jsx|tsx|html|css|xml)$/i.test(name)) return 'javascript'
  if (/\.py$/i.test(name)) return 'python'
  return 'text'
}

export function FilesTab({ podName }: { podName: string }) {
  const [dir, setDir] = useState(HOME)
  const [openFile, setOpenFile] = useState<string | null>(null)
  const toast = useToastStore((s) => s.add)
  const qc = useQueryClient()

  const { data: listing, isLoading } = useQuery<{ ok: boolean; entries: Entry[]; error: string }>({
    queryKey: ['files', podName, dir],
    queryFn: () => api.get(`/pods/${podName}/files?path=${encodeURIComponent(dir)}`),
    enabled: !openFile,
    staleTime: 5_000,
  })

  const refresh = () => qc.invalidateQueries({ queryKey: ['files', podName] })

  // 列排序（仿资源管理器）：目录恒在前，其余按所选列。默认按名称升序。
  const [sort, setSort] = useState<{ key: SortKey; dir: 'asc' | 'desc' }>({ key: 'name', dir: 'asc' })
  const toggleSort = (key: SortKey) =>
    setSort((s) => (s.key === key ? { key, dir: s.dir === 'asc' ? 'desc' : 'asc' } : { key, dir: 'asc' }))
  const sortedEntries = useMemo(() => {
    const mul = sort.dir === 'asc' ? 1 : -1
    return [...(listing?.entries ?? [])].sort((a, b) => {
      if (a.is_dir !== b.is_dir) return a.is_dir ? -1 : 1
      const r = sort.key === 'name'
        ? a.name.toLowerCase().localeCompare(b.name.toLowerCase())
        : ((a[sort.key] as number | null | undefined) ?? 0) - ((b[sort.key] as number | null | undefined) ?? 0)
      return r * mul
    })
  }, [listing, sort])

  const createEntry = async (type: 'file' | 'dir') => {
    const name = prompt(type === 'dir' ? '新目录名' : '新文件名')
    if (!name?.trim()) return
    try {
      await api.post(`/pods/${podName}/files/create`, { path: `${dir.replace(/\/$/, '')}/${name.trim()}`, type: type === 'dir' ? 'folder' : type })
      toast({ type: 'success', message: `已创建 ${name}` })
      refresh()
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '创建失败' })
    }
  }

  const [downloading, setDownloading] = useState<string | null>(null)
  /** path -> 进度:pct(-1=不定长,看 received 字节) */
  const [dlProgress, setDlProgress] = useState<Record<string, { pct: number; received?: number }>>({})
  const downloadEntry = async (entry: Entry) => {
    setDownloading(entry.path)
    setDlProgress((m) => ({ ...m, [entry.path]: { pct: 0 } }))
    try {
      await downloadPodFile(podName, entry.path, entry.is_dir, (pct, received) => {
        setDlProgress((m) => ({ ...m, [entry.path]: { pct, received } }))
      })
      toast({ type: 'success', message: `已下载 ${entry.name}${entry.is_dir ? '.tar.gz' : ''}` })
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '下载失败' })
    } finally {
      setDownloading(null)
      setDlProgress((m) => {
        const n = { ...m }
        delete n[entry.path]
        return n
      })
    }
  }

  const deleteEntry = async (entry: Entry) => {
    if (!confirm(`删除 ${entry.name}？${entry.is_dir ? '目录内容将一并删除' : ''}`)) return
    try {
      await api.del(`/pods/${podName}/files?path=${encodeURIComponent(entry.path)}`)
      toast({ type: 'success', message: `已删除 ${entry.name}` })
      refresh()
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '删除失败' })
    }
  }

  // 上传:仅 /home/cloud 与 /shared(后端同一白名单,且要求目录可写)
  const canUpload = dir === '/home/cloud' || dir === '/shared' || dir.startsWith('/home/cloud/') || dir.startsWith('/shared/')
  const fileInputRef = useRef<HTMLInputElement>(null)
  const folderInputRef = useRef<HTMLInputElement>(null)
  const [uploading, setUploading] = useState(false)
  const [uploadPct, setUploadPct] = useState<number | null>(null)
  const [uploadCount, setUploadCount] = useState(0)

  const doUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const list = e.target.files
    if (!list?.length) return
    setUploading(true)
    setUploadPct(0)
    setUploadCount(list.length)
    const items = Array.from(list).map((f) => ({
      file: f,
      // 文件夹上传时带相对路径(含子目录),单文件上传就是文件名
      relPath: (f as any).webkitRelativePath || f.name,
    }))
    try {
      const res = await uploadPodFiles(podName, dir, items, (pct) => setUploadPct(pct))
      const n = res?.saved?.length ?? 0
      const skipped = res?.skipped ?? []
      if (n > 0) toast({ type: 'success', message: `已上传 ${n} 个文件${skipped.length ? `，${skipped.length} 个跳过` : ''}` })
      if (skipped.length) toast({ type: 'error', message: `跳过: ${skipped.map((s) => `${s.name}(${s.reason})`).join('、')}` })
      refresh()
    } catch (err: any) {
      toast({ type: 'error', message: err?.message || '上传失败' })
    } finally {
      setUploading(false)
      setUploadPct(null)
      e.target.value = ''
    }
  }

  if (openFile) {
    return <FileEditor podName={podName} path={openFile} onBack={() => setOpenFile(null)} />
  }

  const entries = listing?.entries ?? []
  const crumbs = dir.split('/').filter(Boolean)

  /** 可排序的列头单元格 */
  const SortHead = ({ k, label, className }: { k: SortKey; label: string; className?: string }) => (
    <button
      type="button"
      onClick={() => toggleSort(k)}
      className={cn(
        'flex items-center gap-0.5 hover:text-ink transition-colors',
        sort.key === k && 'text-ink font-medium',
        className,
      )}
    >
      {label}
      {sort.key === k && (sort.dir === 'asc' ? <ChevronUp size={11} /> : <ChevronDown size={11} />)}
    </button>
  )

  return (
    <div>
      {/* Toolbar: breadcrumb + actions */}
      <div className="flex items-center gap-2 mb-3 flex-wrap">
        <button
          onClick={() => setDir(dir === HOME ? '/shared' : HOME)}
          className="text-xs px-2 py-1 rounded-md text-muted hover:text-ink hover:bg-black/[0.05] transition-colors"
          title="切换 /home/cloud 与 /shared"
        >
          <ArrowLeft size={13} className="inline mr-1" />{dir === HOME ? '/shared' : HOME}
        </button>
        <nav data-onboarding-target="pod-files" className="flex items-center gap-1 text-sm font-mono min-w-0 overflow-x-auto" aria-label="目录">
          <button data-ux="ux-files-crumb" className="rounded px-2 text-muted hover:text-ink" onClick={() => setDir('/')}>/</button>
          {crumbs.map((c, i) => (
            <span key={i} className="flex items-center gap-1 whitespace-nowrap">
              <button
                className="rounded px-2 hover:bg-black/[0.05] text-ink-2"
                onClick={() => setDir('/' + crumbs.slice(0, i + 1).join('/'))}
              >
                {c}
              </button>
              {i < crumbs.length - 1 && <span className="text-muted/50">/</span>}
            </span>
          ))}
        </nav>
        <div className="flex-1" />
        <Button variant="secondary" size="sm" onClick={refresh}><RefreshCw size={13} /></Button>
        {canUpload && (
          <>
            <Button variant="secondary" size="sm" disabled={uploading} onClick={() => fileInputRef.current?.click()}>
              {uploading ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />} 上传
            </Button>
            <Button variant="secondary" size="sm" disabled={uploading} onClick={() => folderInputRef.current?.click()}>
              <Upload size={13} /> <span className="hidden sm:inline">上传文件夹</span>
            </Button>
            <input type="file" multiple ref={fileInputRef} onChange={doUpload} className="hidden" />
            <input type="file" multiple ref={folderInputRef} onChange={doUpload} className="hidden"
              {...({ webkitdirectory: '', directory: '' } as any)} />
          </>
        )}
        <Button variant="secondary" size="sm" onClick={() => createEntry('file')}><FilePlus size={13} /> 新文件</Button>
        <Button variant="secondary" size="sm" onClick={() => createEntry('dir')}><FolderPlus size={13} /> 新目录</Button>
      </div>

      {/* 上传进度条 */}
      {uploading && uploadPct != null && (
        <div className="mb-3 px-3 py-2 rounded-lg bg-accent/5 border border-accent/10">
          <div className="flex items-center gap-2 text-xs text-ink-2 mb-1">
            <Upload size={12} className="text-accent" />
            <span className="flex-1 truncate">
              上传中 {Math.round(uploadPct)}%{uploadCount > 1 ? ` (${uploadCount} 个文件)` : ''}
            </span>
            <span className="text-muted">{uploadPct >= 99 ? '服务端落盘中…' : ''}</span>
          </div>
          <Progress value={uploadPct} size="sm" />
        </div>
      )}

      {isLoading ? (
        <div className="space-y-2">{Array.from({ length: 6 }).map((_, i) => <Skeleton key={i} height={32} />)}</div>
      ) : !listing?.ok && listing?.error ? (
        <p className="text-sm text-bad py-8 text-center">{listing.error}</p>
      ) : entries.length === 0 ? (
        <p className="text-sm text-muted py-8 text-center">空目录</p>
      ) : (
        <div className="rounded-xl border-[0.5px] border-black/[0.06] overflow-hidden">
          {/* 列头（仿资源管理器）：点列头排序 */}
          <div className="flex items-center gap-3 px-4 py-1.5 bg-black/[0.02] text-[11px] text-muted border-b border-black/[0.06] select-none">
            <span className="w-[15px] flex-shrink-0" />
            <SortHead k="name" label="名称" className="flex-1 justify-start" />
            <SortHead k="size" label="大小" className="hidden sm:flex w-20 justify-end" />
            <SortHead k="mtime" label="修改时间" className="hidden md:flex w-32 justify-end" />
            <SortHead k="birth" label="创建时间" className="hidden lg:flex w-32 justify-end" />
            <span className="w-[52px] flex-shrink-0" />
          </div>
          <ul>
            {sortedEntries.map((e) => (
              <li
                key={e.path}
                className="px-4 border-b border-black/[0.04] last:border-0 hover:bg-black/[0.02] transition-colors group"
              >
                <div className="flex items-center gap-3 py-2">
                  {e.is_dir
                    ? <Folder size={15} className="text-accent flex-shrink-0" />
                    : <File size={15} className={cn('flex-shrink-0', e.is_exec ? 'text-warn' : 'text-muted')} />}
                  <button
                    className="flex-1 min-w-0 text-left text-sm font-mono truncate hover:text-accent transition-colors"
                    title={e.path}
                    onClick={() => (e.is_dir ? setDir(e.path) : setOpenFile(e.path))}
                  >
                    {e.name}
                  </button>
                  {/* 大小（目录无意义 → —） */}
                  <span className="hidden sm:block w-20 flex-shrink-0 text-right text-xs font-mono text-ink-2 tabular-nums">
                    {e.is_dir ? '—' : fmtBytes(e.size ?? 0)}
                  </span>
                  {/* 修改时间 */}
                  <span className="hidden md:block w-32 flex-shrink-0 text-right text-xs text-muted tabular-nums">
                    {formatEpochDatetime(e.mtime)}
                  </span>
                  {/* 创建时间（FS 不支持则 —） */}
                  <span className="hidden lg:block w-32 flex-shrink-0 text-right text-xs text-muted tabular-nums">
                    {formatEpochDatetime(e.birth)}
                  </span>
                  {downloading === e.path && dlProgress[e.path] && (
                    <span className="flex-shrink-0 text-xs font-mono text-accent tabular-nums">
                      {dlProgress[e.path]!.pct >= 0
                        ? `${Math.round(dlProgress[e.path]!.pct)}%`
                        : `${fmtBytes(dlProgress[e.path]!.received ?? 0)}`}
                    </span>
                  )}
                  <button
                    aria-label={`下载 ${e.name}`}
                    title={e.is_dir ? '打包下载 (tar.gz)' : '下载'}
                    disabled={downloading === e.path}
                    className="show-on-fine-hover flex-shrink-0 p-1.5 rounded-md text-muted hover:text-accent hover:bg-accent/10 transition-all disabled:opacity-40"
                    onClick={() => downloadEntry(e)}
                  >
                    {downloading === e.path
                      ? <Loader2 size={13} className="animate-spin" />
                      : <Download size={13} />}
                  </button>
                  <button
                    aria-label={`删除 ${e.name}`}
                    className="show-on-fine-hover flex-shrink-0 p-1.5 rounded-md text-muted hover:text-bad hover:bg-bad/10 transition-all"
                    onClick={() => deleteEntry(e)}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
                {/* 下载进度条 */}
                {downloading === e.path && dlProgress[e.path] && (
                  <Progress
                    value={Math.max(0, dlProgress[e.path]!.pct)}
                    size="sm"
                    className="pb-2"
                  />
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

function FileEditor({ podName, path, onBack }: { podName: string; path: string; onBack: () => void }) {
  const toast = useToastStore((s) => s.add)
  const [content, setContent] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [aiExplain, setAiExplain] = useState('')
  const [aiLoading, setAiLoading] = useState(false)
  const [previewMode, setPreviewMode] = useState(false)
  const dirty = useRef(false)

  const kind = previewKind(path)
  // 图片/音视频/PDF 恒为原生预览;html/md 可在 编辑↔预览 间切换;其余按文本编辑
  const alwaysPreview = kind === 'image' || kind === 'audio' || kind === 'video' || kind === 'pdf'
  const toggleable = kind === 'html' || kind === 'md'
  const showPreview = alwaysPreview || (previewMode && toggleable)
  const needText = !alwaysPreview

  const handleAiExplain = async () => {
    if (!content) return
    setAiLoading(true)
    setAiExplain('')
    try {
      const res = await aiApi.explain(content.slice(0, 8000))
      setAiExplain(res.content)
    } catch {
      setAiExplain('分析失败')
    } finally {
      setAiLoading(false)
    }
  }

  useEffect(() => {
    if (!needText) { setContent(null); setError(''); return }
    let cancelled = false
    api.get(`/pods/${podName}/files/content?path=${encodeURIComponent(path)}`)
      .then((text: any) => {
        if (cancelled) return
        const t = typeof text === 'string' ? text : (text?.content ?? JSON.stringify(text, null, 2))
        // 后端 head -c 256KB 截断标记;再按字节(而非字符)兜底,防止把截断内容保存回去
        const truncated = text?.truncated === true
        const byteLen = truncated ? Infinity : new TextEncoder().encode(t).length
        if (truncated || byteLen > MAX_EDIT_BYTES) {
          setError('文件超过 256 KB，内容已被截断，为防覆盖丢失已禁止在线编辑')
        } else if (text?.binary) {
          setError('二进制文件不支持在线预览或编辑')
        } else {
          setContent(t)
        }
      })
      .catch((e: any) => !cancelled && setError(e?.message || '读取失败'))
    return () => { cancelled = true }
  }, [podName, path, needText])

  const save = async () => {
    if (content == null) return
    setSaving(true)
    try {
      await api.put(`/pods/${podName}/files/save`, { path, content })
      dirty.current = false
      toast({ type: 'success', message: `已保存 ${path.split('/').pop()}` })
    } catch (e: any) {
      toast({ type: 'error', message: e?.message || '保存失败' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div>
      <div className="flex items-center gap-2 mb-3 flex-wrap">
        <Button variant="secondary" size="sm" onClick={onBack}><ArrowLeft size={13} /> 返回</Button>
        <span className="text-sm font-mono text-ink-2 truncate" title={path}>{path}</span>
        <div className="flex-1" />
        {toggleable && (
          <Button variant="secondary" size="sm" onClick={() => setPreviewMode((m) => !m)}>
            {previewMode ? '编辑源码' : '预览'}
          </Button>
        )}
        {content != null && !showPreview && (
          <button
            onClick={handleAiExplain}
            disabled={aiLoading}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-medium text-accent hover:bg-accent/10 disabled:opacity-40 transition-colors"
          >
            {aiLoading ? <Loader2 size={13} className="animate-spin" /> : <Sparkles size={13} />}
            {aiLoading ? '分析中...' : 'AI 解释'}
          </button>
        )}
        {content != null && !showPreview && (
          <Button size="sm" onClick={save} loading={saving}>
            <Save size={13} /> 保存{dirty.current ? ' *' : ''}
          </Button>
        )}
      </div>
      {aiExplain && !showPreview && (
        <div className="mb-3 p-3 rounded-lg bg-accent/5 border border-accent/10">
          <div className="flex items-center gap-1 mb-1 text-xs font-semibold text-accent"><Sparkles size={12} /> AI 解释</div>
          <MarkdownContent content={aiExplain} />
        </div>
      )}
      {showPreview ? (
        <PreviewHost podName={podName} path={path} kind={kind} content={content} />
      ) : error ? (
        <p className="text-sm text-bad py-8 text-center">{error}</p>
      ) : content == null ? (
        <Skeleton height={400} />
      ) : (
        <div className="rounded-xl overflow-hidden">
          <CodeEditor
            value={content}
            language={langOf(path)}
            onChange={(v) => { setContent(v); dirty.current = true }}
            className="min-h-[480px]"
          />
        </div>
      )}
    </div>
  )
}
