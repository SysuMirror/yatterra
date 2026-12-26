import { useSyncExternalStore } from 'react'

/**
 * 首页(landing)三语支持:en / zh-CN / zh-HK(粤语书面语)。
 * 字典以 zh-CN 为基准形状,en 与 zh-HK 必须保持同构(数组长度一致)。
 * 切换即写 localStorage 并同步 document.documentElement.lang。
 */
export type Lang = 'en' | 'zh-CN' | 'zh-HK'

export const LANGS: { id: Lang; short: string; label: string }[] = [
  { id: 'en', short: 'EN', label: 'English' },
  { id: 'zh-CN', short: '简', label: '简体中文' },
  { id: 'zh-HK', short: '粤', label: '廣東話' },
]

const STORAGE_KEY = 'yatterra_landing_lang'

function detect(): Lang {
  try {
    const saved = localStorage.getItem(STORAGE_KEY)
    if (saved === 'en' || saved === 'zh-CN' || saved === 'zh-HK') return saved
    const nav = navigator.language || ''
    if (/^zh-(HK|TW|MO)/i.test(nav)) return 'zh-HK'
    if (/^zh/i.test(nav)) return 'zh-CN'
    if (/^en/i.test(nav)) return 'en'
  } catch { /* SSR / privacy mode */ }
  return 'zh-CN'
}

let current: Lang = detect()
const listeners = new Set<() => void>()

export function setLandingLang(lang: Lang) {
  current = lang
  try { localStorage.setItem(STORAGE_KEY, lang) } catch { /* ignore */ }
  document.documentElement.lang = lang
  listeners.forEach(fn => fn())
}

function subscribe(fn: () => void) {
  listeners.add(fn)
  return () => { listeners.delete(fn) }
}

export function useLandingLang(): Lang {
  return useSyncExternalStore(subscribe, () => current, () => current)
}

export function useLandingCopy() {
  return COPY[useLandingLang()]
}

/* ────────────────────────── zh-CN(基准) ────────────────────────── */

const zhCN = {
  htmlLang: 'zh-CN' as Lang,
  nav: { why: '这一层', path: '第三条路', layers: '怎么工作', start: '从哪开始', reports: '技术报告' },
  login: '进入控制台',
  loginPage: {
    eyebrow: '为已经在你手里的设备',
    heroTitle: ['把已有的设备，', '接成能跑模型的一层。'],
    heroDesc: '不用先买一朵公有云，也不用自己养一整套集群。登录之后，从你已经有的机器开始。',
    healthChecking: '检查中…',
    healthOk: '所有系统运行正常',
    healthError: '部分服务异常',
    secure: '安全连接 · 私有部署',
    cardTitle: '登录 YatTerra',
    cardDesc: '登录控制台，开始管理你的集群、模型与工作负载。',
    userLabel: '用户名',
    userPlaceholder: '输入用户名',
    passLabel: '密码',
    passPlaceholder: '输入密码',
    submit: '登录控制台',
    submitting: '正在验证...',
    guest: '先看看，不注册',
    guestHint: '以游客身份进入控制台，无需账号。',
    noAccount: '还没有账号？请联系管理员开通，或先用游客身份体验。',
    otherMethods: '其他登录方式',
    backHome: '返回 YatTerra 项目首页',
    errLogin: '登录失败',
    errGuest: '游客登录失败',
    oauth: {
      ssemarket: 'SSE Market 授权失败',
      unisso: 'UniSSO 授权失败',
      missing_params: 'OAuth 回调参数缺失',
      invalid_state: 'OAuth state 验证失败，请重试',
      no_token: '未获取到授权令牌',
      generic: '授权失败',
    },
  },
  brandAria: 'YatTerra 首页',
  brandMark: '基础设施',
  hero: {
    eyebrow: '为已经在你手里的设备',
    title: ['把已有的设备，', '接成能跑模型的一层。'],
    description: '不用先买一朵公有云，也不用自己养一整套集群。YatTerra 把连接、调度和运维补在你已经拥有的机器上。',
    primary: '进入 YatTerra',
    secondary: '从哪开始',
    promises: ['内网设备有清晰入口', '一块 GPU 也能进调度', '部署和权限不用每个项目重做'],
    bottom: '从你已经有的机器开始。',
    meter: ['已有设备', '同一套入口与调度'],
    motion: { reduced: '已减少动态', paused: '播放动效', playing: '暂停动效' },
  },
  thesis: {
    eyebrow: '同一段路',
    lines: ['动力、计算、容量都走完了。', '承载智能的这一级还没有。'],
    desc: '从少数机构的专属能力，到每个人都能接上的公共设施。动力走完了，计算走完了，容量也走完了——智能的承载层，还没有。',
    noteLead: 'AI 的下一步，不只是让更多人调用模型。',
    noteStrong: '而是让更多人拥有承载模型、工作流与创造的基础设施。',
    arcAria: '每一项能力从少数机构专属走向每个人可用的阶梯图；承载智能的一级仍然缺失，由 YatTerra 补上',
    arcAxis: { scarce: '少数组织专属', universal: '每一个人' },
    steps: [
      { era: '1880s — 1900s', title: '动力', note: '工厂的蒸汽机 → 走进每个插座' },
      { era: '1970s — 2010s', title: '计算', note: '机构的大型机 → 口袋里的手机' },
      { era: '2006 — 2020s', title: '容量', note: '自建的机房 → 按需租用的云' },
      { era: 'NOW · 缺失的一级', title: '承载智能的一层', note: '模型人人可及，这一层还不是' },
    ],
    yatterraBox: { title: '把缺失的一级补上', note: '让承载智能的基础设施也普惠' },
    scale: { was: '曾经：少数机构的能力', goal: '目标：每个人都能接上' },
  },
  explorer: {
    eyebrow: '从哪开始',
    lines: ['从你已经有的东西开始。', '一台设备、一组节点，或一个想法。'],
    desc: '一台工作站、一组实验室的机器，或一个要跑起来的想法。先认出你的起点。',
    tabsAria: '选择基础设施起点',
    points: [
      { key: 'device' as const, label: '一台设备', eyebrow: '家庭与工作室', title: '让一台闲置设备，重新成为生产力。', text: '把手边的工作站变成自己的节点。模型、数据和计算留在身边，服务从这里连出去。', nodes: ['本地 GPU', '可控入口', '你的项目'], tags: ['本地模型', '个人工作流', '可控访问'] },
      { key: 'network' as const, label: '一组节点', eyebrow: '校园与实验室', title: '把分散的算力，组织成一个整体。', text: '课程环境、科研任务和共享 GPU，在同一套权限里协作。不同地点的机器也可以共享连接和调度。', nodes: ['校园节点', '实验室 GPU', '共享资源'], tags: ['共享 GPU', '科研环境', '课程项目'] },
      { key: 'idea' as const, label: '一个想法', eyebrow: '团队与研究项目', title: '让一个想法拥有持续运行的环境。', text: '从一个原型到持续运行的服务。连接、部署和协作交给这一层，团队留在想法上。', nodes: ['模型 / Agent', '运行环境', '可访问的服务'], tags: ['应用部署', '团队协作', 'Agent 服务'] },
    ],
    illusAria: {
      device: '靠近看这台工作站和显卡，还在原来的桌上',
      network: '走廊上看见三间房，每间房里的机器都留在自己的桌上',
      idea: '人离开了，台灯灭了，这台工作站还亮着',
    },
  },
  why: {
    eyebrow: '这一层',
    lines: ['连出去，排上队，', '然后一直跑着。'],
    desc: '机器留在原来的地方。入口、调度和运维补在这一层，模型在上面跑。',
    constraints: [
      { label: '01', title: '一个入口', description: '校园网、家庭宽带、实验室网络。人留在内网，访问从这一层出去，而且可控。', detail: '内网设备 → 统一入口' },
      { label: '02', title: '同一套调度', description: '一块 GPU 也能进队列。散在不同地方的机器，不再各自闲着。', detail: '设备 → 调度 → 工作负载' },
      { label: '03', title: '建一次就够', description: '部署、权限和观测放在这一层。下一个项目接着用。', detail: '配置一次 → 持续运行' },
    ],
    gap: { eyebrow: '断层', title: '云很贵，设备在内网里闲着。', text: '一个人的公司、初创、小实验室、兴趣团体和家庭，手里已经有机器，却没有按这个规模设计的基础设施。' },
  },
  layers: {
    eyebrow: '怎么工作',
    lines: ['四层，对上前面的三刀。', '智能是跑起来的结果。'],
    desc: '连接对上连不上，编排对上排不上，运维对上养不起。模型、Agent 和工具跑在这三层上面。',
    stackHeading: ['四层', '选一层，看它补上哪一刀'],
    layers: [
      { number: '01', english: 'CONNECT', title: '连接', description: '跨过网络边界', detail: '通过内网穿透与统一入口，为分散设备建立可控的访问路径。网络位置不再决定服务能被谁使用。', tags: ['内网穿透', '统一入口', '域名路由'] },
      { number: '02', english: 'ORCHESTRATE', title: '编排', description: '让设备成为资源', detail: '通过 Kubernetes / K3s 组织节点、容器与工作负载。让部署、调度和生命周期在同一个平台中被管理。', tags: ['K3s / Kubernetes', 'GPU 资源', '容器生命周期'] },
      { number: '03', english: 'INFERENCE', title: '智能', description: '让模型参与工作', detail: '把 GPU、模型、Agent 和 MCP 工具连接起来。从一次模型调用，到能够持续运行的 AI 应用。', tags: ['模型服务', 'Agent 编排', 'MCP 工具'] },
      { number: '04', english: 'OBSERVE', title: '运维', description: '让运行长期可靠', detail: '围绕工作负载组织权限、监控与审计。让资源如何使用、问题发生在哪里，都有清晰的记录与边界。', tags: ['访问权限', '运行观测', '操作审计'] },
    ],
    rail: '统一的权限、观测与审计，贯穿每一层。',
    railLabel: '贯穿每一层',
    layerAria: '四层架构示意：',
    workflow: {
      eyebrow: 'FROM IDEA TO SERVICE',
      title: ['给想法一条', '完整的落地路径。'],
      text: ['从代码、容器到模型服务，', '把日常开发接进同一套基础设施。'],
      tags: ['开发', '部署', '运行'],
    },
  },
  thirdPath: {
    eyebrow: '第三条路',
    lines: ['公有云卖托管，', '自建换的是人力。'],
    desc: '公有云用账单换托管和规模。自己建，用人力换控制。YatTerra 用你已经有的机器，补上连接、编排和运维。',
    choices: [
      { index: '01 / 公有云', title: '公有云', text: '能力完整，按企业的预算和规模来定价。弹性在，账单也在。', foot: '托管与弹性 · 长期账单' },
      { index: '02 / YatTerra', title: 'YatTerra', text: '内网设备、闲置算力和本地数据，接进同一套入口、调度和运维。', foot: '用现成的机器 · 补上那一层' },
      { index: '03 / 自建', title: '私有云 / 下云', text: '控制权在自己手里，网络、集群和长期运维也在自己手里。', foot: '自主控制 · 运维人力' },
    ],
  },
  scenarios: {
    eyebrow: '04 — MANY PLACES, ONE PLATFORM',
    lines: ['创新会发生在任何地方，', '基础设施也应该在那里。'],
    desc: '校园、家庭、工作室、实验室与小团队，只是不同的起点。底层需要的是同一条连接资源、模型与人的路径。',
    items: [
      { label: '01 / CAMPUS', title: '校园与实验室', description: '课程环境、科研任务与共享 GPU，在清晰的权限边界中协作，让设备资源服务更多人。', tags: ['共享 GPU', '科研环境', '课程项目'], caption: '共享 GPU · 权限边界' },
      { label: '02 / HOME LAB', title: '家庭与工作室', description: '把手边的工作站变成自己的 AI 节点。模型、数据和计算留在身边，服务从这里连接出去。', tags: ['本地模型', '个人工作流', '可控访问'], caption: '本地模型 · 可控访问' },
      { label: '03 / SMALL TEAMS', title: '团队与研究项目', description: '从一个原型到持续运行的服务。把连接、部署和协作交给平台，让团队专注于想法本身。', tags: ['应用部署', '团队协作', 'Agent 服务'], caption: '部署 · 协作 · Agent' },
    ],
    ariaPrefix: '场景示意：',
  },
  reportsSection: {
    eyebrow: '技术报告',
    lines: ['取舍写在报告里。', '可以先读，再进来。'],
    desc: '一个多租户算力平台，本需一整队 SRE 和 SecOps；这里只有一个管理员。于是运维大量交给自动化与语言模型——直到匿名访客真的碰到了宿主凭据。这七份报告记下的，是守住这条线的三条不变量：确定性的放置与准入、每个边界都默认失败关闭、以及任何 Agent 可改动之物都需人工把关的 compare-and-swap。同三条不变式层层复现，一直落到终端：一个会话在其容器之外存活，靠的是唯一的活性判据、单写租约，与乐观的修订守卫。',
    leads: ['连不上的时候，入口和调度怎么接。', '模型进了平台之后，助手和工具怎么受控。', '没有运维团队时，这一层怎么自己保持可靠。', '访客会话也能碰到主机时，哪一层必须默认关上。', '平台要长大，生命周期的边界怎么划清。', '容器秒生秒死，终端会话怎么活下来。', '扫到问题之后，谁来判断、怎么处置、又怎么安全公开。'],
    readMore: '打开这份报告',
  },
  closing: {
    eyebrow: 'YatTerra',
    lines: ['把已有的设备，', '接成能跑模型的一层。'],
    description: 'Yat 来自中山大学。Terra 是大地。这个名字只解释到这里。前面补上的，是让已有的设备成为基础设施的那一层。',
    primary: '进入 YatTerra',
  },
  footer: '为真实世界构建的 AI-native 基础设施',
  illus: {
    networkAria: '六类资源接进同一个调度。点一个节点，看它的路径。',
    onPremBody: '闲置 12×A100',
    workflowAria: '三步工作流：Connect、Deploy、Observe',
    workflowNotes: ['接入集群与数据源', '编排推理与批任务', '指标、追踪、告警'],
    hero: {
      hint: '点一个节点',
      core: '调度',
      nodes: [
        { title: '工作站', body: '一块本地 GPU', detail: '机器留在原地。调度只取它此刻跑得动的那一份。' },
        { title: '校园节点', body: '实验室共享', detail: '课程和科研进同一套权限，不用每门课各接一次。' },
        { title: '家庭节点', body: '宽带后面', detail: '人在内网里。入口从这里出去，访问仍然可控。' },
        { title: '统一入口', body: '谁能进，从哪进', detail: '入口记在这一层，不记在每一台机器上。' },
        { title: '模型服务', body: '一直在跑', detail: '一次调用变成一个持续在线的服务。' },
        { title: '观测', body: '出问题看得到', detail: '用量、失败和权限留在同一本记录里。' },
      ],
    },
    gap: {
      aria: '三步看断层：公有云的账单，内网里闲着的机器，然后接到同一套调度。',
      cloudTitle: '云端推理', cloudNote: '按 token 计费 · 排队',
      idleTitle: '内网闲置', idleNote: 'GPU 吃灰 · 无编排',
      bridge: '内网设备 → 同一套调度',
      frames: [
        { kicker: '公有云', title: '按机构计价', rows: ['按量计费', '排队等待', '账单按月'] },
        { kicker: '内网', title: '机器在，但用不上', rows: ['利用率很低', '没有入口', '没有调度'] },
        { kicker: 'YatTerra', title: '接进同一套调度', rows: ['一个入口', '一条队列', '一本记录'] },
      ],
    },
    explorerBeats: {
      device: ['机器留在桌上，GPU 先被认出来。', '入口从这台机器出去，访问仍然可控。', '模型和服务从这里一直跑着。'],
      network: ['四个地点的机器还各在各的网络里。', '它们进同一张网，但还没排上队。', '一条调度同时看到校园、实验室和家里的卡。'],
      idea: ['先有一个要跑起来的想法。', '运行时把模型、Agent 和队列放在一起。', '外面看到的是一个一直在线的服务。'],
    },
    rootsAria: '四条根：连接、编排、运维、模型。点一条看它长出来。',
    roots: ['连接', '编排', '运维', '模型'],
    stills: {
      heroAlt: '夜里的一间房。木桌上有台灯和黑屏显示器，旁边是一台开着侧板的工作站。',
      pathAlt: '左边是别人的机房，中间是这间房和这台机器，右边是自己要收拾的一堆线材和机柜。',
      layerAlt: '机器留在这张桌上。门开着，另一间房里的另一台机器也留在原地。',
      rootsAlt: '夜里结束时，工作站还在原来的桌上，门开了一条缝。',
      pathCaption: '第三条路',
      layerCaption: '这一层',
      rootsCaption: '机器还在原来的房间',
    },
  },
}

export type LandingCopy = typeof zhCN

/* ────────────────────────── en ────────────────────────── */

const en: LandingCopy = {
  htmlLang: 'en',
  nav: { why: 'The layer', path: 'A third path', layers: 'How it works', start: 'Where to start', reports: 'Reports' },
  login: 'Enter console',
  loginPage: {
    eyebrow: 'For the machines you already have',
    heroTitle: ['Turn the machines you have', 'into a layer that runs models.'],
    heroDesc: 'No need to buy a public cloud first, and no need to staff a whole cluster. After you sign in, start from the machines you already have.',
    healthChecking: 'Checking…',
    healthOk: 'All systems operational',
    healthError: 'Some services degraded',
    secure: 'Secure connection · Private deployment',
    cardTitle: 'Sign in to YatTerra',
    cardDesc: 'Sign in to the console and start managing your clusters, models and workloads.',
    userLabel: 'Username',
    userPlaceholder: 'Enter username',
    passLabel: 'Password',
    passPlaceholder: 'Enter password',
    submit: 'Sign in',
    submitting: 'Verifying…',
    guest: 'Just browsing, no account',
    guestHint: 'Enter the console as a guest — no account needed.',
    noAccount: 'No account yet? Ask an administrator to set one up, or try guest mode first.',
    otherMethods: 'Other sign-in methods',
    backHome: 'Back to YatTerra home',
    errLogin: 'Sign-in failed',
    errGuest: 'Guest sign-in failed',
    oauth: {
      ssemarket: 'SSE Market authorization failed',
      unisso: 'UniSSO authorization failed',
      missing_params: 'Missing OAuth callback parameters',
      invalid_state: 'OAuth state verification failed, please retry',
      no_token: 'No authorization token received',
      generic: 'Authorization failed',
    },
  },
  brandAria: 'YatTerra home',
  brandMark: 'Infrastructure',
  hero: {
    eyebrow: 'For the machines you already have',
    title: ['Turn the machines you have', 'into a layer that runs models.'],
    description: 'No need to buy a public cloud first, and no need to staff a whole cluster. YatTerra adds connectivity, scheduling, and operations on hardware you already own.',
    primary: 'Enter YatTerra',
    secondary: 'Where to start',
    promises: ['A clear path in from the intranet', 'One GPU can join the schedule', 'Deployments and permissions are not rebuilt per project'],
    bottom: 'Start from the machines you already have.',
    meter: ['Machines you have', 'One entry, one schedule'],
    motion: { reduced: 'Motion reduced', paused: 'Play motion', playing: 'Pause motion' },
  },
  thesis: {
    eyebrow: 'The same road',
    lines: ['Power, computing, and capacity already walked it.', 'The layer that carries intelligence has not.'],
    desc: 'From a capability reserved for a few institutions, to a public utility anyone can plug into. Power walked it, computing walked it, capacity walked it — the layer that carries intelligence has not.',
    noteLead: 'The next step for AI is not just letting more people call models.',
    noteStrong: 'It is letting more people own the infrastructure that carries models, workflows, and creation.',
    arcAria: 'A staircase of capabilities moving from a few institutions to everyone; the layer that carries intelligence is still missing — YatTerra fills it in',
    arcAxis: { scarce: 'A few institutions only', universal: 'Everyone' },
    steps: [
      { era: '1880s — 1900s', title: 'Power', note: 'Factory steam engines → every wall socket' },
      { era: '1970s — 2010s', title: 'Computing', note: 'Institutional mainframes → the phone in your pocket' },
      { era: '2006 — 2020s', title: 'Capacity', note: 'Self-built server rooms → cloud rented on demand' },
      { era: 'NOW · The missing layer', title: 'The layer that carries intelligence', note: 'Models are within everyone\'s reach — this layer is not yet' },
    ],
    yatterraBox: { title: 'Filling in the missing layer', note: 'Making intelligence-bearing infrastructure universal too' },
    scale: { was: 'Once: the capability of a few institutions', goal: 'Goal: everyone can plug in' },
  },
  explorer: {
    eyebrow: 'Where you start',
    lines: ['Start from what you already have.', 'A machine, a set of nodes, or an idea.'],
    desc: 'A workstation, a set of lab machines, or an idea that needs to keep running. Find your starting point first.',
    tabsAria: 'Choose an infrastructure starting point',
    points: [
      { key: 'device', label: 'A machine', eyebrow: 'Home and studio', title: 'Turn an idle machine back into a working node.', text: 'The workstation on your desk becomes your node. Models, data, and compute stay nearby. Services connect outward from here.', nodes: ['Local GPU', 'Controlled entry', 'Your projects'], tags: ['Local models', 'Personal workflows', 'Controlled access'] },
      { key: 'network', label: 'A set of nodes', eyebrow: 'Campus and lab', title: 'Organize scattered compute into one whole.', text: 'Course environments, research jobs, and shared GPUs collaborate inside one permission boundary. Machines in different places share connectivity and scheduling.', nodes: ['Campus nodes', 'Lab GPUs', 'Shared resources'], tags: ['Shared GPUs', 'Research environments', 'Course projects'] },
      { key: 'idea', label: 'An idea', eyebrow: 'Teams and research', title: 'Give an idea a place to keep running.', text: 'From a prototype to a service that stays up. Connectivity, deployment, and collaboration sit on this layer. The team stays on the idea.', nodes: ['Model / Agent', 'Runtime', 'Reachable service'], tags: ['App deployment', 'Team collaboration', 'Agent services'] },
    ],
    illusAria: {
      device: 'Closer on this workstation and its graphics card, still on the same desk',
      network: 'A hallway and three rooms. Each machine stays on its own desk',
      idea: 'The person is gone, the lamp is off, and this workstation is still on',
    },
  },
  why: {
    eyebrow: 'The layer',
    lines: ['Reachable, scheduled,', 'and still running.'],
    desc: 'The machines stay where they are. This layer adds the entry, the schedule, and the operations. Models run on top.',
    constraints: [
      { label: '01', title: 'One entry', description: 'Campus networks, home broadband, lab networks. People stay on the intranet. Access leaves through this layer, and stays controlled.', detail: 'Intranet machines → one entry' },
      { label: '02', title: 'One schedule', description: 'A single GPU can join the queue. Machines in different places stop sitting idle on their own.', detail: 'Machines → schedule → workloads' },
      { label: '03', title: 'Built once', description: 'Deployment, permissions, and observability live on this layer. The next project keeps them.', detail: 'Set up once → keep running' },
    ],
    gap: { eyebrow: 'The gap', title: 'Cloud is expensive. Machines sit idle on the intranet.', text: 'One-person companies, startups, small labs, clubs, and homes already have machines, and no infrastructure designed for that scale.' },
  },
  layers: {
    eyebrow: 'How it works',
    lines: ['Four layers, mapped to the three gaps.', 'Intelligence is what runs on top.'],
    desc: 'Connect answers machines you cannot reach. Orchestration answers machines with no schedule. Operations answers a layer with no staff. Models, agents, and tools run on those three.',
    stackHeading: ['Four layers', 'Pick one to see which gap it closes'],
    layers: [
      { number: '01', english: 'CONNECT', title: 'Connect', description: 'Across network boundaries', detail: 'Tunnels and a unified entry build controllable access paths for scattered devices. Network location no longer decides who can use a service.', tags: ['Intranet tunneling', 'Unified entry', 'Domain routing'] },
      { number: '02', english: 'ORCHESTRATE', title: 'Orchestrate', description: 'Devices become resources', detail: 'Kubernetes / K3s organizes nodes, containers and workloads. Deployment, scheduling and lifecycle are managed in one platform.', tags: ['K3s / Kubernetes', 'GPU resources', 'Container lifecycle'] },
      { number: '03', english: 'INFERENCE', title: 'Intelligence', description: 'Models join the work', detail: 'Connect GPUs, models, agents and MCP tools. From a single model call to AI applications that keep running.', tags: ['Model serving', 'Agent orchestration', 'MCP tools'] },
      { number: '04', english: 'OBSERVE', title: 'Operate', description: 'Keep it running reliably', detail: 'Permissions, monitoring and auditing around workloads. How resources are used and where problems happen stay recorded and bounded.', tags: ['Access control', 'Runtime observability', 'Operation audit'] },
    ],
    rail: 'Unified permissions, observability and auditing across every layer.',
    railLabel: 'Across every layer',
    layerAria: 'Four-layer architecture: ',
    workflow: {
      eyebrow: 'FROM IDEA TO SERVICE',
      title: ['Give an idea a', 'complete path to production.'],
      text: ['From code and containers to model serving,', 'wire everyday development into the same infrastructure.'],
      tags: ['Develop', 'Deploy', 'Run'],
    },
  },
  thirdPath: {
    eyebrow: 'A third path',
    lines: ['Public cloud sells hosting.', 'Self-hosting spends people.'],
    desc: 'Public cloud trades a bill for hosting and scale. Building it yourself trades staff time for control. YatTerra uses the machines you already have, and adds connectivity, orchestration, and operations.',
    choices: [
      { index: '01 / Public cloud', title: 'Public cloud', text: 'Complete capabilities, priced for an institution\'s budget and scale. Elasticity is there. So is the bill.', foot: 'Hosting and elasticity · a standing bill' },
      { index: '02 / YatTerra', title: 'YatTerra', text: 'Intranet machines, idle compute, and local data join one entry, one schedule, and one operations layer.', foot: 'Machines you already own · the missing layer' },
      { index: '03 / Self-hosted', title: 'Private cloud / leaving the cloud', text: 'Control stays with you. So do the network, the cluster, and the long-term operations.', foot: 'Control stays with you · so does the staff time' },
    ],
  },
  scenarios: {
    eyebrow: '04 — MANY PLACES, ONE PLATFORM',
    lines: ['Innovation happens anywhere —', 'infrastructure should be there too.'],
    desc: 'Campuses, homes, studios, labs and small teams are just different starting points. What the bottom layer needs is the same path connecting resources, models and people.',
    items: [
      { label: '01 / CAMPUS', title: 'Campus & labs', description: 'Course environments, research workloads and shared GPUs collaborate within clear permission boundaries, letting devices serve more people.', tags: ['Shared GPUs', 'Research environments', 'Course projects'], caption: 'Shared GPUs · permission boundaries' },
      { label: '02 / HOME LAB', title: 'Home & studios', description: 'Turn the workstation on your desk into your own AI node. Models, data and compute stay nearby; services connect outward from here.', tags: ['Local models', 'Personal workflows', 'Controlled access'], caption: 'Local models · controlled access' },
      { label: '03 / SMALL TEAMS', title: 'Teams & research projects', description: 'From a prototype to a continuously running service. Hand connectivity, deployment and collaboration to the platform, and focus on the idea itself.', tags: ['App deployment', 'Team collaboration', 'Agent services'], caption: 'Deploy · collaborate · agents' },
    ],
    ariaPrefix: 'Scenario: ',
  },
  reportsSection: {
    eyebrow: 'Reports',
    lines: ['The decisions are written down.', 'Read them before you come in.'],
    desc: 'A multi-tenant compute platform normally needs an SRE team and a SecOps team; ours has one administrator. Operations are therefore handed largely to automation and language-model agents — until an anonymous guest really did reach host credentials. These seven reports record the three invariants that hold the line: deterministic placement and admission, fail-closed safety at every boundary, and human-gated compare-and-swap for anything an agent may change. The same three recur layer by layer, down to the terminal, where a session outlives the container it runs in under one liveness oracle, a single-writer lease, and an optimistic revision guard.',
    leads: ['When machines cannot be reached: how entry and scheduling are joined.', 'Once models are on the platform: how assistants and tools stay governed.', 'With no operations team: how the layer keeps itself reliable.', 'When a guest session can reach the host: what stays shut by default.', 'As the platform grows: how its lifecycle boundaries are drawn.', 'When containers live and die in seconds: how a terminal survives.', 'After a finding surfaces: how it is judged, acted on, and published safely.'],
    readMore: 'Open this report',
  },
  closing: {
    eyebrow: 'YatTerra',
    lines: ['Turn the machines you have', 'into a layer that runs models.'],
    description: 'Yat comes from Sun Yat-sen University. Terra is the ground. The name stops there. What this page is about is the layer that turns machines you already have into infrastructure.',
    primary: 'Enter YatTerra',
  },
  footer: 'AI-native infrastructure built for the real world',
  illus: {
    networkAria: 'Six kinds of resources joining one schedule. Select a node to see its path.',
    onPremBody: 'idle 12×A100',
    workflowAria: 'Three-step workflow: Connect, Deploy, Observe',
    workflowNotes: ['Connect clusters & data sources', 'Orchestrate inference & batch jobs', 'Metrics, tracing, alerts'],
    hero: {
      hint: 'Select a node',
      core: 'Schedule',
      nodes: [
        { title: 'Workstation', body: 'One local GPU', detail: 'The machine stays where it is. The schedule only takes the share it can run.' },
        { title: 'Campus node', body: 'Shared lab', detail: 'Courses and research share one permission boundary, instead of a setup per class.' },
        { title: 'Home node', body: 'Behind broadband', detail: 'The person stays on the intranet. The entry leaves from here, and access stays controlled.' },
        { title: 'One entry', body: 'Who gets in, and where', detail: 'The entry is recorded on this layer, not on every machine.' },
        { title: 'Model service', body: 'Keeps running', detail: 'A single call becomes a service that stays online.' },
        { title: 'Observe', body: 'Failures stay visible', detail: 'Usage, failures, and permissions stay in one record.' },
      ],
    },
    gap: {
      aria: 'Three steps: the public-cloud bill, machines idle on the intranet, then one shared schedule.',
      cloudTitle: 'Cloud inference', cloudNote: 'Pay per token · queuing',
      idleTitle: 'Idle on the intranet', idleNote: 'GPUs gathering dust · no orchestration',
      bridge: 'Intranet machines → one schedule',
      frames: [
        { kicker: 'Public cloud', title: 'Priced for institutions', rows: ['Metered', 'Queued', 'A monthly bill'] },
        { kicker: 'Intranet', title: 'The machines are there, unused', rows: ['Low utilization', 'No entry', 'No schedule'] },
        { kicker: 'YatTerra', title: 'Joined to one schedule', rows: ['One entry', 'One queue', 'One record'] },
      ],
    },
    explorerBeats: {
      device: ['The machine stays on the desk. The GPU is recognized first.', 'An entry leaves this machine, and access stays controlled.', 'Models and services keep running from here.'],
      network: ['Machines in four places are still on four networks.', 'They share a network, and still need a schedule.', 'One schedule sees the campus, the lab, and the card at home.'],
      idea: ['Start with something that needs to keep running.', 'The runtime holds the model, the agent, and the queue.', 'What the outside sees is a service that stays online.'],
    },
    rootsAria: 'Four roots: connect, orchestrate, operate, models. Select one to see it grow.',
    roots: ['Connect', 'Orchestrate', 'Operate', 'Models'],
    stills: {
      heroAlt: 'A room at night. A lamp and a dark monitor on a wooden desk, and a workstation with the side open beside them.',
      pathAlt: 'Someone else’s server hall on the left, this room and this machine in the middle, and a closet of unfinished racks and cables on the right.',
      layerAlt: 'The machine stays on this desk. The door is open, and another machine stays in the next room.',
      rootsAlt: 'At the end of the night the workstation is still on the same desk, and the door is ajar.',
      pathCaption: 'A third path',
      layerCaption: 'The layer',
      rootsCaption: 'The machine is still in its room',
    },
  },
}

/* ────────────────────────── zh-HK(廣東話) ────────────────────────── */

const zhHK: LandingCopy = {
  htmlLang: 'zh-HK',
  nav: { why: '呢一層', path: '第三條路', layers: '點樣運作', start: '由邊度開始', reports: '技術報告' },
  login: '入控制台',
  loginPage: {
    eyebrow: '為你手上已經有嘅設備',
    heroTitle: ['將已有嘅設備，', '接成跑到模型嘅一層。'],
    heroDesc: '唔使先買一朵公有雲，亦唔使自己養成套集群。登入之後，由你已經有嘅機器開始。',
    healthChecking: '檢查緊…',
    healthOk: '所有系統正常運行',
    healthError: '部分服務異常',
    secure: '安全連接 · 私有部署',
    cardTitle: '登入 YatTerra',
    cardDesc: '登入控制台，開始管理你嘅集群、模型同工作負載。',
    userLabel: '用戶名',
    userPlaceholder: '輸入用戶名',
    passLabel: '密碼',
    passPlaceholder: '輸入密碼',
    submit: '登入控制台',
    submitting: '驗證緊...',
    guest: '睇睇先，唔註冊',
    guestHint: '以遊客身份入控制台，唔使帳號。',
    noAccount: '仲未有用戶？搵管理員開通，或者先用遊客身份體驗。',
    otherMethods: '其他登入方式',
    backHome: '返 YatTerra 項目首頁',
    errLogin: '登入失敗',
    errGuest: '遊客登入失敗',
    oauth: {
      ssemarket: 'SSE Market 授權失敗',
      unisso: 'UniSSO 授權失敗',
      missing_params: 'OAuth 回調參數缺失',
      invalid_state: 'OAuth state 驗證失敗，請重試',
      no_token: '未攞到授權令牌',
      generic: '授權失敗',
    },
  },
  brandAria: 'YatTerra 首頁',
  brandMark: '基礎設施',
  hero: {
    eyebrow: '為你手上已經有嘅設備',
    title: ['將已有嘅設備，', '接成跑到模型嘅一層。'],
    description: '唔使先買一朵公有雲，亦唔使自己養成套集群。YatTerra 將連接、調度同運維，補喺你已經擁有嘅機器上面。',
    primary: '入嚟 YatTerra',
    secondary: '由邊度開始',
    promises: ['內網設備有清晰入口', '一塊 GPU 都入到調度', '部署同權限唔使每個項目重做'],
    bottom: '由你已經有嘅機器開始。',
    meter: ['已有設備', '同一套入口同調度'],
    motion: { reduced: '已減少動態', paused: '播放動效', playing: '暫停動效' },
  },
  thesis: {
    eyebrow: '同一條路',
    lines: ['動力、計算、容量都行完。', '承載智能呢一級仲未有。'],
    desc: '由少數機構嘅專屬能力，到人人都用得嘅公共設施。動力行過，計算行過，容量又行過——到承載智能呢一層，仲未行完。',
    noteLead: 'AI 嘅下一步，唔止係畀更多人調用模型，',
    noteStrong: '仲係畀更多人擁有一套承載模型、工作流同創造嘅基礎設施。',
    arcAria: '每一種能力由少數機構專屬，行到人人都用得嘅階梯圖；承載智能嗰級仲未喺度，由 YatTerra 補上',
    arcAxis: { scarce: '少數機構專屬', universal: '每一個人' },
    steps: [
      { era: '1880s — 1900s', title: '動力', note: '工廠嘅蒸汽機 → 去到每個插座' },
      { era: '1970s — 2010s', title: '計算', note: '機構嘅大型主機 → 袋住嘅手機' },
      { era: '2006 — 2020s', title: '容量', note: '自己起嘅機房 → 要用先租嘅雲' },
      { era: 'NOW · 缺失嗰級', title: '承載智能嘅一層', note: '模型個個都用到，呢層就仲未' },
    ],
    yatterraBox: { title: '補返缺失嗰一級', note: '令承載智能嘅基礎設施一樣咁普惠' },
    scale: { was: '以前：少數機構嘅能力', goal: '目標：人人都接得上' },
  },
  explorer: {
    eyebrow: '由邊度開始',
    lines: ['由你已經有嘅嘢開始。', '一部設備、一組節點，或者一個諗頭。'],
    desc: '一部工作站、一組實驗室嘅機器，或者一個要跑起身嘅諗頭。先認出你嘅起點。',
    tabsAria: '揀一個基礎設施起點',
    points: [
      { key: 'device' as const, label: '一部設備', eyebrow: '屋企同工作室', title: '畀一部閒置機器，變返做一個節點。', text: '將手邊嘅工作站變做自己嘅節點。模型、數據同計算留喺身邊，服務由呢度連出去。', nodes: ['本地 GPU', '可控入口', '你嘅項目'], tags: ['本地模型', '個人工作流', '可控訪問'] },
      { key: 'network' as const, label: '一組節點', eyebrow: '校園同實驗室', title: '將散落嘅算力，組織成一個整體。', text: '課程環境、科研任務同共享 GPU，喺同一套權限入面協作。唔同地點嘅機器都可以共享連接同調度。', nodes: ['校園節點', '實驗室 GPU', '共享資源'], tags: ['共享 GPU', '科研環境', '課程項目'] },
      { key: 'idea' as const, label: '一個諗頭', eyebrow: '團隊同研究項目', title: '畀一個諗頭一個可以持續運行嘅環境。', text: '由一個原型到持續運行嘅服務。連接、部署同協作交畀呢一層，團隊留返喺個諗頭度。', nodes: ['模型 / Agent', '運行環境', '用得到嘅服務'], tags: ['應用部署', '團隊協作', 'Agent 服務'] },
    ],
    illusAria: {
      device: '近睇呢部工作站同顯卡，仲喺原來張枱上面',
      network: '走廊睇到三間房，每間房嘅機器都留喺自己張枱',
      idea: '人走咗，檯燈熄咗，呢部工作站仲亮住',
    },
  },
  why: {
    eyebrow: '呢一層',
    lines: ['連出去，排到隊，', '然後一路跑住。'],
    desc: '部機留喺原來嘅地方。入口、調度同運維補喺呢一層，模型喺上面跑。',
    constraints: [
      { label: '01', title: '一個入口', description: '校園網、屋企寬頻、實驗室網絡。人留喺內網，訪問由呢一層出，而且可控。', detail: '內網設備 → 統一入口' },
      { label: '02', title: '同一套調度', description: '一塊 GPU 都入到隊列。散喺唔同地方嘅機器，唔使再各自閒住。', detail: '設備 → 調度 → 工作負載' },
      { label: '03', title: '起一次就夠', description: '部署、權限同觀測放喺呢一層。下一個項目接著用。', detail: '配置一次 → 持續運行' },
    ],
    gap: { eyebrow: '斷層', title: '雲好貴，設備喺內網度閒住。', text: '一個人嘅公司、初創、細實驗室、興趣小組同屋企，手上已經有機器，但冇一套按呢個規模設計嘅基礎設施。' },
  },
  layers: {
    eyebrow: '點樣運作',
    lines: ['四層，對上前面三刀。', '智能係跑起身之後嘅結果。'],
    desc: '連接對上連唔上，編排對上排唔上，運維對上養唔起。模型、Agent 同工具，跑喺呢三層上面。',
    stackHeading: ['四層', '揀一層，睇佢補上邊一刀'],
    layers: [
      { number: '01', english: 'CONNECT', title: '連接', description: '跨過網絡邊界', detail: '透過內網穿透同統一入口，為分散設備建立可控嘅訪問路徑。網絡位置唔再決定個服務畀邊個用。', tags: ['內網穿透', '統一入口', '域名路由'] },
      { number: '02', english: 'ORCHESTRATE', title: '編排', description: '令設備變做資源', detail: '透過 Kubernetes / K3s 組織節點、容器同工作負載。部署、調度同生命週期，喺同一個平台度管理。', tags: ['K3s / Kubernetes', 'GPU 資源', '容器生命週期'] },
      { number: '03', english: 'INFERENCE', title: '智能', description: '令模型參與工作', detail: '將 GPU、模型、Agent 同 MCP 工具駁埋一齊。由一次模型調用，到可以持續運行嘅 AI 應用。', tags: ['模型服務', 'Agent 編排', 'MCP 工具'] },
      { number: '04', english: 'OBSERVE', title: '運維', description: '令運行長期可靠', detail: '圍繞工作負載組織權限、監控同審計。資源點樣用、問題出喺邊，都有清晰嘅記錄同邊界。', tags: ['訪問權限', '運行觀測', '操作審計'] },
    ],
    rail: '統一嘅權限、觀測同審計，貫穿每一層。',
    railLabel: '貫穿每一層',
    layerAria: '四層架構示意：',
    workflow: {
      eyebrow: 'FROM IDEA TO SERVICE',
      title: ['畀每個諗頭一條', '完整嘅落地路徑。'],
      text: ['由代碼、容器到模型服務，', '將日常開發接駁入同一套基礎設施。'],
      tags: ['開發', '部署', '運行'],
    },
  },
  thirdPath: {
    eyebrow: '第三條路',
    lines: ['公有雲賣託管，', '自建換嘅係人手。'],
    desc: '公有雲用賬單換託管同規模。自己起，就用人手換控制。YatTerra 用你已經有嘅機器，補上連接、編排同運維。',
    choices: [
      { index: '01 / 公有雲', title: '公有雲', text: '能力齊，按企業嘅預算同規模嚟定價。彈性喺度，賬單都喺度。', foot: '託管同彈性 · 長期賬單' },
      { index: '02 / YatTerra', title: 'YatTerra', text: '內網設備、閒置算力同本地數據，接進同一套入口、調度同運維。', foot: '用現成嘅機器 · 補上嗰一層' },
      { index: '03 / 自建', title: '私有雲 / 下雲', text: '控制權喺自己手上，網絡、集群同長期運維都喺自己手上。', foot: '自己控制 · 運維人手' },
    ],
  },
  scenarios: {
    eyebrow: '04 — MANY PLACES, ONE PLATFORM',
    lines: ['創新喺邊度發生，', '基礎設施就應該喺邊度。'],
    desc: '校園、屋企、工作室、實驗室同細團隊，只係唔同嘅起點。底層需要嘅，係同一條連接資源、模型同人嘅路徑。',
    items: [
      { label: '01 / CAMPUS', title: '校園同實驗室', description: '課程環境、科研任務同共享 GPU，喺清晰嘅權限邊界入面協作，令設備資源幫到更多人。', tags: ['共享 GPU', '科研環境', '課程項目'], caption: '共享 GPU · 權限邊界' },
      { label: '02 / HOME LAB', title: '屋企同工作室', description: '將手邊嘅工作站變做自己嘅 AI 節點。模型、數據同計算留喺身邊，服務由呢度連出去。', tags: ['本地模型', '個人工作流', '可控訪問'], caption: '本地模型 · 可控訪問' },
      { label: '03 / SMALL TEAMS', title: '團隊同研究項目', description: '由一個原型到持續運行嘅服務。將連接、部署同協作交畀平台，令團隊專注返喺個諗頭度。', tags: ['應用部署', '團隊協作', 'Agent 服務'], caption: '部署 · 協作 · Agent' },
    ],
    ariaPrefix: '場景示意：',
  },
  reportsSection: {
    eyebrow: '技術報告',
    lines: ['取捨寫喺報告入面。', '可以先讀，再入嚟。'],
    desc: '一個多租戶算力平台，本需一整隊 SRE 同 SecOps；呢度淨係一個管理員。所以運維好多交晒畀自動化同語言模型——直到真係有匿名訪客摸到宿主憑據。呢七份報告記低嘅，係守住條線嘅三條不變量：確定性嘅放置同准入、每個邊界都預設失敗關閉、同任何 Agent 改得到嘅嘢都要人把關嘅 compare-and-swap。同樣三條不變量層層復現，直落到終端：一個會話喺佢容器之外存活，靠嘅係唯一嘅活性判據、單寫租約，同樂觀嘅修訂守衛。',
    leads: ['連唔上嘅時候，入口同調度點樣接。', '模型入咗平台之後，助手同工具點樣受控。', '冇運維團隊，呢一層點樣自己保持可靠。', '訪客連到主機嗰陣，邊一層一定要預設閂住。', '平台要長大，生命週期邊界點樣劃清。', '容器秒生秒死，終端會話點樣活落去。', '掃到問題之後，邊個判斷、點樣處置、又點安全公開。'],
    readMore: '打開呢份報告',
  },
  closing: {
    eyebrow: 'YatTerra',
    lines: ['將已有嘅設備，', '接成跑到模型嘅一層。'],
    description: 'Yat 來自中山大學。Terra 係大地。個名只解釋到呢度。前面補上嘅，係令已有設備變成基礎設施嘅嗰一層。',
    primary: '入嚟 YatTerra',
  },
  footer: '為真實世界構建嘅 AI-native 基礎設施',
  illus: {
    networkAria: '六類資源接進同一個調度。點一個節點，睇佢條路徑。',
    onPremBody: '閒置 12×A100',
    workflowAria: '三步工作流：Connect、Deploy、Observe',
    workflowNotes: ['接入集群同數據源', '編排推理同批次任務', '指標、追蹤、告警'],
    hero: {
      hint: '點一個節點',
      core: '調度',
      nodes: [
        { title: '工作站', body: '一塊本地 GPU', detail: '部機留喺原位。調度只取佢而家跑得動嗰一份。' },
        { title: '校園節點', body: '實驗室共享', detail: '課程同科研入同一套權限，唔使每科各自駁一次。' },
        { title: '屋企節點', body: '寬頻後面', detail: '人喺內網。入口由呢度出，訪問仍然可控。' },
        { title: '統一入口', body: '邊個入、由邊入', detail: '入口記喺呢一層，唔記喺每一部機上面。' },
        { title: '模型服務', body: '一路跑住', detail: '一次調用變成一個持續在線嘅服務。' },
        { title: '觀測', body: '出事睇得到', detail: '用量、失敗同權限留喺同一本記錄。' },
      ],
    },
    gap: {
      aria: '三步睇斷層：公有雲嘅賬單，內網入面閒住嘅機器，然後接到同一套調度。',
      cloudTitle: '雲端推理', cloudNote: '按 token 計費 · 排隊',
      idleTitle: '內網閒置', idleNote: 'GPU 生塵 · 冇編排',
      bridge: '內網設備 → 同一套調度',
      frames: [
        { kicker: '公有雲', title: '按機構嚟計', rows: ['按量計費', '排隊等', '賬單按月'] },
        { kicker: '內網', title: '部機喺度，但用唔到', rows: ['使用率好低', '冇入口', '冇調度'] },
        { kicker: 'YatTerra', title: '接進同一套調度', rows: ['一個入口', '一條隊列', '一本記錄'] },
      ],
    },
    explorerBeats: {
      device: ['部機留喺枱面，GPU 先被認到。', '入口由呢部機出，訪問仍然可控。', '模型同服務由呢度一路跑住。'],
      network: ['四個地方嘅機器仲喺四個網絡。', '佢哋入同一張網，但未排到隊。', '一條調度同時睇到校園、實驗室同屋企嗰張卡。'],
      idea: ['先有一個要跑起身嘅諗頭。', '運行時將模型、Agent 同隊列放埋一齊。', '出面見到嘅係一個一路在線嘅服務。'],
    },
    rootsAria: '四條根：連接、編排、運維、模型。點一條睇佢生出嚟。',
    roots: ['連接', '編排', '運維', '模型'],
    stills: {
      heroAlt: '夜晚一間房。木枱上面有檯燈同黑屏顯示器，隔離係一部開住側板嘅工作站。',
      pathAlt: '左邊係別人嘅機房，中間係呢間房同呢部機，右邊係自己要執嘅一堆線同機櫃。',
      layerAlt: '部機留喺呢張枱。門開住，另一間房嘅另一部機都留喺原地。',
      rootsAlt: '夜晚完結嗰陣，工作站仲喺原來張枱，門開咗一條罅。',
      pathCaption: '第三條路',
      layerCaption: '呢一層',
      rootsCaption: '部機仲喺原來嗰間房',
    },
  },
}

export const COPY: Record<Lang, LandingCopy> = { en, 'zh-CN': zhCN, 'zh-HK': zhHK }
