import { useEffect, useRef } from 'react'
import { basicSetup } from 'codemirror'
import { EditorView } from '@codemirror/view'
import { javascript } from '@codemirror/lang-javascript'
import { oneDark } from '@codemirror/theme-one-dark'
import { TerminalSquare } from 'lucide-react'

/** Decorative, read-only workspace manifest with real CodeMirror highlighting. */
export function WorkspacePreview({ name, image }: { name: string; image?: string }) {
  const host = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!host.current) return
    const doc = `// Workspace ready\nexport default {\n  name: ${JSON.stringify(name)},\n  image: ${JSON.stringify(image || 'custom')},\n  workspace: '/home/cloud',\n  terminal: 'persistent',\n  ready: true,\n}\n`
    const view = new EditorView({
      doc, parent: host.current,
      extensions: [
        basicSetup,
        oneDark,
        javascript(),
        EditorView.editable.of(false),
        EditorView.lineWrapping,
        EditorView.theme({ '&': { fontSize: '12px', background: 'transparent' }, '.cm-scroller': { fontFamily: 'var(--ide-mono)' } }),
      ],
    })
    view.contentDOM.setAttribute('aria-hidden', 'true')
    view.contentDOM.tabIndex = -1
    return () => view.destroy()
  }, [name, image])

  return (
    <div className="overflow-hidden rounded-xl border border-white/10 bg-[#0d1117] shadow-2xl shadow-black/30" aria-hidden="true">
      <div className="flex h-10 items-center gap-2 border-b border-white/[0.07] bg-white/[0.025] px-4">
        <div className="flex gap-1.5"><i className="size-2.5 rounded-full bg-[#ff5f57]" /><i className="size-2.5 rounded-full bg-[#febc2e]" /><i className="size-2.5 rounded-full bg-[#28c840]" /></div>
        <span className="ml-2 font-mono text-[11px] text-white/40">workspace.config.js</span>
        <TerminalSquare size={13} className="ml-auto text-emerald-400/70" />
      </div>
      <div ref={host} className="h-[236px] overflow-hidden [&_.cm-gutters]:bg-transparent" />
      <div className="flex items-center justify-between border-t border-white/[0.07] px-4 py-2 font-mono text-[10px] text-white/35">
        <span>JavaScript · UTF-8</span><span className="text-emerald-400/80">● Connected</span>
      </div>
    </div>
  )
}
