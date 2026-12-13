import type { ReactNode } from 'react'
import { DocHint } from '@/components/domain/DocHint'

interface PageHeaderProps {
  title: string
  description?: string
  count?: string | number
  actions?: ReactNode
  children?: ReactNode
  /** Deep link into /docs: section id + optional item index */
  doc?: { section: string; item?: number; label?: string }
}

export default function PageHeader({ title, description, count, actions, children, doc }: PageHeaderProps) {
  return (
    <div className="mb-6 flex items-end justify-between gap-4 flex-wrap">
      <div className="min-w-0">
        <p className="eyebrow mb-1.5 flex-wrap">
          {description}
          {count !== undefined && count !== '' && (
            <span className="font-mono tnum tracking-normal text-ink-2">{count}</span>
          )}
          {doc && (
            <DocHint onboardingTarget="page-docs" section={doc.section} item={doc.item} label={doc.label ?? '使用文档'} />
          )}
        </p>
        <h1 className="t-serif text-display text-ink">{title}</h1>
      </div>
      {(actions || children) && (
        <div className="flex items-center gap-2 flex-wrap pb-1">
          {actions}
          {children}
        </div>
      )}
    </div>
  )
}
