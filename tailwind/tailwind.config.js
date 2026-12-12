// Built into src/sandia/static/app.css by scripts/build-css.sh.
module.exports = {
  content: [
    './src/sandia/templates/**/*.html',
    './src/sandia/**/*.py',
    '!./src/sandia/i18n_*.py',
  ],
  // Classes built in templates never appear whole in the source, so the scan
  // cannot find them: status colors ("bg-{{ c }}-950", "'text-' ~ tone ~ '-400'")
  // and the subnet map legend (its text- colors with replace('text-', 'bg-')).
  safelist: [
    { pattern: /^(bg|text|border)-(red|emerald|amber|slate|pink|sky)-(400|500|900|950)$/ },
    { pattern: /^bg-(slate-700|emerald-500|pink-500|purple-500|red-500)$/ },
  ],
  darkMode: 'class',
  theme: {
    extend: {
      // The whole app is written with literal slate/status utility classes
      // (bg-slate-900, text-emerald-400, ...) rather than dark: variants, so
      // light mode points those color tokens at CSS variables (base.html)
      // that swap value when <html> gets a "light" class.
      colors: {
        slate: {
          50: 'var(--slate-50)', 100: 'var(--slate-100)', 200: 'var(--slate-200)',
          300: 'var(--slate-300)', 400: 'var(--slate-400)', 500: 'var(--slate-500)',
          600: 'var(--slate-600)', 700: 'var(--slate-700)', 800: 'var(--slate-800)',
          900: 'var(--slate-900)', 950: 'var(--slate-950)',
        },
        pink: { 400: 'var(--pink-400)' },
        emerald: { 400: 'var(--emerald-400)' },
        amber: { 400: 'var(--amber-400)' },
        red: { 400: 'var(--red-400)' },
        sky: { 400: 'var(--sky-400)' },
      },
    },
  },
};
