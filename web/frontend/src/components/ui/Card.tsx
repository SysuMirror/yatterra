import { motion, type HTMLMotionProps } from 'framer-motion'
import { cn } from '@/lib/cn'

type Surface = 1 | 2 | 3

interface CardProps extends Omit<HTMLMotionProps<'div'>, 'children'> {
  surface?: Surface
  hover?: boolean
  padding?: 'none' | 'sm' | 'md' | 'lg'
  children: React.ReactNode
}

const surfaces: Record<Surface, string> = {
  1: 'bg-surface-0 shadow-1',
  2: 'bg-surface-2',
  3: 'bg-surface-3',
}

const paddings = {
  none: '',
  sm: 'p-4',
  md: 'p-5',
  lg: 'p-6',
}

export function Card({
  surface = 1,
  hover = false,
  padding = 'md',
  className,
  children,
  ...props
}: CardProps) {
  return (
    <motion.div
      className={cn(
        'rounded-md border border-line',
        surfaces[surface],
        paddings[padding],
        hover && 'cursor-pointer hover:bg-surface-2',
        className,
      )}
      whileTap={hover ? { scale: 0.985 } : undefined}
      transition={{ type: 'spring', stiffness: 400, damping: 25 }}
      {...props}
    >
      {children}
    </motion.div>
  )
}
