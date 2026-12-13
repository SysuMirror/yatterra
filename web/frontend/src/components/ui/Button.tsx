import { forwardRef } from 'react'
import { motion, type HTMLMotionProps } from 'framer-motion'
import { cn } from '@/lib/cn'
import { haptic } from '@/lib/haptic'

type Variant = 'primary' | 'secondary' | 'outline' | 'ghost' | 'danger'
type Size = 'sm' | 'md' | 'lg'

interface ButtonProps extends Omit<HTMLMotionProps<'button'>, 'children'> {
  variant?: Variant
  size?: Size
  loading?: boolean
  children: React.ReactNode
}

const variants: Record<Variant, string> = {
  primary:   'text-white bg-accent-solid rounded-xs font-semibold hover:brightness-110 active:brightness-95',
  secondary: 'text-ink bg-surface-2 border border-line rounded-xs hover:bg-surface-3',
  outline:   'text-ink-2 bg-transparent border border-line rounded-xs hover:border-line-strong hover:text-ink',
  ghost:     'text-ink-2 bg-transparent rounded-xs hover:bg-surface-2',
  danger:    'text-white bg-bad rounded-xs font-semibold hover:brightness-110',
}

const sizes: Record<Size, string> = {
  sm: 'px-3 h-7 text-xs gap-1.5',
  md: 'px-4 h-9 text-sm gap-2',
  lg: 'px-5 h-10 text-[15px] gap-2',
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ variant = 'primary', size = 'md', loading, className, children, disabled, ...props }, ref) => (
    <motion.button
      ref={ref}
      className={cn(
        'inline-flex shrink-0 items-center justify-center whitespace-nowrap transition-colors duration-100 select-none',
        'focus-visible:outline-none focus-visible:ring-[3.5px] focus-visible:ring-accent/25',
        variants[variant],
        sizes[size],
        (disabled || loading) && 'opacity-50 pointer-events-none',
        className,
      )}
      disabled={disabled || loading}
      whileTap={!disabled && !loading ? { scale: 0.97 } : undefined}
      transition={{ type: 'spring', stiffness: 400, damping: 15 }}
      onPointerDown={() => haptic(variant === 'danger' ? 'heavy' : 'light')}
      {...props}
    >
      {loading && (
        <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24" fill="none">
          <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="3" />
          <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
        </svg>
      )}
      {children}
    </motion.button>
  ),
)

Button.displayName = 'Button'
