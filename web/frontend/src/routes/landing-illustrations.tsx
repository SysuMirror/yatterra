import { useEffect, useState, type CSSProperties, type ReactNode } from 'react'
import { useReducedMotion } from 'framer-motion'
import { useLandingCopy } from './landing.i18n'

const INK = '#f4f4f5'
const MUTED = '#a1a1aa'
const LINE = 'rgba(255,255,255,.22)'
const PAPER = 'rgba(255,255,255,.045)'
const HOLE = '#0c0c0e'

function bodyFill(ink: string) {
  return ink === INK ? 'rgba(244,244,245,.42)' : 'rgba(161,161,170,.2)'
}

function chipFill(ink: string) {
  return ink === INK ? 'rgba(244,244,245,.88)' : 'rgba(161,161,170,.5)'
}

function useMotionHold() {
  const reduce = useReducedMotion()
  const [held, setHeld] = useState(false)
  useEffect(() => {
    const root = document.querySelector('.terra-landing')
    if (!root) return
    const read = () => setHeld(root.getAttribute('data-paused') === 'true')
    read()
    const obs = new MutationObserver(read)
    obs.observe(root, { attributes: true, attributeFilter: ['data-paused'] })
    return () => obs.disconnect()
  }, [])
  return Boolean(reduce) || held
}

function useCycle(count: number) {
  const hold = useMotionHold()
  const [index, setIndex] = useState(0)
  const [paused, setPaused] = useState(false)
  useEffect(() => {
    if (hold || paused || count < 2) return
    const id = window.setInterval(() => setIndex(value => (value + 1) % count), 3800)
    return () => window.clearInterval(id)
  }, [count, paused, hold])
  const choose = (next: number) => {
    setIndex(next)
    setPaused(true)
  }
  return { index, choose, setPaused }
}

function route(x1: number, y1: number, x2: number, y2: number) {
  const mid = (x1 + x2) / 2
  const h = x2 >= x1 ? 1 : -1
  const v = y2 >= y1 ? 1 : -1
  const r = Math.min(12, Math.abs(y2 - y1) / 2, Math.abs(x2 - x1) / 2)
  if (r < 1) return `M ${x1} ${y1} H ${x2}`
  return `M ${x1} ${y1} H ${mid - h * r} Q ${mid} ${y1} ${mid} ${y1 + v * r} V ${y2 - v * r} Q ${mid} ${y2} ${mid + h * r} ${y2} H ${x2}`
}

function FlowDot({ d, active }: { d: string; active: boolean }) {
  const reduce = useReducedMotion()
  if (!active || reduce) return null
  return <circle r="2.2" fill={INK} className="terra-flow-dot" style={{ offsetPath: `path('${d}')` }} />
}

function charWidth(ch: string, size: number) {
  const code = ch.codePointAt(0) ?? 0
  if (code >= 0x2e80) return size
  if (ch === ' ') return size * 0.34
  if ('iljI.,\'|:;·’.'.includes(ch)) return size * 0.32
  if ('MW@#%&'.includes(ch)) return size * 0.9
  if (ch >= 'A' && ch <= 'Z') return size * 0.7
  if (ch === 'm' || ch === 'w') return size * 0.82
  return size * 0.56
}

function textWidth(text: string, size: number) {
  let width = 0
  for (const ch of text) width += charWidth(ch, size)
  return width
}

function wrapText(text: string, size: number, maxWidth: number) {
  const tokens = text.match(/[\u2e80-\u9fff\u3000-\u303f\uff00-\uffef]|[^\s\u2e80-\u9fff\u3000-\u303f\uff00-\uffef]+|\s+/g) ?? [text]
  const lines: string[] = []
  let line = ''
  const commit = () => {
    const trimmed = line.replace(/\s+$/g, '')
    if (trimmed) lines.push(trimmed)
    line = ''
  }
  for (const token of tokens) {
    if (/^\s+$/.test(token)) {
      if (line && textWidth(`${line} `, size) <= maxWidth) line += ' '
      continue
    }
    if (textWidth(line + token, size) <= maxWidth) {
      line += token
      continue
    }
    if (line) commit()
    if (textWidth(token, size) <= maxWidth) {
      line = token
      continue
    }
    let buf = ''
    for (const ch of token) {
      if (buf && textWidth(buf + ch, size) > maxWidth) {
        lines.push(buf)
        buf = ch
      } else buf += ch
    }
    line = buf
  }
  commit()
  return lines.length ? lines : ['']
}

function Lines({ x, y, text, size, width, fill, anchor = 'start', leading }: {
  x: number
  y: number
  text: string
  size: number
  width: number
  fill: string
  anchor?: 'start' | 'middle' | 'end'
  leading?: number
}) {
  const lines = wrapText(text, size, width)
  const gap = leading ?? Math.round(size * 1.25)
  return (
    <text className="terra-label" fill={fill} stroke="none" fontSize={size} textAnchor={anchor} style={{ fontFamily: 'inherit' }}>
      {lines.map((line, item) => <tspan key={`${item}-${line}`} x={x} dy={item === 0 ? 0 : gap} y={item === 0 ? y : undefined}>{line}</tspan>)}
    </text>
  )
}

function Ticks({ x, y, w, h, ink }: { x: number; y: number; w: number; h: number; ink: string }) {
  const a = 7
  const b = 5
  return (
    <path
      stroke={ink}
      strokeWidth="1"
      fill="none"
      d={`M${x + b} ${y + b + a}V${y + b}H${x + b + a}M${x + w - b - a} ${y + b}H${x + w - b}V${y + b + a}M${x + w - b} ${y + h - b - a}V${y + h - b}H${x + w - b - a}M${x + b + a} ${y + h - b}H${x + b}V${y + h - b - a}`}
    />
  )
}

function grid(ink: string, x: number, y: number, cols: number, rows: number, w: number, h: number, gap: number) {
  const nodes = []
  for (let row = 0; row < rows; row++) {
    for (let col = 0; col < cols; col++) {
      nodes.push(<rect key={`${x}-${col}-${row}`} x={x + col * (w + gap)} y={y + row * (h + gap)} width={w} height={h} rx="1.4" fill={chipFill(ink)} stroke="none" />)
    }
  }
  return nodes
}

function screws(ink: string, points: Array<[number, number]>) {
  return points.map(([cx, cy], item) => <circle key={item} cx={cx} cy={cy} r="1.7" fill={ink} stroke="none" />)
}

export function OrbitMark({ r = 24, accent = INK, className, style }: { r?: number; accent?: string; bright?: boolean; className?: string; style?: CSSProperties; filter?: string }) {
  return (
    <g className={className} style={style} stroke={accent} fill="none" strokeWidth={Math.max(1.35, r * 0.09)}>
      <circle r={r * 0.92} />
      <circle r={r * 0.62} strokeDasharray="1.5 2.4" />
      <path d={`M ${-r * 0.62} 0 H ${r * 0.62} M 0 ${-r * 0.62} V ${r * 0.62}`} strokeOpacity=".55" />
      <circle r={r * 0.14} fill={accent} stroke="none" />
      <circle cx={r * 0.48} cy={-r * 0.36} r={r * 0.07} fill={accent} stroke="none" />
    </g>
  )
}

function quietFill(on: boolean) {
  return on ? INK : 'rgba(244,244,245,.18)'
}

function quietMark(on: boolean) {
  return on ? 'rgba(12,12,14,.28)' : 'rgba(244,244,245,.55)'
}

function MachineGlyph({ kind, on }: { kind: number; on: boolean }) {
  const fill = quietFill(on)
  const mark = quietMark(on)
  if (kind === 0) {
    return (
      <g stroke="none">
        <rect x="0" y="12" width="48" height="80" rx="8" fill={fill} />
        <rect x="10" y="26" width="28" height="7" rx="2" fill={mark} />
        <rect x="10" y="42" width="28" height="7" rx="2" fill={mark} />
        <rect x="10" y="58" width="28" height="7" rx="2" fill={mark} />
        <rect x="56" y="32" width="52" height="34" rx="8" fill={mark} />
      </g>
    )
  }
  if (kind === 1) {
    return (
      <g stroke="none">
        <rect x="4" y="78" width="104" height="14" rx="4" fill={fill} />
        <rect x="8" y="40" width="26" height="38" rx="4" fill={fill} />
        <rect x="40" y="14" width="32" height="64" rx="4" fill={on ? INK : 'rgba(244,244,245,.32)'} />
        <rect x="78" y="50" width="26" height="28" rx="4" fill={fill} />
      </g>
    )
  }
  if (kind === 2) {
    return (
      <g stroke="none">
        <rect x="36" y="0" width="40" height="16" rx="4" fill={mark} />
        <rect x="4" y="28" width="104" height="64" rx="10" fill={fill} />
        <rect x="18" y="44" width="28" height="28" rx="6" fill={mark} />
        <rect x="56" y="48" width="36" height="8" rx="2" fill={mark} />
        <rect x="56" y="64" width="24" height="8" rx="2" fill={mark} />
      </g>
    )
  }
  if (kind === 3) {
    return (
      <g stroke="none">
        <rect x="8" y="18" width="14" height="72" rx="4" fill={fill} />
        <rect x="90" y="18" width="14" height="72" rx="4" fill={fill} />
        <rect x="8" y="18" width="96" height="16" rx="4" fill={fill} />
        <rect x="26" y="48" width="60" height="12" rx="4" fill={mark} />
      </g>
    )
  }
  if (kind === 4) {
    return (
      <g stroke="none">
        {[0, 1, 2].map(item => (
          <rect key={item} x={8 + item * 4} y={6 + item * 30} width={96 - item * 8} height="22" rx="6" fill={item === 1 ? mark : fill} />
        ))}
      </g>
    )
  }
  return (
    <g stroke="none">
      <rect x="16" y="4" width="80" height="88" rx="18" fill={fill} />
      {[18, 32, 22, 40].map((bar, item) => (
        <rect key={item} x={30 + item * 14} y={68 - bar} width="8" height={bar} rx="2" fill={mark} />
      ))}
    </g>
  )
}

function Fit({ below, wide, stack }: { below: 640 | 700 | 760 | 980 | 1080; wide: ReactNode; stack: ReactNode }) {
  return (
    <div className={`terra-fit terra-fit-${below}`}>
      <div className="terra-fit-wide">{wide}</div>
      <div className="terra-fit-stack">{stack}</div>
    </div>
  )
}

function HeroHits({ w, h, boxes, nodes, index, onChoose }: { w: number; h: number; boxes: Array<{ x: number; y: number; w: number; h: number }>; nodes: Array<{ title: string; body: string }>; index: number; onChoose: (item: number) => void }) {
  return (
    <div className="terra-hero-overlay">
      {nodes.map((node, item) => {
        const box = boxes[item]!
        return (
          <button
            key={node.title}
            type="button"
            className={`terra-fig-hit${item === index ? ' is-active' : ''}`}
            aria-label={`${node.title}，${node.body}`}
            aria-pressed={item === index}
            onClick={() => onChoose(item)}
            style={{ left: `${box.x / w * 100}%`, top: `${box.y / h * 100}%`, width: `${box.w / w * 100}%`, height: `${box.h / h * 100}%` }}
          />
        )
      })}
    </div>
  )
}

function HeroBoard({ stack, index, nodes, core, onChoose }: { stack: boolean; index: number; nodes: Array<{ title: string; body: string }>; core: string; onChoose: (item: number) => void }) {
  if (!stack) {
    const w = 720
    const h = 248
    const slot = 118
    const xOf = (item: number) => 6 + item * slot
    const cx = (item: number) => xOf(item) + 59
    const path = `M ${cx(index)} 128 H 360`
    const boxes = nodes.map((_, item) => ({ x: xOf(item), y: 0, w: slot, h }))
    return (
      <div className="terra-hero-stage">
        <svg viewBox={`0 0 ${w} ${h}`} className="terra-hero-svg" aria-hidden="true">
          <rect x="16" y="116" width="688" height="24" rx="12" fill="rgba(244,244,245,.16)" stroke="none" />
          <path d={path} stroke={HOLE} strokeWidth="3" fill="none" />
          <FlowDot d={path} active />
          {nodes.map((node, item) => {
            const on = item === index
            const x = xOf(item)
            const underWord = cx(item) > 286 && cx(item) < 434
            return (
              <g key={node.title}>
                <g transform={`translate(${x + 3} 4)`}>
                  <MachineGlyph kind={item} on={on} />
                </g>
                {!underWord && <rect x={cx(item) - 5} y="96" width="10" height="24" rx="4" fill={on ? INK : 'rgba(244,244,245,.16)'} stroke="none" />}
                <Lines x={cx(item)} y={172} text={node.title} size={15} width={110} fill={on ? INK : MUTED} anchor="middle" />
                <Lines x={cx(item)} y={198} text={node.body} size={14} width={110} fill={MUTED} anchor="middle" />
              </g>
            )
          })}
          <rect x="286" y="104" width="148" height="48" rx="14" fill={INK} stroke="none" />
          <Lines x={360} y={133} text={core} size={16} width={128} fill={HOLE} anchor="middle" />
        </svg>
        <HeroHits w={w} h={h} boxes={boxes} nodes={nodes} index={index} onChoose={onChoose} />
      </div>
    )
  }
  const w = 320
  const h = 108
  const slot = 52
  const xOf = (item: number) => 6 + item * slot
  const start = xOf(index) + 22
  const chipL = 112
  const chipR = 208
  const path = start < chipL - 8 ? `M ${start} 78 H ${chipL - 4}` : start > chipR + 8 ? `M ${chipR + 4} 78 H ${start}` : ''
  const boxes = nodes.map((_, item) => ({ x: xOf(item), y: 0, w: slot, h }))
  return (
    <div className="terra-hero-stage">
      <svg viewBox={`0 0 ${w} ${h}`} className="terra-hero-svg" aria-hidden="true">
        <rect x="8" y="70" width="304" height="16" rx="8" fill="rgba(244,244,245,.16)" stroke="none" />
        {path && <path d={path} stroke={HOLE} strokeWidth="2.5" fill="none" />}
        {path && <FlowDot d={path} active />}
        {nodes.map((node, item) => {
          const on = item === index
          return (
            <g key={node.title} transform={`translate(${xOf(item)} 6) scale(0.42)`}>
              <MachineGlyph kind={item} on={on} />
            </g>
          )
        })}
        <rect x="112" y="60" width="96" height="36" rx="12" fill={INK} stroke="none" />
        <Lines x={160} y={83} text={core} size={15} width={84} fill={HOLE} anchor="middle" />
      </svg>
      <HeroHits w={w} h={h} boxes={boxes} nodes={nodes} index={index} onChoose={onChoose} />
    </div>
  )
}

export function NetworkIllustration() {
  const c = useLandingCopy()
  const nodes = c.illus.hero.nodes
  const { index, choose, setPaused } = useCycle(nodes.length)
  const active = nodes[index]!
  return (
    <figure className="terra-hero-fig" aria-label={c.illus.networkAria} onMouseEnter={() => setPaused(true)} onFocus={() => setPaused(true)}>
      <Fit
        below={700}
        wide={<HeroBoard stack={false} index={index} nodes={nodes} core={c.illus.hero.core} onChoose={choose} />}
        stack={<HeroBoard stack index={index} nodes={nodes} core={c.illus.hero.core} onChoose={choose} />}
      />
      <div className="terra-stepper" role="group" aria-label={c.illus.networkAria}>
        {nodes.map((node, item) => (
          <button key={node.title} type="button" className={item === index ? 'is-active' : ''} aria-pressed={item === index} onClick={() => choose(item)}>
            <i>{String(item + 1).padStart(2, '0')}</i>
            {node.title}
          </button>
        ))}
      </div>
      <figcaption>
        <span>{c.illus.hero.hint}</span>
        <p>{active.detail}</p>
      </figcaption>
    </figure>
  )
}

function LayerArt({ layer, step, ink }: { layer: number; step: number; ink: string }) {
  if (layer === 0 && step === 0) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="0" y="18" width="70" height="64" />
        <rect x="210" y="18" width="70" height="64" />
        {grid(ink, 8, 26, 3, 3, 14, 12, 4)}
        {grid(ink, 218, 26, 3, 3, 14, 12, 4)}
        <path d="M70 50 H108 M172 50 H210" />
        <path d="M108 34 H172 V66 H108 Z" fill={HOLE} />
        {[0, 1, 2, 3, 4].map(item => <path key={item} d={`M ${116 + item * 12} 34 v6 M ${116 + item * 12} 60 v6`} />)}
        <path d="M116 50 H164" strokeDasharray="2 3" />
      </g>
    )
  }
  if (layer === 0 && step === 1) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="0" y="8" width="54" height="88" rx="2" />
        <path d="M0 22 H54 M0 78 H54" />
        <circle cx="27" cy="48" r="10" fill={HOLE} />
        <circle cx="27" cy="48" r="3.2" fill={ink} stroke="none" />
        <rect x="70" y="22" width="78" height="52" rx="3" />
        <rect x="78" y="30" width="22" height="22" fill={HOLE} />
        <path d="M108 34 H140 M108 42 H132 M108 50 H140 M108 62 H124" />
        {[0, 1, 2].map(item => (
          <g key={item}>
            <path d={`M164  ${30 + item * 22} H250`} />
            <rect x="250" y={20 + item * 22} width="28" height="16" rx="2" />
          </g>
        ))}
      </g>
    )
  }
  if (layer === 0) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="96" y="28" width="88" height="48" rx="3" />
        {grid(ink, 104, 36, 4, 2, 14, 14, 4)}
        {[0, 1, 2].map(item => (
          <g key={item}>
            <rect x="0" y={8 + item * 32} width="64" height="22" rx="2" />
            <path d={`M64 ${19 + item * 32} H96`} />
            <path d={`M8 ${19 + item * 32} H48`} />
          </g>
        ))}
        <path d="M184 52 H220" />
        <rect x="220" y="36" width="58" height="32" rx="2" fill={HOLE} />
        <path d="M228 48 H270 M228 56 H258" />
      </g>
    )
  }
  if (layer === 1 && step === 0) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="70" y="0" width="140" height="22" rx="2" />
        <path d="M82 11 H198" />
        {[[0, 36], [150, 36], [0, 74], [150, 74], [75, 54]].map(([x, y], item) => (
          <g key={item}>
            <rect x={x} y={y} width="70" height="26" rx="2" />
            <circle cx={x! + 10} cy={y! + 13} r="3.2" fill={ink} stroke="none" />
            <path d={`M ${x! + 20} ${y! + 13} H ${x! + 58}`} />
          </g>
        ))}
        <path d="M70 49 V36 H140 M210 49 V36 H180 M70 74 H140 V67 M210 74 H180 V67" />
      </g>
    )
  }
  if (layer === 1 && step === 1) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="36" y="8" width="208" height="88" rx="3" />
        <path d="M36 20 H244 M36 84 H244" />
        {screws(ink, [[44, 14], [236, 14], [44, 90], [236, 90]])}
        {grid(ink, 52, 28, 8, 4, 16, 11, 5)}
        <path d="M8 28 H36 M8 76 H36 M244 28 H272 M244 76 H272" />
        <path d="M14 24 V32 M14 72 V80 M266 24 V32 M266 72 V80" />
      </g>
    )
  }
  if (layer === 1) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        {[0, 1, 2].map(item => (
          <g key={item} transform={`translate(${item * 96} 16)`}>
            <rect width="80" height="72" rx="3" strokeDasharray={item === 0 ? '3 3' : undefined} />
            {grid(ink, 8, 10, 3, item + 1, 16, 12, 4)}
            <path d="M8 62 H72" />
          </g>
        ))}
      </g>
    )
  }
  if (layer === 2 && step === 0) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        {[0, 1, 2].map(item => (
          <g key={item} transform={`translate(${18 + item * 10} ${8 + item * 18})`}>
            <rect width="150" height="16" rx="2" />
            <path d="M8 8 H120" />
          </g>
        ))}
        <path d="M168 48 H210" />
        <rect x="210" y="24" width="64" height="52" rx="3" />
        <circle cx="242" cy="50" r="10" fill={HOLE} />
        <path d="M236 50 H248 M242 44 V56" />
      </g>
    )
  }
  if (layer === 2 && step === 1) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="96" y="28" width="88" height="48" rx="4" />
        <circle cx="140" cy="52" r="8" fill={HOLE} />
        <path d="M134 52 H146 M140 46 V58" />
        <rect x="0" y="16" width="64" height="28" rx="2" />
        <rect x="0" y="60" width="64" height="28" rx="2" />
        <rect x="216" y="16" width="64" height="28" rx="2" />
        <rect x="216" y="60" width="64" height="28" rx="2" />
        <path d="M64 30 H96 M64 74 H96 M184 30 H216 M184 74 H216" />
        {([[8, 26], [8, 70], [224, 26], [224, 70]] as const).map(([x, y], item) => <path key={item} d={`M ${x} ${y} H ${x + 40}`} />)}
      </g>
    )
  }
  if (layer === 2) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="8" y="30" width="90" height="44" rx="3" />
        <path d="M98 44 H130 M98 60 H130" />
        {[0, 1, 2, 3].map(pin => <circle key={pin} cx={112} cy={36 + pin * 10} r="1.6" fill={ink} stroke="none" />)}
        <rect x="130" y="22" width="90" height="60" rx="3" />
        {grid(ink, 140, 32, 4, 3, 14, 12, 4)}
        <path d="M220 52 H250" />
        <rect x="250" y="36" width="28" height="32" rx="2" fill={HOLE} />
      </g>
    )
  }
  if (layer === 3 && step === 0) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <path d="M108 28 V16 H172 V28" />
        <rect x="88" y="28" width="104" height="64" rx="3" />
        <path d="M128 48 H152 V68 H128 Z" fill={HOLE} />
        <path d="M140 48 V40" />
        {[0, 1, 2].map(item => <path key={item} d={`M ${132 + item * 8} 56 V64`} />)}
        <circle cx="140" cy="78" r="3.2" fill={ink} stroke="none" />
        <path d="M40 60 H88 M192 60 H240" />
        <rect x="8" y="44" width="32" height="32" />
        <rect x="240" y="44" width="32" height="32" />
      </g>
    )
  }
  if (layer === 3 && step === 1) {
    return (
      <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
        <rect x="16" y="8" width="248" height="88" />
        {[0, 1, 2, 3].map(item => <path key={item} d={`M16 ${26 + item * 18} H264`} />)}
        {[0, 1, 2, 3, 4].map(item => <path key={item} d={`M ${48 + item * 44} 8 V96`} />)}
        <path d="M28 78 C 52 78, 60 36, 88 46 S 130 70, 164 40 S 220 30, 248 38" />
        <circle cx="248" cy="38" r="2.4" fill={ink} stroke="none" />
      </g>
    )
  }
  return (
    <g fill={bodyFill(ink)} stroke={ink} strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
      <rect x="48" y="4" width="184" height="96" rx="2" />
      <path d="M48 22 H232" />
      {[0, 1, 2, 3].map(row => (
        <g key={row}>
          <path d={`M60 ${36 + row * 14} H ${150 - row * 12}`} />
          <path d={`M176 ${36 + row * 14} H214`} strokeOpacity=".7" />
        </g>
      ))}
      <path d="M64 8 V0 M216 8 V0" />
    </g>
  )
}

const LAYER_X = [16, 364, 712]

function LayerBoard({ stack, step, safe, tags }: { stack: boolean; step: number; safe: number; tags: string[] }) {
  const plateH = 188
  const boxes = stack
    ? [{ x: 16, y: 16 }]
    : LAYER_X.map(x => ({ x, y: 16 }))
  const shown = stack ? [step] : [0, 1, 2]
  const w = stack ? 344 : 1040
  const h = 220
  const rail = `M ${LAYER_X[0]! + 312} 78 H ${LAYER_X[step] ?? LAYER_X[0]!}`
  const guide = `M ${LAYER_X[0]! + 312} 78 H ${LAYER_X[2]!}`
  return (
    <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
      <rect width={w} height={h} rx="14" fill="rgba(255,255,255,.015)" stroke={LINE} />
      {!stack && <path d={guide} stroke={LINE} fill="none" />}
      {!stack && step > 0 && <path d={rail} stroke={INK} fill="none" />}
      {!stack && step > 0 && <FlowDot d={rail} active />}
      {shown.map((item, slot) => {
        const box = boxes[slot] ?? boxes[0]!
        const on = item === step
        const seen = item <= step
        return (
          <g key={`${box.x}-${item}`} className="terra-plate">
            <rect x={box.x} y={box.y} width="312" height={plateH} rx="12" fill={on ? PAPER : 'transparent'} stroke={on ? INK : LINE} />
            <Ticks x={box.x} y={box.y} w={312} h={plateH} ink={on ? INK : LINE} />
            <g transform={`translate(${box.x + 16} ${box.y + 12})`}>
              <LayerArt layer={safe} step={item} ink={seen ? INK : MUTED} />
            </g>
            <Lines x={box.x + 16} y={box.y + 168} text={tags[item] ?? ''} size={15} width={280} fill={on ? INK : MUTED} />
          </g>
        )
      })}
    </svg>
  )
}

export function LayerIllustration({ index = 0 }: { index?: number }) {
  const c = useLandingCopy()
  const safe = Math.max(0, Math.min(index, c.layers.layers.length - 1))
  const layer = c.layers.layers[safe]!
  const { index: step, choose, setPaused } = useCycle(layer.tags.length)
  return (
    <figure className="terra-layer-fig" aria-label={`${c.layers.layerAria}${layer.title}`} onMouseEnter={() => setPaused(true)}>
      <Fit
        below={980}
        wide={<LayerBoard stack={false} step={step} safe={safe} tags={layer.tags} />}
        stack={<LayerBoard stack step={step} safe={safe} tags={layer.tags} />}
      />
      <div className="terra-stepper" role="group" aria-label={layer.title}>
        {layer.tags.map((tag, item) => (
          <button key={tag} type="button" className={item === step ? 'is-active' : ''} aria-pressed={item === step} onClick={() => choose(item)}>
            <i>{String(item + 1).padStart(2, '0')}</i>
            {tag}
          </button>
        ))}
      </div>
    </figure>
  )
}

function GapHead({ x, y, kicker, title, ink, width, size }: { x: number; y: number; kicker: string; title: string; ink: string; width: number; size: number }) {
  return (
    <g>
      <Lines x={x} y={y} text={kicker} size={Math.max(13, size - 4)} width={width} fill={MUTED} />
      <Lines x={x} y={y + size + 8} text={title} size={size} width={width} fill={ink} />
    </g>
  )
}

function bayFace(ink: string) {
  const hot = ink === INK
  return {
    fill: hot ? INK : 'rgba(244,244,245,.14)',
    text: hot ? HOLE : 'rgba(244,244,245,.82)',
    meta: hot ? 'rgba(12,12,14,.42)' : MUTED,
    chip: hot ? 'rgba(12,12,14,.16)' : 'rgba(244,244,245,.32)',
  }
}

function ChargeBays({ x, y, rows, ink, width, stride }: { x: number; y: number; rows: string[]; ink: string; width: number; stride: number }) {
  const face = bayFace(ink)
  return (
    <g stroke="none">
      {rows.map((row, item) => (
        <g key={row} transform={`translate(${x} ${y + item * stride})`}>
          <rect width={width} height={stride - 12} rx="10" fill={face.fill} />
          <text className="terra-label" x="16" y={stride - 28} fill={face.meta} stroke="none" fontSize="13" style={{ fontFamily: 'inherit' }}>{String(item + 1).padStart(2, '0')}</text>
          <Lines x={44} y={stride - 26} text={row} size={15} width={width - 112} fill={face.text} />
          <rect x={width - 60} y="14" width="44" height="12" rx="6" fill={face.chip} />
        </g>
      ))}
    </g>
  )
}

function IdleBays({ x, y, rows, ink, width, live, stride }: { x: number; y: number; rows: string[]; ink: string; width: number; live: boolean; stride: number }) {
  const face = bayFace(ink)
  const bar = live ? Math.min(168, width - 36) : 28
  return (
    <g stroke="none">
      {rows.map((row, item) => (
        <g key={row} transform={`translate(${x} ${y + item * stride})`}>
          <rect width={width} height={stride - 10} rx="10" fill={face.fill} />
          <Lines x={18} y={30} text={row} size={15} width={width - 36} fill={face.text} />
          <rect x={18} y={stride - 28} width={bar} height="8" rx="4" fill={face.chip} />
        </g>
      ))}
    </g>
  )
}

function ScheduleBays({ x, y, rows, ink, width, stride }: { x: number; y: number; rows: string[]; ink: string; width: number; stride: number }) {
  const face = bayFace(ink)
  return (
    <g stroke="none">
      {rows.map((row, item) => (
        <g key={row} transform={`translate(${x} ${y + item * stride})`}>
          <rect width={width} height={stride - 10} rx="10" fill={face.fill} />
          <rect x="14" y="14" width="10" height={stride - 38} rx="5" fill={face.chip} />
          <Lines x={36} y={(stride - 10) / 2 + 5} text={row} size={16} width={width - 52} fill={face.text} />
        </g>
      ))}
    </g>
  )
}

export function GapIllustration() {
  const c = useLandingCopy()
  const frames = c.illus.gap.frames
  const { index, choose, setPaused } = useCycle(frames.length)
  const frame = frames[index]!
  const joined = index === 2
  const cloud = frames[0]!
  const idle = frames[1]!
  const schedule = frames[2]!
  const tone = (hot: boolean) => (hot ? INK : MUTED)
  const board = (stack: boolean) => {
    if (!stack) {
      const w = 1120
      const h = 468
      const cloudInk = tone(index === 0)
      const idleInk = tone(index === 1 || joined)
      const yatInk = tone(joined)
      const cloudFace = bayFace(cloudInk)
      const idleFace = bayFace(idleInk)
      const yatFace = bayFace(yatInk)
      const bridge = 'M 724 342 H 876'
      const boxes = [
        { x: 16, y: 8, w: 360, h: 440 },
        { x: 384, y: 8, w: 500, h: 440 },
        { x: 896, y: 8, w: 208, h: 440 },
      ]
      const stands = [120, 168, 88]
      return (
        <div className="terra-hero-stage">
          <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
            <rect x="24" y="318" width="668" height="48" rx="12" fill={idleFace.fill} stroke="none" />
            <rect x="900" y="318" width="196" height="48" rx="12" fill={yatFace.fill} stroke="none" />
            {joined ? <rect x="680" y="318" width="232" height="48" fill={INK} stroke="none" /> : null}
            {joined && <path d={bridge} stroke={HOLE} strokeWidth="4" fill="none" />}
            {joined && <FlowDot d={bridge} active />}
            <GapHead x={28} y={32} kicker={cloud.kicker} title={cloud.title} ink={cloudInk} width={300} size={18} />
            <ChargeBays x={28} y={104} rows={cloud.rows} ink={cloudInk} width={300} stride={54} />
            <rect x="28" y="272" width="236" height="14" rx="7" fill={cloudFace.chip} stroke="none" />
            <rect x="248" y="272" width="14" height="58" rx="7" fill={cloudFace.fill} stroke="none" />
            <GapHead x={400} y={32} kicker={idle.kicker} title={idle.title} ink={idleInk} width={300} size={16} />
            {idle.rows.map((row, item) => {
              const mh = stands[item] ?? 100
              const bx = 400 + item * 108
              return (
                <g key={row} stroke="none">
                  <rect x={bx} y={318 - mh} width="92" height={mh} rx="12" fill={idleFace.fill} />
                  <rect x={bx + 18} y={296} width={joined ? 56 : 22} height="8" rx="4" fill={idleFace.chip} />
                  <Lines x={bx + 46} y={392} text={row} size={13} width={100} fill={idleInk === INK ? INK : MUTED} anchor="middle" />
                </g>
              )
            })}
            <GapHead x={916} y={32} kicker={schedule.kicker} title={schedule.title} ink={yatInk} width={168} size={15} />
            <ScheduleBays x={916} y={128} rows={schedule.rows} ink={yatInk} width={168} stride={58} />
            {joined && <Lines x={796} y={436} text={c.illus.gap.bridge} size={14} width={360} fill={INK} anchor="middle" />}
          </svg>
          <HeroHits w={w} h={h} boxes={boxes} nodes={frames.map(item => ({ title: item.kicker, body: item.title }))} index={index} onChoose={choose} />
        </div>
      )
    }
    const w = 320
    const h = 214
    const boxes = [0, 1, 2].map(item => ({ x: item * (w / 3), y: 0, w: w / 3, h }))
    const idleFace = bayFace(INK)
    const bridge = 'M 36 30 H 284'
    return (
      <div className="terra-hero-stage">
        <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
          {index === 0 && (
            <>
              <ChargeBays x={16} y={16} rows={cloud.rows} ink={INK} width={288} stride={48} />
              <rect x="16" y="168" width="200" height="12" rx="6" fill={bayFace(INK).chip} stroke="none" />
            </>
          )}
          {index === 1 && idle.rows.map((row, item) => {
            const mh = [84, 120, 64][item] ?? 72
            const bx = 16 + item * 100
            return (
              <g key={row} stroke="none">
                <rect x={bx} y={140 - mh} width="88" height={mh} rx="12" fill={idleFace.fill} />
                <rect x={bx + 18} y={124} width="22" height="8" rx="4" fill={idleFace.chip} />
                <Lines x={bx + 44} y={168} text={row} size={13} width={92} fill={MUTED} anchor="middle" />
              </g>
            )
          })}
          {joined && (
            <>
              <rect x="16" y="12" width="288" height="36" rx="12" fill={INK} stroke="none" />
              <path d={bridge} stroke={HOLE} strokeWidth="3" fill="none" />
              <FlowDot d={bridge} active />
              <ScheduleBays x={16} y={60} rows={schedule.rows} ink={INK} width={288} stride={36} />
              <Lines x={160} y={186} text={c.illus.gap.bridge} size={13} width={288} fill={INK} anchor="middle" />
            </>
          )}
        </svg>
        <HeroHits w={w} h={h} boxes={boxes} nodes={frames.map(item => ({ title: item.kicker, body: item.title }))} index={index} onChoose={choose} />
      </div>
    )
  }
  return (
    <figure className="terra-gap-play" aria-label={c.illus.gap.aria} onMouseEnter={() => setPaused(true)}>
      <div className="terra-gap-switch" role="group" aria-label={c.illus.gap.aria}>
        {frames.map((item, itemIndex) => (
          <button key={item.kicker} type="button" aria-pressed={itemIndex === index} className={itemIndex === index ? 'is-active' : ''} onClick={() => choose(itemIndex)}>{item.kicker}</button>
        ))}
      </div>
      <Fit below={1080} wide={board(false)} stack={board(true)} />
      <figcaption>
        <b>{frame.title}</b>
        <span>{frame.rows.join(' · ')}</span>
      </figcaption>
    </figure>
  )
}

function DeviceScene({ step, labels, stack = false, named = true }: { step: number; labels: string[]; stack?: boolean; named?: boolean }) {
  const ink = (at: number) => (step >= at ? INK : LINE)
  const shift = stack ? ['translate(20 8)', 'translate(-196 196)', 'translate(-368 392)'] : ['', '', '']
  return (
    <g fill="none" strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
      <g className="terra-plate" transform={shift[0]}>
        <rect x="16" y="16" width="176" height="150" rx="8" stroke={ink(0)} fill={bodyFill(ink(0))} />
        <Ticks x={16} y={16} w={176} h={150} ink={ink(0)} />
        <path d="M16 36 H192" stroke={ink(0)} strokeWidth="1.05" />
        {screws(ink(0), [[26, 26], [182, 26]])}
        {grid(ink(0), 32, 48, 4, 3, 28, 22, 8)}
        <path d="M32 132 H176" stroke={ink(0)} strokeWidth="1.05" />
        {named && <Lines x={104} y={156} text={labels[0] ?? ''} size={13} width={156} fill={step === 0 ? INK : MUTED} anchor="middle" />}
      </g>
      {stack ? <path d="M104 174 V232" stroke={ink(1)} /> : <path d="M192 90 H228" stroke={ink(1)} />}
      <g className="terra-plate" transform={shift[1]}>
        <rect x="228" y="28" width="150" height="126" rx="8" stroke={ink(1)} fill={bodyFill(ink(1))} />
        <rect x="248" y="48" width="36" height="70" rx="2" stroke={ink(1)} fill={HOLE} />
        <circle cx="266" cy="78" r="6" stroke={ink(1)} fill={chipFill(ink(1))} />
        <rect x="300" y="52" width="58" height="40" rx="2" stroke={ink(1)} fill={HOLE} />
        <path d="M308 64 H350 M308 74 H338" stroke={ink(1)} strokeWidth="1.05" />
        <path d="M284 72 H300" stroke={ink(1)} />
        {named && <Lines x={303} y={140} text={labels[1] ?? ''} size={13} width={130} fill={step === 1 ? INK : MUTED} anchor="middle" />}
      </g>
      {stack ? <path d="M104 360 V416" stroke={ink(2)} /> : <path d="M378 90 H400" stroke={ink(2)} />}
      <g className="terra-plate" transform={shift[2]}>
        <rect x="400" y="16" width="220" height="156" rx="8" stroke={ink(2)} fill={bodyFill(ink(2))} />
        {[0, 1, 2].map(row => (
          <g key={row} stroke={ink(2)}>
            <rect x="412" y={28 + row * 36} width="196" height="26" rx="4" fill={HOLE} />
            <path d={`M424 ${41 + row * 36} H ${520 - row * 24}`} strokeWidth="1.05" />
          </g>
        ))}
        {named && <Lines x={510} y={158} text={labels[2] ?? ''} size={13} width={200} fill={step >= 2 ? INK : MUTED} anchor="middle" />}
      </g>
    </g>
  )
}

function NetworkScene({ step, labels, stack = false, named = true }: { step: number; labels: string[]; stack?: boolean; named?: boolean }) {
  const sites = stack
    ? [0, 1, 2, 3].map(item => ({ x: 126, y: 48 + item * 78 }))
    : [
        { x: 86, y: 46 },
        { x: 210, y: 108 },
        { x: 430, y: 46 },
        { x: 554, y: 108 },
      ]
  const ink = (at: number) => (step >= at ? INK : LINE)
  return (
    <g fill="none" strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
      {step >= 1 && sites.slice(0, 3).map((site, item) => (
        <path key={item} d={`M ${site.x} ${site.y} L ${sites[item + 1]!.x} ${sites[item + 1]!.y}`} stroke={ink(1)} />
      ))}
      {sites.map((site, item) => (
        <g key={item} className="terra-plate" stroke={ink(0)}>
          <rect x={site.x - 46} y={site.y - 28} width="92" height="56" rx="6" fill={bodyFill(ink(0))} />
          <path d={`M ${site.x - 30} ${site.y - 8} H ${site.x + 30}`} />
          <path d={`M ${site.x - 30} ${site.y + 6} H ${site.x + 12}`} />
          {screws(ink(0), [[site.x - 38, site.y - 20], [site.x + 38, site.y - 20]])}
        </g>
      ))}
      {step >= 2 && (
        <g transform={stack ? 'translate(126 332)' : 'translate(320 86)'}>
          <circle r="22" fill="#0c0c0e" stroke={INK} />
          <OrbitMark r={10} />
        </g>
      )}
      <g className="terra-plate">
        {stack ? (
          <>
            <rect x="16" y="360" width="220" height="92" rx="6" stroke={LINE} fill="rgba(255,255,255,.03)" />
            <Lines x={126} y={384} text={labels[0] ?? ''} size={14} width={200} fill={step === 0 ? INK : MUTED} anchor="middle" />
            <Lines x={126} y={408} text={labels[1] ?? ''} size={14} width={200} fill={step === 1 ? INK : MUTED} anchor="middle" />
            <Lines x={126} y={432} text={labels[2] ?? ''} size={14} width={200} fill={step >= 2 ? INK : MUTED} anchor="middle" />
          </>
        ) : (
          <>
            {named && <rect x="16" y="172" width="608" height="36" rx="6" stroke={LINE} />}
            {named && <Lines x={120} y={195} text={labels[0] ?? ''} size={13} width={180} fill={step === 0 ? INK : MUTED} anchor="middle" />}
            {named && <Lines x={320} y={195} text={labels[1] ?? ''} size={13} width={180} fill={step === 1 ? INK : MUTED} anchor="middle" />}
            {named && <Lines x={520} y={195} text={labels[2] ?? ''} size={13} width={180} fill={step >= 2 ? INK : MUTED} anchor="middle" />}
          </>
        )}
      </g>
    </g>
  )
}

function IdeaScene({ step, labels, stack = false, named = true }: { step: number; labels: string[]; stack?: boolean; named?: boolean }) {
  const ink = (at: number) => (step >= at ? INK : LINE)
  const shift = stack ? ['translate(24 4)', 'translate(-166 176)', 'translate(-372 360)'] : ['', '', '']
  return (
    <g fill="none" strokeWidth="1.85" strokeLinecap="round" strokeLinejoin="round">
      <g className="terra-plate" transform={shift[0]}>
        <rect x="16" y="20" width="170" height="130" rx="8" stroke={ink(0)} fill={bodyFill(ink(0))} />
        <Ticks x={16} y={20} w={170} h={130} ink={ink(0)} />
        {[0, 1, 2, 3, 4].map(row => <path key={row} d={`M32 ${44 + row * 16} H ${150 - row * 12}`} stroke={ink(0)} />)}
        {named && <Lines x={101} y={138} text={labels[0] ?? ''} size={13} width={150} fill={step === 0 ? INK : MUTED} anchor="middle" />}
      </g>
      {stack ? <path d="M110 158 V196" stroke={ink(1)} /> : <path d="M186 84 H206" stroke={ink(1)} />}
      <g className="terra-plate" transform={shift[1]}>
        <rect x="206" y="16" width="186" height="156" rx="8" stroke={ink(1)} fill={bodyFill(ink(1))} />
        {[0, 1, 2].map(item => (
          <g key={item} stroke={ink(1)}>
            <rect x="218" y={28 + item * 32} width="162" height="26" rx="4" fill={HOLE} />
            {grid(ink(1), 226, 33 + item * 32, 4, 1, 22, 14, 6)}
          </g>
        ))}
        {named && <Lines x={299} y={158} text={labels[1] ?? ''} size={13} width={166} fill={step === 1 ? INK : MUTED} anchor="middle" />}
      </g>
      {stack ? <path d="M110 352 V380" stroke={ink(2)} /> : <path d="M392 84 H412" stroke={ink(2)} />}
      <g className="terra-plate" transform={shift[2]}>
        <rect x="412" y="16" width="208" height="156" rx="8" stroke={ink(2)} fill={bodyFill(ink(2))} />
        <path d="M428 48 H592 M428 68 H560 M428 88 H580" stroke={ink(2)} />
        <circle cx="596" cy="108" r="3" fill={ink(2)} stroke="none" />
        {named && <Lines x={516} y={158} text={labels[2] ?? ''} size={13} width={188} fill={step >= 2 ? INK : MUTED} anchor="middle" />}
      </g>
    </g>
  )
}

export function ExplorerIllustration({ kind }: { kind: string; accent?: string }) {
  const c = useLandingCopy()
  const safe = (kind === 'network' || kind === 'idea' ? kind : 'device') as 'device' | 'network' | 'idea'
  const point = c.explorer.points.find(item => item.key === safe) ?? c.explorer.points[0]!
  const beats = c.illus.explorerBeats[safe]
  const { index, choose, setPaused } = useCycle(point.nodes.length)
  return (
    <figure className="terra-explore-fig" aria-label={c.explorer.illusAria[safe]} onMouseEnter={() => setPaused(true)}>
      <Fit
        below={700}
        wide={(
          <svg viewBox="0 0 640 220" aria-hidden="true">
            <rect width="640" height="220" rx="14" fill="rgba(255,255,255,.015)" stroke={LINE} />
            <Ticks x={0} y={0} w={640} h={220} ink={LINE} />
            {safe === 'device' && <DeviceScene step={index} labels={point.nodes} />}
            {safe === 'network' && <NetworkScene step={index} labels={point.nodes} />}
            {safe === 'idea' && <IdeaScene step={index} labels={point.nodes} />}
          </svg>
        )}
        stack={(
          <svg viewBox="0 0 640 172" aria-hidden="true">
            {safe === 'device' && <DeviceScene step={index} labels={point.nodes} named={false} />}
            {safe === 'network' && <NetworkScene step={index} labels={point.nodes} named={false} />}
            {safe === 'idea' && <IdeaScene step={index} labels={point.nodes} named={false} />}
          </svg>
        )}
      />
      <div className="terra-stepper" role="group" aria-label={point.label}>
        {point.nodes.map((label, item) => (
          <button key={label} type="button" aria-pressed={item === index} className={item === index ? 'is-active' : ''} onClick={() => choose(item)}>
            <i>{String(item + 1).padStart(2, '0')}</i>
            {label}
          </button>
        ))}
      </div>
      <figcaption>{beats[index]}</figcaption>
    </figure>
  )
}

function CoreChamber({ kind, on }: { kind: number; on: boolean }) {
  const mass = on ? 'rgba(12,12,14,.16)' : 'rgba(244,244,245,.34)'
  const mark = on ? 'rgba(12,12,14,.42)' : 'rgba(244,244,245,.62)'
  const hole = on ? HOLE : 'rgba(12,12,14,.72)'
  if (kind === 0) {
    return (
      <g stroke="none">
        <circle cx="46" cy="52" r="26" fill={mass} />
        <circle cx="46" cy="52" r="8" fill={hole} />
        <circle cx="182" cy="52" r="26" fill={mass} />
        <circle cx="182" cy="52" r="8" fill={hole} />
        <rect x="72" y="40" width="84" height="24" rx="12" fill={mark} />
      </g>
    )
  }
  if (kind === 1) {
    return (
      <g stroke="none">
        {[0, 1].flatMap(row => [0, 1, 2, 3].map(col => (
          <rect key={`${row}-${col}`} x={8 + col * 54} y={12 + row * 48} width="42" height="34" rx="8" fill={(row + col) % 3 === 1 ? mark : mass} />
        )))}
      </g>
    )
  }
  if (kind === 2) {
    return (
      <g stroke="none">
        <circle cx="114" cy="52" r="40" fill={mass} />
        <circle cx="114" cy="52" r="16" fill={hole} />
        <rect x="108" y="12" width="12" height="26" rx="6" fill={mark} />
      </g>
    )
  }
  return (
    <g stroke="none">
      <rect x="28" y="10" width="172" height="22" rx="8" fill={mass} />
      <rect x="48" y="42" width="132" height="22" rx="8" fill={mark} />
      <rect x="68" y="74" width="92" height="22" rx="8" fill={mass} />
    </g>
  )
}

function RootsBoard({ stack, index, labels, onChoose }: { stack: boolean; index: number; labels: string[]; onChoose: (item: number) => void }) {
  if (!stack) {
    const w = 1120
    const h = 292
    const slot = 268
    const massW = 252
    const boxes = labels.map((_, item) => ({ x: 24 + item * slot, y: 8, w: massW, h: 268 }))
    const center = 24 + index * slot + massW / 2
    const flow = `M 64 258 H ${center}`
    return (
      <div className="terra-hero-stage">
        <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
          <rect x="24" y="252" width="1072" height="10" rx="5" fill="rgba(244,244,245,.16)" stroke="none" />
          <path d={flow} stroke={HOLE} strokeWidth="3" fill="none" />
          <FlowDot d={flow} active />
          {labels.map((label, item) => {
            const on = item === index
            const x = 24 + item * slot
            const y = on ? 12 : 28
            const mh = on ? 214 : 190
            return (
              <g key={label} stroke="none">
                <rect x={x} y={y} width={massW} height={mh} rx="22" fill={on ? INK : 'rgba(244,244,245,.14)'} />
                {on && <rect x={center - 6} y={y + mh - 4} width="12" height="40" rx="4" fill={INK} />}
                <g transform={`translate(${x + 12} ${y + 18})`}>
                  <CoreChamber kind={item} on={on} />
                </g>
                <Lines x={x + massW / 2} y={y + mh - 28} text={label} size={18} width={massW - 28} fill={on ? HOLE : 'rgba(244,244,245,.82)'} anchor="middle" />
              </g>
            )
          })}
        </svg>
        <HeroHits w={w} h={h} boxes={boxes} nodes={labels.map(label => ({ title: label, body: label }))} index={index} onChoose={onChoose} />
      </div>
    )
  }
  const w = 320
  const h = 188
  const boxes = labels.map((_, item) => ({ x: item * (w / labels.length), y: 0, w: w / labels.length, h }))
  return (
    <div className="terra-hero-stage">
      <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
        <rect x="16" y="8" width="288" height="172" rx="20" fill={INK} stroke="none" />
        <g transform="translate(46 16)">
          <CoreChamber kind={index} on />
        </g>
        <Lines x={160} y={158} text={labels[index] ?? ''} size={18} width={250} fill={HOLE} anchor="middle" />
      </svg>
      <HeroHits w={w} h={h} boxes={boxes} nodes={labels.map(label => ({ title: label, body: label }))} index={index} onChoose={onChoose} />
    </div>
  )
}

export function RootsIllustration() {
  const c = useLandingCopy()
  const { index, choose, setPaused } = useCycle(c.illus.roots.length)
  return (
    <figure className="terra-roots-fig" aria-label={c.illus.rootsAria} onMouseEnter={() => setPaused(true)}>
      <Fit below={980} wide={<RootsBoard stack={false} index={index} labels={c.illus.roots} onChoose={choose} />} stack={<RootsBoard stack index={index} labels={c.illus.roots} onChoose={choose} />} />
      <div className="terra-roots-picks" role="group" aria-label={c.illus.rootsAria}>
        {c.illus.roots.map((label, item) => (
          <button key={label} type="button" aria-pressed={item === index} className={item === index ? 'is-active' : ''} onClick={() => choose(item)}>{label}</button>
        ))}
      </div>
    </figure>
  )
}

export function ChoiceSketch({ index }: { index: number }) {
  const c = useLandingCopy()
  const title = c.thirdPath.choices[index]?.title ?? ''
  if (index === 1) {
    return (
      <svg className="terra-choice-sketch" viewBox="0 0 156 112" aria-hidden="true">
        <circle cx="18" cy="18" r="5" fill="currentColor" stroke="none" />
        <circle cx="18" cy="46" r="5" fill="currentColor" stroke="none" />
        <circle cx="46" cy="32" r="5" fill="currentColor" stroke="none" />
        <path d="M23 18 H62 V26 H78 M23 46 H62 V38 H78 M51 32 H62" fill="none" stroke="currentColor" strokeWidth="1.7" />
        <rect x="78" y="8" width="66" height="48" rx="4" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        {screws('currentColor', [[84, 14], [138, 14], [84, 50], [138, 50]])}
        <path className="terra-sketch-draw" pathLength={100} d="M90 32 H132" fill="none" stroke="currentColor" strokeWidth="1.7" />
        <path d="M90 24 H118 M90 40 H126" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" strokeOpacity=".55" />
        <Lines x={8} y={78} text={title} size={13} width={140} fill="currentColor" />
      </svg>
    )
  }
  if (index === 2) {
    return (
      <svg className="terra-choice-sketch" viewBox="0 0 156 112" aria-hidden="true">
        {[0, 1, 2, 3].map(item => (
          <g key={item} fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7">
            <rect x={8 + (item % 2) * 36} y={6 + Math.floor(item / 2) * 28} width="30" height="22" rx="2" />
            <path d={`M ${14 + (item % 2) * 36} ${16 + Math.floor(item / 2) * 28} H ${30 + (item % 2) * 36}`} />
          </g>
        ))}
        <path d="M82 32 H96" stroke="currentColor" />
        <rect x="96" y="8" width="48" height="52" rx="3" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <path className="terra-sketch-draw" pathLength={100} d="M104 22 H136 M104 34 H128 M104 46 H134" fill="none" stroke="currentColor" strokeWidth="1.7" />
        <Lines x={8} y={78} text={title} size={12} width={140} fill="currentColor" />
      </svg>
    )
  }
  return (
    <svg className="terra-choice-sketch" viewBox="0 0 156 112" aria-hidden="true">
      <path d="M8 58 H148" stroke="currentColor" strokeOpacity=".35" />
      {[0, 1, 2, 3, 4].map(item => <path key={item} d={`M ${16 + item * 28} 58 v4`} stroke="currentColor" strokeOpacity=".45" />)}
      <rect x="12" y="40" width="10" height="18" fill="currentColor" stroke="none" />
      <rect x="28" y="32" width="10" height="26" fill="currentColor" stroke="none" />
      <rect x="44" y="36" width="10" height="22" fill="currentColor" stroke="none" />
      <rect x="60" y="22" width="10" height="36" fill="currentColor" stroke="none" />
      <rect x="76" y="14" width="10" height="44" fill="currentColor" stroke="none" />
      <rect x="92" y="8" width="10" height="50" fill="currentColor" stroke="none" />
      <path className="terra-sketch-draw" pathLength={100} d="M16 36 H112" fill="none" stroke="currentColor" strokeWidth="1.7" />
      <Lines x={8} y={84} text={title} size={13} width={140} fill="currentColor" />
    </svg>
  )
}

export function ConstraintSketch({ index }: { index: number }) {
  const c = useLandingCopy()
  const label = c.why.constraints[index]?.label ?? ''
  if (index === 1) {
    return (
      <svg className="terra-mini-sketch" viewBox="0 0 156 96" aria-hidden="true">
        {[0, 1, 2].map(item => (
          <g key={item} fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7">
            <rect x="8" y={8 + item * 16} width={78 - item * 14} height="12" rx="2" />
            <path d={`M16 ${14 + item * 16} H ${60 - item * 10}`} />
          </g>
        ))}
        <rect x="112" y="8" width="32" height="48" rx="3" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <path d="M122 22 v16 M114 30 h16" stroke="currentColor" />
        <path d="M96 32 H112" stroke="currentColor" strokeDasharray="2 3" />
        <Lines x={8} y={80} text={label} size={12} width={140} fill="currentColor" />
      </svg>
    )
  }
  if (index === 2) {
    return (
      <svg className="terra-mini-sketch" viewBox="0 0 156 96" aria-hidden="true">
        <circle cx="28" cy="18" r="6" fill="currentColor" stroke="none" />
        <path d="M16 40 c0 -10 24 -10 24 0 Z" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <path d="M28 40 V48" stroke="currentColor" />
        {[0, 1, 2].map(item => (
          <g key={item} fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7">
            <rect x={78 + item * 24} y={10 + item} width="20" height="40" rx="2" />
            <path d={`M ${82 + item * 24} 20 H ${94 + item * 24}`} />
          </g>
        ))}
        <Lines x={8} y={80} text={label} size={12} width={140} fill="currentColor" />
      </svg>
    )
  }
  return (
    <svg className="terra-mini-sketch" viewBox="0 0 156 96" aria-hidden="true">
      <rect x="8" y="16" width="36" height="28" rx="3" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
      <circle cx="26" cy="30" r="5" fill="currentColor" stroke="none" />
      <path d="M44 30 H62" stroke="currentColor" strokeDasharray="2 3" />
      <path d="M66 24 l8 6 -8 6" fill="none" stroke="currentColor" strokeWidth="1.7" />
      <path d="M78 30 H92" stroke="currentColor" strokeDasharray="2 3" />
      <rect x="92" y="12" width="28" height="36" rx="2" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
      <path d="M98 22 H114 M98 30 H110 M98 38 H114" stroke="currentColor" />
      <Lines x={8} y={80} text={label} size={12} width={140} fill="currentColor" />
    </svg>
  )
}

export function ReportSketch({ index }: { index: number }) {
  const c = useLandingCopy()
  const lead = c.reportsSection.leads[index] ?? ''
  if (index === 1) {
    return (
      <svg className="terra-mini-sketch" viewBox="0 0 156 152" aria-hidden="true">
        <rect x="46" y="8" width="64" height="40" rx="4" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <circle cx="78" cy="28" r="7" fill="currentColor" stroke="none" />
        <rect x="8" y="16" width="28" height="24" rx="2" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <rect x="120" y="16" width="28" height="24" rx="2" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
        <path d="M36 28 H46 M110 28 H120" stroke="currentColor" />
        <path d="M14 24 H30 M126 24 H142" stroke="currentColor" />
        <Lines x={8} y={68} text={lead} size={12} width={140} fill="currentColor" />
      </svg>
    )
  }
  if (index === 2) {
    return (
      <svg className="terra-mini-sketch" viewBox="0 0 156 152" aria-hidden="true">
        {[0, 1, 2].map(item => (
          <g key={item} fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7">
            <rect x={18 + item * 8} y={6 + item * 14} width={120 - item * 16} height="16" rx="2" />
            <path d={`M ${28 + item * 8} ${14 + item * 14} H ${90 - item * 8}`} />
          </g>
        ))}
        <Lines x={8} y={68} text={lead} size={12} width={140} fill="currentColor" />
      </svg>
    )
  }
  return (
    <svg className="terra-mini-sketch" viewBox="0 0 156 152" aria-hidden="true">
      <circle cx="24" cy="16" r="5" fill="currentColor" stroke="none" />
      <circle cx="24" cy="44" r="5" fill="currentColor" stroke="none" />
      <circle cx="70" cy="30" r="5" fill="currentColor" stroke="none" />
      <rect x="108" y="14" width="36" height="32" rx="3" fill="currentColor" fillOpacity="0.16" stroke="currentColor" strokeWidth="1.7" />
      <path d="M29 16 H65 M29 44 H65 M75 30 H108" stroke="currentColor" />
      <path d="M116 26 H136 M116 34 H130" stroke="currentColor" />
      <Lines x={8} y={68} text={lead} size={12} width={140} fill="currentColor" />
    </svg>
  )
}

export function HistoryIllustration() {
  const c = useLandingCopy()
  const { index, choose, setPaused } = useCycle(c.thesis.steps.length)
  const step = c.thesis.steps[index]!
  const board = (stack: boolean) => {
    const steps = c.thesis.steps
    if (!stack) {
      const w = 1120
      const h = 360
      const xs = [108, 360, 612, 864]
      const colW = 230
      const roadY = 268
      const roadH = 52
      const slabX = xs[index]!
      const flow = `M 52 ${roadY + 26} H ${slabX - 10}`
      const boxes = xs.map(x => ({ x, y: 12, w: colW, h: 320 }))
      return (
        <div className="terra-hero-stage">
          <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
            {index > 0 && <rect x="28" y={roadY} width={slabX + 16} height={roadH} rx="12" fill="rgba(244,244,245,.16)" stroke="none" />}
            {index > 0 && <path d={flow} stroke={HOLE} strokeWidth="3" fill="none" />}
            {index > 0 && <FlowDot d={flow} active />}
            <rect x={slabX} y="20" width={colW} height="300" rx="22" fill={INK} stroke="none" />
            {xs.map((x, item) => {
              const on = item === index
              const era = steps[item]!
              const title = on ? HOLE : item < index ? 'rgba(244,244,245,.9)' : MUTED
              return (
                <g key={era.era} stroke="none">
                  {item < index && <rect x={x + 97} y={roadY + 22} width="36" height="8" rx="4" fill={INK} />}
                  <text className="terra-label" x={x + 20} y="58" fill={on ? 'rgba(12,12,14,.45)' : MUTED} stroke="none" fontSize="13" style={{ fontFamily: 'inherit' }}>{String(item + 1).padStart(2, '0')}</text>
                  <Lines x={x + 20} y={96} text={era.title} size={22} width={190} fill={title} />
                  <Lines x={x + 20} y={200} text={era.era} size={15} width={190} fill={on ? 'rgba(12,12,14,.55)' : MUTED} />
                </g>
              )
            })}
          </svg>
          <HeroHits w={w} h={h} boxes={boxes} nodes={steps.map(item => ({ title: item.title, body: item.era }))} index={index} onChoose={choose} />
        </div>
      )
    }
    const w = 320
    const h = 176
    const era = steps[index]!
    const boxes = steps.map((_, item) => ({ x: item * (w / steps.length), y: 0, w: w / steps.length, h }))
    const flow = 'M 32 158 H 120'
    return (
      <div className="terra-hero-stage">
        <svg viewBox={`0 0 ${w} ${h}`} aria-hidden="true">
          <rect x="16" y="8" width="288" height="132" rx="18" fill={INK} stroke="none" />
          <text className="terra-label" x="36" y="36" fill="rgba(12,12,14,.45)" stroke="none" fontSize="13" style={{ fontFamily: 'inherit' }}>{String(index + 1).padStart(2, '0')}</text>
          <Lines x={36} y={66} text={era.title} size={20} width={248} fill={HOLE} />
          <Lines x={36} y={118} text={era.era} size={14} width={248} fill="rgba(12,12,14,.55)" />
          {index > 0 && <rect x="16" y="148" width={72 + index * 56} height="16" rx="8" fill="rgba(244,244,245,.16)" stroke="none" />}
          {index > 0 && <path d={flow} stroke={HOLE} strokeWidth="3" fill="none" />}
          {index > 0 && <FlowDot d={flow} active />}
        </svg>
        <HeroHits w={w} h={h} boxes={boxes} nodes={steps.map(item => ({ title: item.title, body: item.era }))} index={index} onChoose={choose} />
      </div>
    )
  }
  return (
    <figure className="terra-history-fig terra-history-art" aria-label={c.thesis.arcAria} onMouseEnter={() => setPaused(true)}>
      <Fit below={1080} wide={board(false)} stack={board(true)} />
      <div className="terra-history-picks" role="group" aria-label={c.thesis.arcAria}>
        {c.thesis.steps.map((item, itemIndex) => (
          <button key={item.era} type="button" aria-pressed={itemIndex === index} className={itemIndex === index ? 'is-active' : ''} onClick={() => choose(itemIndex)}>
            <i>{String(itemIndex + 1).padStart(2, '0')}</i>
            <span>{item.title}</span>
            <small>{item.era}</small>
          </button>
        ))}
      </div>
      <figcaption>
        <b>{step.title}</b>
        <span>{step.note}</span>
        {index === 3 && <span>{c.thesis.yatterraBox.title} · {c.thesis.yatterraBox.note}</span>}
      </figcaption>
      <div className="terra-history-scale"><span>{c.thesis.scale.was}</span><span>{c.thesis.scale.goal}</span></div>
    </figure>
  )
}

export function AnimatedScene({ children, className = '', label }: { children: ReactNode; className?: string; label: string }) {
  return <div className={`terra-scene ${className}`} role="img" aria-label={label}>{children}</div>
}
