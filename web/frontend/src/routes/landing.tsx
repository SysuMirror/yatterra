import { useEffect, useRef, useState, type ReactNode } from 'react'
import { AnimatePresence, motion, useInView, useMotionValueEvent, useReducedMotion, useScroll, useSpring } from 'framer-motion'
import { Link } from 'react-router'
import { useAuthStore } from '@/stores/auth'
import { ArrowDown, ArrowRight, Check, Orbit } from 'lucide-react'
import { LandingBackground } from './landing-background'
import { LANGS, setLandingLang, useLandingCopy, useLandingLang } from './landing.i18n'
import '../styles/landing.css'

/** 技术报告 / 白皮书 — 新增条目直接往这里加即可，href 填 PDF 或外链。报告本身为英文，不随首页语言切换。 */
const reports = [
  { label: 'TR-001 / INTERCONNECT', title: 'Edge Interconnection and Scheduling in a Multi-Tenant Container Platform', desc: 'Deterministic ingress fan-out, a tainted multi-node fabric that keeps unspecified groups on the control plane, closed-loop reservation with MPS-aware GPU metering, per-node pressure degradation, and an opt-in valley-aware train queue.', tags: ['Edge Networking', 'GPU Scheduling', 'Forecasting'], date: '2026-11', tier: 'core', href: '/reports#tr-001' },
  { label: 'TR-002 / AGENTOPS', title: 'AI-Native Platform Operations: Assistant Architectures and Tool Governance', desc: 'An account of integrating language-model agents directly into an operational platform: multi-modal assistance, continuous code profiling, hybrid structural–semantic indexing, and permission-scoped tool access.', tags: ['LLM Agents', 'Code Indexing', 'Tool Governance'], date: '2026-10', tier: 'core', href: '/reports#tr-002' },
  { label: 'TR-003 / HARDENING', title: 'Reliability Engineering for Single-Administrator Infrastructure', desc: 'A systematic treatment of layered self-healing, automated deployment, push-based alerting, and federated identity — keeping small-scale platforms dependable without a dedicated operations team.', tags: ['Self-Healing', 'SSO', 'Hardening'], date: '2026-10', tier: 'note', href: '/reports#tr-003' },
  { label: 'TR-004 / SAFETY', title: 'Fail-Closed Safety Surfaces on an LLM-Operated Multi-Tenant Platform', desc: 'We reconstruct the guest-to-root chain that leaked host credentials through an anonymous session, then present the remainder that still holds when every optional control is off: a read-only allowlist with a fail-closed hard floor, an absolute session lifetime, uniform denials that are not existence oracles, and a four-layer inspection ladder in which the operator’s scheduled in-cluster audit continuously self-tests the tenant-to-host isolation boundary.', tags: ['Fail-Closed', 'Allowlist', 'Self-Audit'], date: '2026-11', tier: 'core', href: '/reports#tr-004' },
  { label: 'TR-005 / ARCHITECTURE', title: 'Lifecycle Boundaries for a Single-Administrator Platform', desc: 'Lifecycle boundaries for a platform that one administrator must keep running: explicit worker roles with a single leased owner, durable jobs with backpressure, repositories separated from provisioners, and fail-closed account suspension across every credential path.', tags: ['Architecture', 'Durable Jobs', 'Authentication'], date: '2026-12', tier: 'note', href: '/reports#tr-005' },
  { label: 'TR-006 / TERMINAL', title: 'Durable Terminals on Ephemeral Containers: A Session Substrate and a Resumable Stream', desc: 'tmux as the sole liveness oracle, a versioned registry of single-writer leases and read-only observers, optimistic recovery across pod recreation from view-only snapshots, and a raw-UTF-8 byte stream with a sequence-watermarked grace window that replays only what a reconnect missed.', tags: ['Persistent Terminals', 'Session Recovery', 'Real-Time Streams'], date: '2026-12', tier: 'core', href: '/reports#tr-006' },
  { label: 'TR-007 / SECOPS', title: 'From Finding to Action: Operator-Coupled Security Triage and Constrained Publication on an LLM-Operated Platform', desc: 'A layered scanner, per-finding AI assessment with signature caching, dialogue-born proposals bound by compare-and-swap, four read-only investigation lanes, structured verdicts with provenance, and a finding-to-public-issue path that anonymizes before the model, gates secrets, and never sends without a human.', tags: ['Security Triage', 'Compare-and-Swap', 'Responsible Disclosure'], date: '2026-12', tier: 'core', href: '/reports#tr-007' },
]

function Reveal({ children, delay = 0, className = '', pop = false }: { children: ReactNode; delay?: number; className?: string; pop?: boolean }) {
  const reduce = useReducedMotion()
  const element = useRef<HTMLDivElement>(null)
  const visible = useInView(element, { once: true, margin: '-40px' })
  return (
    <motion.div
      ref={element}
      className={className}
      initial={reduce ? { opacity: 1, transform: 'none' } : { opacity: 0, transform: pop ? 'translateY(26px) scale(.965)' : 'translateY(18px)' }}
      animate={visible ? { opacity: 1, transform: reduce ? 'none' : 'translateY(0px) scale(1)' } : undefined}
      transition={{ duration: reduce ? .2 : .6, delay: reduce ? 0 : delay, ease: [.23, 1, .32, 1] }}
    >{children}</motion.div>
  )
}

/** Two-line heading. The section wrapper already fades in, so the type stays still. */
function StaggerHeading({ lines }: { lines: string[]; reduce?: boolean | null; delay?: number }) {
  return (
    <h2>
      <span className="terra-line-lead">{lines[0]}</span>
      <span className="terra-line-accent">{lines[1]}</span>
    </h2>
  )
}

/** Eyebrow + two-line heading + blurb, choreographed as one entrance. */
function SectionIntro({ eyebrow, lines, desc, delay = 0 }: { eyebrow: string; lines: string[]; desc: string; delay?: number }) {
  const reduce = useReducedMotion()
  const ref = useRef<HTMLDivElement>(null)
  const visible = useInView(ref, { once: true, margin: '-60px' })
  return (
    <motion.div
      ref={ref}
      className="terra-section-intro"
      initial={reduce ? { opacity: 1, transform: 'none' } : { opacity: 0, transform: 'translateY(12px)' }}
      animate={visible ? { opacity: 1, transform: 'none' } : undefined}
      transition={{ duration: reduce ? .2 : .5, delay: reduce ? 0 : delay, ease: [.23, 1, .32, 1] }}
    >
      <div>
        <p className="terra-eyebrow">{eyebrow}</p>
        <StaggerHeading lines={lines} />
      </div>
      <p>{desc}</p>
    </motion.div>
  )
}

/** Top-of-page scroll progress line. */
function ScrollProgress() {
  const { scrollYProgress } = useScroll()
  const scaleX = useSpring(scrollYProgress, { stiffness: 140, damping: 28, mass: .3 })
  return <motion.div className="terra-scroll-progress" style={{ scaleX }} aria-hidden="true" />
}

const STATIONS = ['hero', 'start', 'path', 'why', 'reports', 'closing'] as const

function Station({ id, here, n }: { id: string; here: string; n: string }) {
  return <div className={`terra-station${here === id ? ' is-here' : ''}`} aria-hidden="true"><span>{n}</span></div>
}

function PageAxis({ here, reduce, children }: { here: string; reduce: boolean; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  const { scrollYProgress } = useScroll({ target: ref, offset: ['start start', 'end end'] })
  useMotionValueEvent(scrollYProgress, 'change', (value) => {
    ref.current?.style.setProperty('--spine', reduce ? '1' : value.toFixed(4))
  })
  useEffect(() => {
    ref.current?.style.setProperty('--spine', reduce ? '1' : scrollYProgress.get().toFixed(4))
  }, [reduce, scrollYProgress])
  return (
    <div className="terra-axis" ref={ref} data-here={here}>
      <div className="terra-spine" aria-hidden="true"><div className="terra-spine-fill" /></div>
      {children}
    </div>
  )
}

function HeroTitle({ lines, reduce }: { lines: string[]; reduce: boolean | null }) {
  const rise = (delay: number) => ({
    initial: reduce ? { opacity: 1, transform: 'none' } : { opacity: 0, transform: 'translateY(10px)' },
    animate: { opacity: 1, transform: 'none' },
    transition: { duration: reduce ? .2 : .6, delay: reduce ? 0 : delay, ease: [.23, 1, .32, 1] as const },
  })
  return (
    <h1>
      <motion.span className="terra-line-lead" {...rise(.08)}>{lines[0]}</motion.span>
      <motion.span className="terra-heading-accent" {...rise(.16)}>{lines[1]}</motion.span>
    </h1>
  )
}

function ShinyButton({ children, className = '', to, href }: {
  children: ReactNode; className?: string; to?: string; href?: string
}) {
  const buttonClass = `terra-button ${className}`
  if (to) return <Link to={to} className={buttonClass}>{children}</Link>
  return <a href={href} className={buttonClass}>{children}</a>
}

function StartingPointExplorer() {
  const c = useLandingCopy()
  const [activeKey, setActiveKey] = useState(c.explorer.points[0]!.key)
  const active = c.explorer.points.find(item => item.key === activeKey) ?? c.explorer.points[0]!
  const reduce = useReducedMotion()
  return (
    <div className="terra-explorer">
      <div className="terra-explorer-tabs" role="tablist" aria-label={c.explorer.tabsAria}>
        {c.explorer.points.map(item => (
          <button key={item.key} type="button" role="tab" aria-selected={activeKey === item.key} className={activeKey === item.key ? 'is-active' : ''} onClick={() => setActiveKey(item.key)}>
            {activeKey === item.key && <motion.span layoutId="terra-tab-glow" className="terra-tab-glow" transition={{ type: 'spring', stiffness: 420, damping: 38 }} />}
            <span className="terra-tab-label">{item.label}<small>{item.eyebrow}</small></span>
          </button>
        ))}
      </div>
      <div className="terra-explorer-body">
        <AnimatePresence mode="wait" initial={false}>
          <motion.div
            key={active.key}
            className="terra-explorer-panel"
            initial={{ opacity: 0, transform: reduce ? 'none' : 'translateY(8px)' }}
            animate={{ opacity: 1, transform: 'none' }}
            exit={{ opacity: 0, transform: reduce ? 'none' : 'translateY(-6px)' }}
            transition={{ duration: reduce ? .15 : .28, ease: [.23, 1, .32, 1] }}
          >
            <figure className="terra-still terra-explorer-still">
              <img src={`/landing/start-${active.key}.jpg`} alt={c.explorer.illusAria[active.key]} width={1600} height={900} />
            </figure>
            <div className="terra-explorer-copy">
              <h4>{active.title}</h4>
              <p>{active.text}</p>
              <div className="terra-explorer-nodes">{active.nodes.map((node, index) => <span key={node}><b />{node}{index < active.nodes.length - 1 && <ArrowRight size={13} />}</span>)}</div>
              <div className="terra-tags">{active.tags.map(tag => <span key={tag}>{tag}</span>)}</div>
            </div>
          </motion.div>
        </AnimatePresence>
      </div>
    </div>
  )
}

export default function Landing() {
  const [scrolled, setScrolled] = useState(false)
  const reduce = useReducedMotion()
  const isLoggedIn = useAuthStore((s) => s.isLoggedIn)
  const c = useLandingCopy()
  const lang = useLandingLang()

  useEffect(() => {
    document.documentElement.classList.add('landing-document')
    document.body.classList.add('landing-document')
    return () => {
      document.documentElement.classList.remove('landing-document')
      document.body.classList.remove('landing-document')
    }
  }, [])

  // 首页语言跟随切换;离开时还原(其余路由各自设置 lang)
  useEffect(() => {
    const prev = document.documentElement.lang
    document.documentElement.lang = lang
    return () => { document.documentElement.lang = prev }
  }, [lang])

  useEffect(() => {
    const onScroll = () => setScrolled(window.scrollY > 24)
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => window.removeEventListener('scroll', onScroll)
  }, [])

  const motionOff = Boolean(reduce)
  const [here, setHere] = useState('hero')

  useEffect(() => {
    const nodes = STATIONS.map(id => document.getElementById(id)).filter((node): node is HTMLElement => Boolean(node))
    const observer = new IntersectionObserver((entries) => {
      const visible = entries.filter(entry => entry.isIntersecting).sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0]
      if (visible?.target.id) setHere(visible.target.id)
    }, { rootMargin: '-42% 0px -48% 0px', threshold: [0, 0.2, 0.45] })
    nodes.forEach(node => observer.observe(node))
    return () => observer.disconnect()
  }, [])

  return (
    <div className="terra-landing landing-scroll" data-paused={motionOff}>
      <LandingBackground paused={motionOff} />
      <ScrollProgress />
      <header className={`terra-header${scrolled ? ' is-scrolled' : ''}`}>
        <div className="terra-container terra-header-inner">
          <Link to="/" className="terra-brand" aria-label={c.brandAria}><span className="terra-brand-mark"><Orbit size={22} /></span><span>YatTerra<small>{c.brandMark}</small></span></Link>
          <nav aria-label="Landing">{([['start', c.nav.start], ['path', c.nav.path], ['why', c.nav.why], ['reports', c.nav.reports]] as const).map(([id, label]) => <a key={id} href={`#${id}`} className={here === id ? 'is-current' : ''} aria-current={here === id ? 'true' : undefined}>{label}</a>)}</nav>
          <div className="terra-header-side">
            <div className="terra-lang-switch" role="group" aria-label="Language / 语言">
              {LANGS.map(item => (
                <button key={item.id} type="button" aria-pressed={lang === item.id} title={item.label} className={lang === item.id ? 'is-active' : ''} onClick={() => setLandingLang(item.id)}>{item.short}</button>
              ))}
            </div>
            <Link to={isLoggedIn ? "/console" : "/login"} className="terra-header-login">{c.login} <ArrowRight size={15} /></Link>
          </div>
        </div>
      </header>
      <main id="terra-main" className="terra-main">
        <PageAxis here={here} reduce={motionOff}>

        <section id="hero" className="terra-hero" style={{ scrollMarginTop: 96 }}>
          <Station id="hero" here={here} n="01" />
          <div className="terra-container terra-hero-layout">
            <div className="terra-hero-copy">
              <Reveal><div className="terra-eyebrow">{c.hero.eyebrow}</div></Reveal>
              <HeroTitle reduce={reduce} lines={c.hero.title} />
              <Reveal delay={.12}><p className="terra-hero-description">{c.hero.description}</p></Reveal>
              <Reveal delay={.18}><div className="terra-actions"><ShinyButton to={isLoggedIn ? "/console" : "/login"} className="terra-button-primary">{c.hero.primary} <ArrowRight size={17} /></ShinyButton><ShinyButton href="#start" className="terra-button-secondary">{c.nav.start} <ArrowDown size={16} /></ShinyButton></div></Reveal>
              <Reveal delay={.24}><div className="terra-promises">{c.hero.promises.map(promise => <span key={promise}><Check size={14} />{promise}</span>)}</div></Reveal>
            </div>
            <Reveal delay={.14} className="terra-hero-visual">
              <figure className="terra-still">
                <img src="/landing/hero.jpg" alt={c.illus.stills.heroAlt} width={1600} height={900} fetchPriority="high" decoding="async" />
              </figure>
            </Reveal>
          </div>
          <div className="terra-container terra-hero-bottom"><span>{c.hero.bottom}</span><div><span>{c.hero.meter[0]}</span><span className="terra-bottom-line" /><span>{c.hero.meter[1]}</span></div></div>
        </section>

        <section id="start" className="terra-section">
          <Station id="start" here={here} n="02" />
          <div className="terra-container">
            <SectionIntro
              eyebrow={c.explorer.eyebrow}
              lines={c.explorer.lines}
              desc={c.explorer.desc}
            />
            <Reveal><StartingPointExplorer /></Reveal>
          </div>
        </section>

        <section id="path" className="terra-section">
          <Station id="path" here={here} n="03" />
          <div className="terra-container">
            <SectionIntro
              eyebrow={c.thirdPath.eyebrow}
              lines={c.thirdPath.lines}
              desc={c.thirdPath.desc}
            />
            <Reveal>
              <figure className="terra-still terra-still-wide">
                <img src="/landing/path.jpg" alt={c.illus.stills.pathAlt} width={1600} height={900} loading="lazy" decoding="async" />
                <figcaption>{c.illus.stills.pathCaption}</figcaption>
              </figure>
            </Reveal>
            <div className="terra-choice-grid">
              {c.thirdPath.choices.map((item, index) => {
                const featured = index === 1
                return (
                  <Reveal key={item.index} delay={index * .05}>
                    <article className={`terra-choice${featured ? ' terra-choice-featured' : ''}`}>
                      <span className="terra-choice-index">{item.index}</span>
                      <div>
                        <h3>{item.title}</h3>
                        <p>{item.text}</p>
                      </div>
                      <div className="terra-choice-foot">{featured && <Check size={14} />} {item.foot}</div>
                    </article>
                  </Reveal>
                )
              })}
            </div>
          </div>
        </section>

        <section id="why" className="terra-section">
          <Station id="why" here={here} n="04" />
          <div className="terra-container">
            <SectionIntro
              eyebrow={c.why.eyebrow}
              lines={c.why.lines}
              desc={c.why.desc}
            />
            <Reveal>
              <figure className="terra-still terra-still-wide">
                <img src="/landing/layer.jpg" alt={c.illus.stills.layerAlt} width={1600} height={900} loading="lazy" decoding="async" />
                <figcaption>{c.illus.stills.layerCaption}</figcaption>
              </figure>
            </Reveal>
            <div className="terra-constraint-grid">{c.why.constraints.map((item, index) => (
              <Reveal key={item.label} delay={index * .05}>
                <article className="terra-constraint">
                  <div>
                    <span className="terra-axis-kicker">{item.label}</span>
                    <h3>{item.title}</h3>
                  </div>
                  <div>
                    <p>{item.description}</p>
                    <div className="terra-constraint-path">{item.detail}</div>
                  </div>
                </article>
              </Reveal>
            ))}</div>
          </div>
        </section>

        <section id="reports" className="terra-section">
          <Station id="reports" here={here} n="05" />
          <div className="terra-container">
            <SectionIntro
              eyebrow={c.reportsSection.eyebrow}
              lines={c.reportsSection.lines}
              desc={c.reportsSection.desc}
            />
            <div className="terra-report-grid">{reports.map((item, index) => (
              <Reveal key={item.title} delay={index * .05}>
                <a className="terra-report" href={item.href}>
                  <div>
                    <div className="terra-report-heading"><span>{item.label}{item.tier === 'note' ? ' · NOTE' : ' · CORE'}</span><span className="terra-report-date">{item.date}</span></div>
                    <h3>{c.reportsSection.leads[index] || item.title}</h3>
                    {c.reportsSection.leads[index] ? <p className="terra-report-en">{item.title}</p> : null}
                  </div>
                  <div>
                    <p>{item.desc}</p>
                    <div className="terra-report-foot"><div className="terra-tags">{item.tags.map(tag => <span key={tag}>{tag}</span>)}</div><span className="terra-report-more">{c.reportsSection.readMore} <ArrowRight size={14} /></span></div>
                  </div>
                </a>
              </Reveal>
            ))}</div>
          </div>
        </section>

        <section id="closing" className="terra-closing" style={{ scrollMarginTop: 96 }}>
          <Station id="closing" here={here} n="06" />
          <div className="terra-container">
            <Reveal>
              <figure className="terra-still terra-still-wide terra-closing-still">
                <img src="/landing/roots.jpg" alt={c.illus.stills.rootsAlt} width={1600} height={900} />
                <figcaption>{c.illus.stills.rootsCaption}</figcaption>
              </figure>
            </Reveal>
            <p className="terra-eyebrow">{c.closing.eyebrow}</p>
            <StaggerHeading lines={c.closing.lines} reduce={reduce} />
            <p className="terra-closing-description">{c.closing.description}</p>
            <p className="terra-roots-line">{c.illus.roots.join(' · ')}</p>
            <ShinyButton to={isLoggedIn ? "/console" : "/login"} className="terra-button-primary">{c.closing.primary} <ArrowRight size={17} /></ShinyButton>
          </div>
        </section>
        </PageAxis>
      </main>
      <footer className="terra-footer terra-container"><Link to="/" className="terra-brand"><Orbit size={21} /> YatTerra</Link><span>{c.footer}</span><span>© {new Date().getFullYear()} YatTerra</span></footer>
    </div>
  )
}
