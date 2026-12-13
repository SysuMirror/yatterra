import { useEffect } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { X } from 'lucide-react'
import { cn } from '@/lib/cn'
import { Portal } from '@/components/ui/Portal'

type Side = 'left' | 'right'

interface DrawerProps {
  open: boolean
  onClose: () => void
  side?: Side
  title?: string
  width?: string
  children: React.ReactNode
  className?: string
}

const slideVariants = {
  left: {
    initial: { x: '-100%' },
    animate: { x: 0 },
    exit: { x: '-100%' },
  },
  right: {
    initial: { x: '100%' },
    animate: { x: 0 },
    exit: { x: '100%' },
  },
}

export function Drawer({ open, onClose, side = 'right', title, width = 'w-[380px] max-w-[calc(100vw-1.5rem)]', children, className }: DrawerProps) {
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, onClose])

  return (
    <Portal>
      <AnimatePresence>
      {open && (
        <motion.div className="fixed inset-0 z-[var(--z-modal)]" exit={{ pointerEvents: 'none' }}>
          {/* Backdrop */}
          <motion.div
            className="absolute inset-0 bg-black/20 backdrop-blur-sm"
            onClick={onClose}
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
          />

          {/* Panel */}
          <motion.div
            className={cn(
              'absolute top-0 bottom-0 flex flex-col bg-surface-0/90 backdrop-blur-xl shadow-2',
              side === 'left' ? 'left-0 border-r border-line' : 'right-0 border-l border-line',
              width,
              className,
            )}
            variants={slideVariants[side]}
            initial="initial"
            animate="animate"
            exit="exit"
            transition={{ type: 'spring', stiffness: 300, damping: 30 }}
          >
            {/* Header */}
            <div className="flex items-center justify-between px-5 h-14 border-b border-line">
              {title && <h3 className="text-sm font-semibold">{title}</h3>}
              <button
                onClick={onClose}
                className="w-9 h-9 rounded-full flex items-center justify-center text-muted hover:text-ink hover:bg-surface-2 active:bg-surface-3 transition-colors ml-auto"
              >
                <X size={16} />
              </button>
            </div>

            {/* Body */}
            <div className="flex-1 min-h-0 overflow-y-auto overscroll-contain touch-pan-y px-5 py-4">
              {children}
            </div>
          </motion.div>
        </motion.div>
      )}
      </AnimatePresence>
    </Portal>
  )
}
