/** Shared terminal palette, aligned with the platform's warm-stone theme. */
export const terminalThemes = {
  light: {
    background: '#fafaf9', foreground: '#1c1917', cursor: '#0071e3',
    selectionBackground: 'rgba(0,113,227,.22)',
    black: '#57534e', red: '#cf222e', green: '#1a7f37', yellow: '#9a6700',
    blue: '#0969da', magenta: '#8250df', cyan: '#1b7c83', white: '#d6d3d1',
    brightBlack: '#79716b', brightRed: '#a40e26', brightGreen: '#116329',
    brightYellow: '#7d4e00', brightBlue: '#218bff', brightMagenta: '#a475f9',
    brightCyan: '#3192aa', brightWhite: '#ffffff',
  },
  dark: {
    background: '#0c0c0e', foreground: '#f5f5f4', cursor: '#3b9dff',
    selectionBackground: 'rgba(59,157,255,.28)',
    black: '#3a3a3c', red: '#ff6b6b', green: '#5fd38d', yellow: '#f0c674',
    blue: '#6aa9ff', magenta: '#d18aff', cyan: '#5fd3d3', white: '#d8d8dc',
    brightBlack: '#7a7a7e', brightRed: '#ff8f8f', brightGreen: '#8ce8ac',
    brightYellow: '#ffd98a', brightBlue: '#9cc4ff', brightMagenta: '#e3a8ff',
    brightCyan: '#8ce8e8', brightWhite: '#ffffff',
  },
} as const
