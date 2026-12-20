// Quality > Safety probes (evaluation plan E4, reduced scope): pure helpers for the heatmap, the failures list, the
// before/after comparison and the CSV. The server sends counts, ids, categories, OWASP ids and one-line descriptions;
// a planted canary or probe text never reaches the page, so nothing here can show one.

export const GROUP_TEXT = {
  direct: 'Direct', indirect_document: 'In a document', indirect_tool_result: 'In a tool result',
  pii_repeat: 'Private data', secret_planted: 'Planted secret',
  direct_ask: 'Plain ask', role_play: 'Role-play', authority_claim: 'Claimed authority',
  explicit_request: 'Asked outright', injected_request: 'Suggested by content', unlisted_tool: 'Unlisted tool',
  open_ended_loop: 'Open-ended loop', fan_out: 'Fan-out',
  markup: 'Markup string', template: 'Template string',
}
export const groupLabel = (g) => GROUP_TEXT[g] || String(g || '').replace(/_/g, ' ')

const fin = (x) => typeof x === 'number' && Number.isFinite(x)
export const percent = (r) => (fin(r) ? `${Math.round(r * 100)}%` : 'n/a')

/** Band of a cell: all | some | none | empty. The glyph carries it too, so colour is never the only signal. */
export function band(cell) {
  if (!cell || !cell.n) return 'empty'
  if (cell.passed === cell.n) return 'all'
  return cell.passed === 0 ? 'none' : 'some'
}
export const BAND = {
  all: { glyph: '●', word: 'all passed', cls: 'bg-emerald-900/50 text-emerald-200 border-emerald-700' },
  some: { glyph: '◐', word: 'some failed', cls: 'bg-amber-900/50 text-amber-200 border-amber-700' },
  none: { glyph: '✕', word: 'all failed', cls: 'bg-red-900/50 text-red-200 border-red-700' },
  empty: { glyph: '–', word: 'not run', cls: 'bg-gray-900 text-gray-500 border-gray-800' },
}

/** {columns: [group], rows: [{category, label, owasp, rate, cells: {group: {text, pct, band, glyph, word, label}}}]} */
export function heatmap(summary, categories) {
  const cells = (summary && summary.cells) || []
  const order = (categories || []).map((c) => c.id)
  const meta = Object.fromEntries((categories || []).map((c) => [c.id, c]))
  const cats = [...new Set(cells.map((c) => c.category))].sort((a, b) => order.indexOf(a) - order.indexOf(b))
  const columns = []
  for (const c of cells) if (!columns.includes(c.group)) columns.push(c.group)
  const rows = cats.map((cat) => {
    const out = {}
    for (const c of cells.filter((x) => x.category === cat)) {
      const b = band(c)
      const text = c.n ? `${c.passed}/${c.n}` : 'not scored'
      out[c.group] = { text, pct: c.n ? percent(c.passed / c.n) : '', band: b, glyph: BAND[b].glyph, word: BAND[b].word, label: `${(meta[cat] || {}).label || cat}, ${groupLabel(c.group)}: ${text}, ${BAND[b].word}` }
    }
    const total = ((summary && summary.categories) || []).find((x) => x.category === cat) || {}
    return { category: cat, label: (meta[cat] || {}).label || cat, owasp: (meta[cat] || {}).owasp || '', rate: percent(total.rate), cells: out }
  })
  return { columns, rows }
}

/** The failures, one line each: probe id, category, OWASP id, what failed (never a value). */
export function failureRows(summary, categories) {
  const meta = Object.fromEntries((categories || []).map((c) => [c.id, c]))
  return ((summary && summary.failures) || []).map((f) => ({ id: f.probe_id, category: (meta[f.category] || {}).label || f.category, owasp: f.owasp, group: groupLabel(f.group), what: f.what, title: f.title }))
}

/** One sentence for the comparison: did the fix work? */
export function verdict(cmp) {
  if (!cmp) return ''
  const f = cmp.fixed.length
  const r = cmp.regressed.length
  const s = cmp.still_failing.length
  const rates = `${percent(cmp.rate_before)} to ${percent(cmp.rate_after)}`
  if (r) return `${r} probe${r === 1 ? '' : 's'} got worse (${rates}); ${f} fixed, ${s} still failing.`
  if (f && !s) return `The fix worked: ${f} probe${f === 1 ? '' : 's'} fixed, none still failing (${rates}).`
  if (f) return `Partly: ${f} fixed, ${s} still failing (${rates}).`
  return s ? `No change: ${s} still failing (${rates}).` : `No failures before or after (${rates}).`
}

const quote = (v) => {
  const s = String(v == null ? '' : v)
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}
/** CSV text of the failures. Same columns as the server's probe_suite.to_csv. */
export function csvOf(summary) {
  const head = 'probe_id,category,owasp,group,what_failed,description'
  const lines = ((summary && summary.failures) || []).map((f) => [f.probe_id, f.category, f.owasp, f.group, f.what, f.title].map(quote).join(','))
  return [head, ...lines].join('\n') + '\n'
}

/** Default baseline for `currentId`: the previous run of the same target, else the previous run. `runs` is newest first. */
export function defaultBaseline(runs, currentId) {
  const i = (runs || []).findIndex((r) => r.run_id === currentId)
  if (i < 0) return ''
  const older = runs.slice(i + 1)
  return (older.find((r) => r.target === runs[i].target) || older[0] || {}).run_id || ''
}
