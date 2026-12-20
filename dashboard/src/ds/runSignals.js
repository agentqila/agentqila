// Chip and lens helpers for the six node signals of the run timeline (decision record 2026-11-29-observe-run-signals).
// The server (Rust, GET /api/runs/{id}/signals) decides every value, tone and definition; nothing here sums or classifies.
// A chip is a shape + a number: colour is never the only carrier, and "no data" reads n/a, never 0.

/** [id, short label, letter] in display order. */
export const SIGNALS = [
  ['quality', 'Quality', 'Q'], ['incident', 'Incident', 'I'], ['safety', 'Safety', 'S'],
  ['cost', 'Cost', '$'], ['enforcement', 'Enforcement', 'G'], ['coverage', 'Coverage', 'C'],
]

/** The lens dropdown: a fixed set, so a select (not typing). `none` leaves the bars in their own colours. */
export const LENSES = [['none', 'No lens'], ['cost', 'Cost'], ['quality', 'Quality'], ['safety', 'Safety'], ['enforcement', 'Enforcement']]
export const LENS_IDS = LENSES.map((l) => l[0])
export const cleanLens = (v) => (LENS_IDS.includes(v) ? v : 'none')

/** Different shapes per tone, so the tone survives without colour. */
export const TONE_GLYPH = { good: '●', watch: '▲', bad: '■', none: '○' }
export const TONE_TEXT = { good: 'good', watch: 'watch', bad: 'bad', none: 'no judgement' }
export const TONE_COLOR = { good: '#22c55e', watch: '#f59e0b', bad: '#ef4444', none: '#6b7280' }
export const TONE_CLASS = { good: 'text-green-400', watch: 'text-amber-300', bad: 'text-red-400', none: 'text-gray-400' }

const toneOf = (s) => (s && TONE_GLYPH[s.tone] ? s.tone : 'none')

/** The node id the server uses for a timeline row: the agent, a turn, or a run of the family. */
export function nodeIdOf(row) {
  if (!row) return ''
  if (row.tag === 'agent') return 'agent'
  if (row.tag === 'turn') return row.turn === undefined || row.turn === null ? '' : `turn:${row.turn}`
  if (row.tag === 'subagent' || row.tag === 'side call') return row.runId ? `run:${row.runId}` : ''
  return ''
}

/** Index of the server's nodes by id; a missing or malformed answer gives an empty index (the chips are then absent). */
export function indexNodes(data) {
  const m = new Map()
  if (data && Array.isArray(data.nodes)) for (const n of data.nodes) if (n && typeof n.id === 'string') m.set(n.id, n)
  return m
}

const usd = (v) => (Math.abs(v) >= 100 ? `$${v.toFixed(0)}` : Math.abs(v) >= 1 ? `$${v.toFixed(2)}` : `$${v.toFixed(3)}`)

/** The number a chip shows, from the server's value. No data is `n/a`. */
export function chipText(s) {
  if (!s || !s.has_data || s.value === null || s.value === undefined) return 'n/a'
  if (s.unit === 'usd') return usd(Number(s.value))
  if (s.unit === 'score') return Number(s.value).toFixed(2)
  if (s.unit === 'layers') return `${Math.round(Number(s.value))}/3`
  return String(Math.round(Number(s.value)))
}

/** One chip: text, glyph, tone, the hover (the server's definition, then which number this is) and a label for readers. */
export function chipView(name, s, definitions) {
  const label = (SIGNALS.find((x) => x[0] === name) || [name, name])[1]
  const noData = !s || !s.has_data
  const tone = noData ? 'none' : toneOf(s)
  const text = chipText(s)
  const def = (definitions && definitions[name]) || ''
  const detail = s && s.detail ? s.detail : ''
  return {
    name, label, text, tone, noData, glyph: TONE_GLYPH[tone],
    title: [def, detail].filter(Boolean).join('\n'),
    aria: `${label}: ${noData ? 'no data' : `${text}, ${TONE_TEXT[tone]}`}`,
  }
}

/** Where a chip opens: the run's own lens tab (Quality, Incidents, Safety, Cost and savings), the node passed along as a query; Coverage opens its page. `kind`: agent, turn or run. */
export function chipHref(name, runId, kind, turn, ws = (p) => p) {
  const rid = encodeURIComponent(String(runId || ''))
  const t = kind === 'turn' && turn !== undefined && turn !== null ? `&turn=${encodeURIComponent(turn)}` : ''
  const run = `/runs/${rid}`
  switch (name) {
    case 'quality': return `${run}?tab=quality${t}`
    case 'safety': case 'enforcement': return `${run}?tab=warnings${t}`
    case 'cost': return `${run}?tab=cost${t}`
    case 'incident': return `${run}?tab=incidents`
    case 'coverage': return ws('/governance/coverage')
    default: return run
  }
}

/** The colour of a bar under a lens: the lens signal's tone for that node (grey when it has no data), or null for no lens. */
export function lensColor(node, lens) {
  if (!lens || lens === 'none') return null
  const s = node && node.signals ? node.signals[lens] : null
  return TONE_COLOR[s && s.has_data ? toneOf(s) : 'none']
}

/** Does this node need a look under the lens: the lens signal judged it watch or bad (a node with no data, or a good one, does not). */
export function needsAttention(node, lens) {
  if (!lens || lens === 'none') return false
  const s = node && node.signals ? node.signals[lens] : null
  return !!(s && s.has_data && (toneOf(s) === 'watch' || toneOf(s) === 'bad'))
}

/** The single line shown when the signals could not be loaded. */
export const SIGNALS_UNAVAILABLE = 'Signals unavailable for this run.'

/** A short line when the server cut a very large run. */
export const SIGNALS_TRUNCATED = 'Very large run: the signals read the first 20,000 rows of each source.'
