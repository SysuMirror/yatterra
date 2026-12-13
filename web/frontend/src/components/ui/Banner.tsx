import type { ReactNode } from 'react'
import { AlertTriangle } from 'lucide-react'
import { cn } from '@/lib/cn'

export function StatusBanner({ tone = 'bad', icon, onboardingTarget, className, children, actions }: {
  tone?: 'bad' | 'warn' | 'ok'; icon?: ReactNode; onboardingTarget?: string; className?: string; children: ReactNode; actions?: ReactNode
}) {
  return (
    <div role="alert" data-onboarding-target={onboardingTarget} data-tone={tone} className={cn('alert-strip', className)}>
      {icon ?? <AlertTriangle size={16} className="flex-shrink-0" aria-hidden />}
      <div className="flex items-center gap-3 flex-wrap text-sm font-medium">{children}</div>
      {actions && <div className="alert-strip-actions">{actions}</div>}
    </div>
  )
}
