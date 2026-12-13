import { Search, X } from 'lucide-react'
import { cn } from '@/lib/cn'

interface SearchBarProps {
  value: string
  onChange: (value: string) => void
  placeholder?: string
  className?: string
  onboardingTarget?: string
}

export function SearchBar({ value, onChange, placeholder = '搜索...', className, onboardingTarget }: SearchBarProps) {
  return (
    <div className={cn('relative', className)}>
      <Search size={16} className="absolute left-3.5 top-1/2 -translate-y-1/2 text-muted pointer-events-none" />
      <input
        data-onboarding-target={onboardingTarget}
        data-assistant-control={onboardingTarget ? `search-${onboardingTarget}` : undefined}
        data-assistant-label={onboardingTarget ? placeholder : undefined}
        data-assistant-actions={onboardingTarget ? 'inspect fill' : undefined}
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="w-full pl-10 pr-9 py-2.5 h-9 rounded-xs text-sm border border-line bg-surface-0 placeholder:text-muted focus:outline-none focus:border-accent focus:ring-[3.5px] focus:ring-accent/20 transition-all duration-100"
      />
      {value && (
        <button
          onClick={() => onChange('')}
          className="absolute right-3 top-1/2 -translate-y-1/2 w-5 h-5 rounded-full flex items-center justify-center text-muted hover:text-ink hover:bg-surface-2 transition-colors"
        >
          <X size={12} />
        </button>
      )}
    </div>
  )
}
