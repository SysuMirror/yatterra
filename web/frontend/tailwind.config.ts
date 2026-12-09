import type { Config } from 'tailwindcss'

export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      screens: {
        sm: '640px',
        md: '768px',
        lg: '1024px',
        xl: '1280px',
        /* 2xl 覆写 1536→1440: 宽屏密度阶梯档位。全 src 现 2xl: 用法仅 _layout.tsx:212 一处
           (本轮删), 覆写零回退面; 后续新代码不得按默认 1536 心智写 2xl:。 */
        '2xl': '1440px',
        '3xl': '1920px',
        '4xl': '2560px',
      },
      colors: {
        ink: { DEFAULT: 'var(--ink)', 2: 'var(--ink-soft)' },
        muted: 'var(--muted-foreground)',
        accent: {
          DEFAULT: '#0a84ff',          /* 仅 focus ring/::selection 由 CSS 直用 */
          solid: 'var(--accent-solid)',/* 主按钮 */
          link: 'var(--accent-link)',  /* 链接 */
          dark: '#0071e3',
          light: 'rgba(10,132,255,.10)', /* 仅选中态背景 */
        },
        ok:   { DEFAULT: 'var(--ok-fg)',   bg: 'var(--ok-bg)' },
        warn: { DEFAULT: 'var(--warn-fg)', bg: 'var(--warn-bg)' },
        bad:  { DEFAULT: 'var(--bad-fg)',  bg: 'var(--bad-bg)' },
        surface: {
          0: 'var(--surface-0)',
          1: 'var(--surface-1)',
          2: 'var(--surface-2)',
          3: 'var(--surface-3)',
          4: 'var(--surface-4)',
        },
        canvas: 'var(--canvas)',
        line: { DEFAULT: 'var(--line)', strong: 'var(--line-strong)' },
        'terra-mark': 'var(--terra-mark)',
      },
      /* 全站合法档仅 xs(6px)/md(10px)/full；sm/lg/xl/2xl 为迁移期兼容键,
         codemod 归零后必须删除（见契约 radius_scale）。 */
      borderRadius: {
        xs: '6px',
        md: '10px',
        sm: '8px',
        lg: '16px',
        xl: '20px',
        '2xl': '24px',
      },
      /* 3 档阴影全走变量, 明暗由 --shadow-* 自动切换 */
      boxShadow: {
        1: 'var(--shadow-1)',
        2: 'var(--shadow-2)',
        3: 'var(--shadow-3)',
      },
      transitionTimingFunction: {
        spring: 'cubic-bezier(0.32, 0.72, 0, 1)',
        bounce: 'cubic-bezier(0.34, 1.56, 0.64, 1)',
        decel: 'cubic-bezier(0, 0, 0.2, 1)',
        accel: 'cubic-bezier(0.4, 0, 1, 1)',
      },
      fontSize: {
        /* 语义键（新增代码一律用这四个；旧键保留兼容, 标记废弃） */
        'display': ['26px', { lineHeight: '1.2', letterSpacing: '-0.01em' }],
        'title':   ['15px', { lineHeight: '1.4' }],
        'num':     ['28px', { lineHeight: '1' }],
        'meta':    ['12px', { lineHeight: '1.5' }],
        '3xl': ['28px', { lineHeight: '1.1', letterSpacing: '-0.02em' }],
        '2xl': ['24px', { lineHeight: '1.15', letterSpacing: '-0.02em' }],
        xl: ['20px', { lineHeight: '1.2', letterSpacing: '-0.01em' }],
        lg: ['17px', { lineHeight: '1.3' }],
        base: ['15px', { lineHeight: '1.5' }],
        sm: ['13px', { lineHeight: '1.5' }],
        xs: ['11px', { lineHeight: '1.4', letterSpacing: '0.02em' }],
      },
      fontFamily: {
        sans: ['"MiSans"', '"MiSans TC"', '"MiSans Latin"', '"PingFang SC"', '"Microsoft YaHei"', 'sans-serif'],
        mono: ['"SF Mono"', '"Menlo"', '"Consolas"', 'monospace'],
      },
    },
  },
  plugins: [],
} satisfies Config
