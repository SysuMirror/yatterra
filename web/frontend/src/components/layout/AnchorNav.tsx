import { useEffect, useState } from 'react'
import { cn } from '@/lib/cn'

export interface AnchorNavSection {
  id: string
  label: string
  count?: number
  tone?: 'ok' | 'warn' | 'bad'
}

interface AnchorNavProps {
  sections: AnchorNavSection[]
  onboardingTarget?: string
}

const toneCls = {
  ok: 'text-ink-2',
  warn: 'text-warn',
  bad: 'text-bad',
} as const

/** REPORT/DETAIL 分节导航:lg 竖排、手机横向 chip 条(仅 nav 自身横滚,不波及 body)。
 * scroll-spy 用原生 IntersectionObserver,零新依赖。 */
export default function AnchorNav({ sections, onboardingTarget }: AnchorNavProps) {
  const [active, setActive] = useState<string | null>(null)

  useEffect(() => {
    const els = sections
      .map((s) => document.getElementById(s.id))
      .filter((el): el is HTMLElement => el != null)
    if (els.length === 0) return

    const obs = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) setActive(entry.target.id)
        }
      },
      { rootMargin: '-20% 0px -70% 0px' },
    )
    els.forEach((el) => obs.observe(el))
    return () => obs.disconnect()
  }, [sections])

  return (
    <nav
      aria-label="分节导航"
      data-onboarding-target={onboardingTarget}
      className="flex gap-1 overflow-x-auto text-nowrap overscroll-x-contain lg:flex-col"
    >
      {sections.map((s) => (
        <a
          key={s.id}
          href={`#${s.id}`}
          className={cn(
            'rounded-xs px-2 py-1.5 text-sm text-muted hover:bg-surface-2',
            active === s.id && 'bg-surface-2 text-ink',
          )}
        >
          {s.label}
          {s.count != null && (
            <span className={cn('ml-1.5 text-meta font-mono tnum', s.tone && toneCls[s.tone])}>
              {s.count}
            </span>
          )}
        </a>
      ))}
    </nav>
  )
}
