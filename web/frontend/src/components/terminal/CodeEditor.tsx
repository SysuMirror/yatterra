import { useEffect, useRef, useState } from 'react'
import { EditorView, basicSetup } from 'codemirror'
import { Compartment } from '@codemirror/state'
import { oneDark } from '@codemirror/theme-one-dark'
import { useThemeStore } from '@/stores/theme'
import { javascript } from '@codemirror/lang-javascript'
import { python } from '@codemirror/lang-python'
import { Sparkles, Loader2 } from 'lucide-react'
import { aiApi } from '@/api/ai'
import { MarkdownContent } from '@/components/ai'

const lightTheme = EditorView.theme({
  '&': { color: 'var(--ink)', backgroundColor: 'var(--surface-4)' },
  '.cm-content': { caretColor: 'var(--accent-solid)' },
  '.cm-gutters': { color: 'var(--muted-foreground)', backgroundColor: 'var(--surface-4)', borderColor: 'var(--line)' },
  '.cm-activeLineGutter': { backgroundColor: 'color-mix(in srgb, var(--ink) 6%, transparent)' },
  '.cm-activeLine': { backgroundColor: 'color-mix(in srgb, var(--ink) 4%, transparent)' },
  '.cm-selectionBackground, &.cm-focused .cm-selectionBackground': { backgroundColor: 'rgba(0,113,227,.2)' },
  '.cm-cursor': { borderLeftColor: 'var(--accent-solid)' },
  '.cm-tooltip': { color: 'var(--ink)', backgroundColor: 'var(--surface-1)', borderColor: 'var(--line)' },
  '.cm-panels': { color: 'var(--ink-soft)', backgroundColor: 'var(--surface-2)' },
})

interface CodeEditorProps {
  value: string
  language?: 'javascript' | 'python' | 'json' | 'text'
  readOnly?: boolean
  onChange?: (value: string) => void
  className?: string
}

const langExtensions: Record<string, any> = {
  javascript: javascript(),
  python: python(),
  json: javascript(),
  text: [],
}

export function CodeEditor({ value, language = 'text', readOnly = false, onChange, className }: CodeEditorProps) {
  const containerRef = useRef<HTMLDivElement>(null)
  const viewRef = useRef<EditorView | null>(null)
  const themeCompartment = useRef(new Compartment())
  const dark = useThemeStore((s) => s.resolved === 'dark')
  const [aiTip, setAiTip] = useState('')
  const [aiLoading, setAiLoading] = useState(false)

  const handleAiExplain = async () => {
    if (aiTip) { setAiTip(''); return }
    if (!value.trim()) return
    setAiLoading(true)
    try {
      const res = await aiApi.explain(value.slice(0, 8000))
      setAiTip(res.content)
    } catch {
      setAiTip('分析失败')
    } finally {
      setAiLoading(false)
    }
  }

  useEffect(() => {
    if (!containerRef.current) return

    const view = new EditorView({
      doc: value,
      extensions: [
        basicSetup,
        langExtensions[language] || [],
        themeCompartment.current.of([dark ? oneDark : lightTheme]),
        EditorView.editable.of(!readOnly),
        onChange ? EditorView.updateListener.of((update) => {
          if (update.docChanged) onChange(update.state.doc.toString())
        }) : [],
      ],
      parent: containerRef.current,
    })

    viewRef.current = view

    return () => view.destroy()
  }, [language, readOnly])

  useEffect(() => {
    viewRef.current?.dispatch({
      effects: themeCompartment.current.reconfigure(dark ? oneDark : lightTheme),
    })
  }, [dark])

  // Update content when value changes externally
  useEffect(() => {
    const view = viewRef.current
    if (!view) return
    const current = view.state.doc.toString()
    if (current !== value) {
      view.dispatch({
        changes: { from: 0, to: current.length, insert: value },
      })
    }
  }, [value])

  return (
    <div className="relative">
      <div ref={containerRef} className={className} />
      {readOnly && value.trim() && (
        <button
          onClick={handleAiExplain}
          disabled={aiLoading}
          className="absolute top-2 right-2 z-10 inline-flex items-center gap-1 px-2 py-1 rounded-lg text-xs font-medium text-ink bg-surface-1/90 border border-line hover:bg-surface-2 disabled:opacity-40 transition-colors backdrop-blur-sm"
        >
          {aiLoading ? <Loader2 size={12} className="animate-spin" /> : <Sparkles size={12} />}
          AI 解释
        </button>
      )}
      {aiTip && (
        <div className="mt-2 p-3 rounded-lg bg-accent/5 border border-accent/10 max-h-60 overflow-y-auto">
          <div className="flex items-center gap-1 mb-1 text-[10px] font-semibold text-accent"><Sparkles size={9} /> AI 解释</div>
          <MarkdownContent content={aiTip} size="xs" />
        </div>
      )}
    </div>
  )
}
