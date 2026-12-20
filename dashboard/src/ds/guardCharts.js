// The Safety graphs (Guard, Security, Tool decisions), from GET /api/guard/series only. The server buckets and counts; this
// file shapes those counts for the charts: series definitions (one colour slot per category, the same in every chart), bucket
// labels, the change against the window before, the empty and failure states, the text alternative and the table rows.
// Pure: no React, no fetch. Counts only: nothing here handles a message, a matched text or a prompt.
const fin = x => typeof x === 'number' && Number.isFinite(x)
const n = x => (fin(x) ? x : 0)
const list = x => (Array.isArray(x) ? x : [])

export const KINDS = ['firings', 'tools', 'secrets', 'loops']
export const RANGE_IDS = ['24h', '7d', '30d']
export const RANGE_WORDS = { '24h': '24 hours', '7d': '7 days', '30d': '30 days' }
export const UNIT_WORDS = { hour: 'hour', '6h': '6 hours', day: 'day' }
/** The colour of a series is a CSS variable (ds tokens in styles/globals.css, light and dark): slot 1..8 of the validated
    categorical palette in fixed order, `muted` for "other". Never a colour computed from rank. */
export const slotVar = slot => (slot === 'muted' ? 'var(--gv-muted)' : `var(--gv-s${slot})`)

/** Series per kind, in stack order. `slot` is the palette slot; the same category keeps its slot in every chart. */
export const SERIES = {
  firings: [
    { id: 'warn', label: 'Warn', slot: 1, note: 'forwarded unchanged' },
    { id: 'block', label: 'Block', slot: 2, note: 'an error returned to the client' },
    { id: 'stop', label: 'Stop session', slot: 3, note: 'the session ended' },
  ],
  loops: [
    { id: 'loop', label: 'Identical call repeats', slot: 1, note: 'the same tool call, over and over' },
    { id: 'no_progress', label: 'Failed calls in a row', slot: 2, note: 'tool calls failing back to back' },
    { id: 'spend', label: 'Spend limit', slot: 3, note: 'session, subagent, day or budget limit' },
    { id: 'turns', label: 'Turn limit', slot: 4, note: 'too many turns in a session' },
    { id: 'stopped', label: 'Stopped by you', slot: 5, note: 'requests refused after a manual stop' },
  ],
  tools: [
    { id: 'approved', label: 'Approved', slot: 1 },
    { id: 'rejected_user', label: 'Refused by the user', slot: 2 },
    { id: 'denied_rule', label: 'Denied by a rule', slot: 3 },
    { id: 'denied_hook', label: 'Denied by a hook', slot: 4 },
    { id: 'failed', label: 'Ran and failed', slot: 5 },
    { id: 'other', label: 'Other', slot: 'muted' },
  ],
  secrets: [
    { id: 'secret', label: 'Secrets', slot: 1, note: 'requests with one or more secrets (the kind of secret is not recorded)' },
    { id: 'email', label: 'Email', slot: 2 },
    { id: 'phone_us', label: 'Phone (US)', slot: 3 },
    { id: 'ssn', label: 'SSN', slot: 4 },
    { id: 'credit_card', label: 'Card number', slot: 5 },
    { id: 'ipv4', label: 'IP address', slot: 6 },
    { id: 'phone_intl', label: 'Phone (intl)', slot: 7 },
    { id: 'other', label: 'Other or unspecified', slot: 'muted' },
  ],
}

/** What each chart answers (its title), and what the counts are. */
export const CHART_TEXT = {
  firings: { title: 'How often did the guard act, and how hard?', unit: 'actions', what: 'Acted-on guard actions (warn, block, stop), enforced rules and budget events; shadow firings are not counted.' },
  rules: { title: 'Which rules acted most?', unit: 'actions', what: 'Top rules by acted-on actions in the window.' },
  clients: { title: 'Which clients does the guard act on?', unit: 'actions', what: 'Acted-on guard actions by the client of the run.' },
  tools: { title: 'Which tool calls were allowed, refused or failed?', unit: 'tool calls', what: 'Tool calls the client sent a result for, by outcome.' },
  toolsBy: { title: 'Which tools are refused most?', unit: 'tool calls', what: 'Tool names as the client sent them; refused = by the user, a rule or a hook.' },
  secrets: { title: 'What sensitive data did the guard find?', unit: 'requests', what: 'Requests in which a secret or a kind of personal data was found; counts only, never the matched text.' },
  loops: { title: 'When did loops and runaway limits stop work?', unit: 'stops', what: 'Blocks and stops by the loop, failure-streak, spend and turn limits and manual stops; warnings are not stops.' },
}

/** The loops chart's read, taken from the firings read (which carries the loop stops computed from the same rows).
    A failed or unavailable firings read shows through unchanged, so the loops chart says why instead of drawing zeros. */
export function loopsLoad(load) {
  const d = load && load.data
  if (d && d.loops && typeof d.loops === 'object') return { ...load, data: d.loops }
  if (d && d.available === false) return load
  return load && !load.loading && !load.error && d ? { ...load, data: null } : load
}

/** The request path (a `clients` value is the client filter's own `a,b` text). */
export function guardSeriesUrl(kind, range, clientsQ = '') {
  const k = KINDS.includes(kind) ? kind : 'firings'
  const r = RANGE_IDS.includes(range) ? range : '7d'
  return `/api/guard/series?kind=${k}&range=${r}${clientsQ ? `&clients=${encodeURIComponent(clientsQ).replace(/%2C/g, ',')}` : ''}`
}

const p2 = v => String(v).padStart(2, '0')
function parts(iso) {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return null
  return { mo: p2(d.getUTCMonth() + 1), da: p2(d.getUTCDate()), h: p2(d.getUTCHours()) }
}

/** The axis label of a bucket (UTC): hour 'HH:00', 6h 'MM-DD HH:00', day 'MM-DD'. '' for an unreadable time. */
export function bucketLabel(iso, unit) {
  const t = parts(iso)
  if (!t) return ''
  return unit === 'hour' ? `${t.h}:00` : unit === '6h' ? `${t.mo}-${t.da} ${t.h}:00` : `${t.mo}-${t.da}`
}

/** The full time of a bucket for a tooltip or a table row: '2026-11-08 12:00 UTC' (day buckets: the date). */
export function bucketTitle(iso, unit) {
  const t = parts(iso)
  if (!t) return ''
  const y = new Date(iso).getUTCFullYear()
  return unit === 'day' ? `${y}-${t.mo}-${t.da} UTC` : `${y}-${t.mo}-${t.da} ${t.h}:00 UTC`
}

/** The series of an answer: the kind's definitions, in order, with the totals; categories the server did not name are dropped. */
export function seriesOf(kind, d) {
  const defs = SERIES[kind] || []
  const cats = list(d && d.categories)
  const totals = (d && d.totals) || {}
  return defs.filter(s => !cats.length || cats.includes(s.id)).map(s => ({ ...s, color: slotVar(s.slot), total: n(totals[s.id]) }))
}

/** Rows for the stacked chart: one per bucket, a count per series, `total`, `previous` (the same moment one window ago). */
export function chartRows(kind, d) {
  const unit = d && d.unit
  return list(d && d.buckets).map(b => {
    const row = { key: b.t, label: bucketLabel(b.t, unit), title: bucketTitle(b.t, unit), previous: n(b.prev), total: 0 }
    for (const s of SERIES[kind] || []) { row[s.id] = n(b.n && b.n[s.id]); row.total += row[s.id] }
    return row
  })
}

/** The change of a total against the window before: {dir:'up'|'down'|'same'|'new'|'none', pct, text}. `none`: nothing in either. */
export function delta(total, previous, range) {
  const t = n(total), p = n(previous)
  const w = RANGE_WORDS[range] || 'window'
  if (!t && !p) return { dir: 'none', pct: null, text: `none in this window or the ${w} before` }
  if (!p) return { dir: 'new', pct: null, text: `new: none in the ${w} before` }
  if (t === p) return { dir: 'same', pct: 0, text: `same as the ${w} before (${p})` }
  const pct = Math.round(Math.abs(t - p) / p * 1000) / 10
  return { dir: t > p ? 'up' : 'down', pct, text: `${t > p ? 'up' : 'down'} ${pct}% on the ${w} before (${p})` }
}

/** The state of a chart: {kind:'loading'|'error'|'unavailable'|'empty'|'ready', reason}. A failed read is `error` (never an empty
    chart), a read the server could not finish is `unavailable` with its reason, a window with no counts is `empty` with why. */
export function chartState({ loading, error, data, chart, filtered = false, range = '7d' }) {
  if (error) return { kind: 'error', reason: String(error) }
  if (!data || typeof data !== 'object') return { kind: loading ? 'loading' : 'error', reason: loading ? '' : 'The server answered with something this chart cannot read.' }
  if (data.available === false) return { kind: 'unavailable', reason: String(data.reason || 'This read is unavailable right now.') }
  return n(data.total) > 0 ? { kind: 'ready', reason: '' } : { kind: 'empty', reason: emptyReason(chart, range, filtered) }
}

const EMPTY = {
  firings: 'No guard action fired',
  rules: 'No rule acted',
  clients: 'No guard action was recorded',
  tools: 'No tool decision was recorded',
  toolsBy: 'No tool decision was recorded',
  secrets: 'No secret or personal data was found',
  loops: 'No loop or runaway limit stopped work',
}
export function emptyReason(chart, range, filtered) {
  const w = RANGE_WORDS[range] || 'window'
  const what = EMPTY[chart] || 'Nothing was recorded'
  return `${what} in the last ${w}${filtered ? ' for the selected clients' : ''}. This is a real zero, not a missing reading.`
}

/** The text alternative (aria-label) of a stacked chart: the question, the total, the change and the biggest series. */
export function summaryText(kind, d, range, filtered = false) {
  const text = CHART_TEXT[kind] || {}
  const s = seriesOf(kind, d)
  const total = n(d && d.total)
  const w = RANGE_WORDS[range] || 'window'
  if (!total) return `${text.title || kind}: ${emptyReason(kind, range, filtered)}`
  const top = [...s].sort((a, b) => b.total - a.total).filter(x => x.total > 0).slice(0, 3).map(x => `${x.label} ${x.total}`).join(', ')
  const peak = chartRows(kind, d).reduce((a, b) => (b.total > a.total ? b : a), { total: -1 })
  return `${text.title || kind} ${total} ${text.unit || ''} in the last ${w}${filtered ? ' for the selected clients' : ''}, ${delta(total, d.previous_total, range).text}. Most: ${top}. Busiest ${UNIT_WORDS[d.unit] || 'bucket'}: ${peak.title} with ${peak.total}.`.replace(/\s+/g, ' ')
}

/** Table rows of a stacked chart: the same numbers as the chart (a column per series, the total and the window before). */
export function tableModel(kind, d) {
  const s = seriesOf(kind, d)
  return {
    columns: ['Time (UTC)', ...s.map(x => x.label), 'Total', 'Same time, window before'],
    rows: chartRows(kind, d).map(r => [r.title, ...s.map(x => r[x.id]), r.total, r.previous]),
  }
}

const pctText = v => (fin(v) ? `${v}%` : '')

/** Bars of the top-rules chart: label, count, the warn/block split, share of all actions and the change on the window before. */
export function ruleBars(d, range = '7d') {
  return list(d && d.top_rules).map(r => ({
    key: String(r.rule_id), id: String(r.rule_id), label: String(r.name || r.rule_id), count: n(r.count), warn: n(r.warn), block: n(r.block),
    share: pctText(r.share_pct), previous: n(r.previous), change: delta(r.count, r.previous, range).text,
  }))
}

/** Bars of the by-client chart (the client's own name; a label is the id with words, as the client filter writes it). */
export function clientBars(d) {
  return list(d && d.by_client).map(c => ({
    key: String(c.client), label: String(c.client), count: n(c.count), warn: n(c.warn), block: n(c.block), runs: n(c.runs), share: pctText(c.share_pct),
  }))
}

/** Bars of the by-tool chart: one segment per outcome (the same outcomes and colours as the by-time chart). */
export function toolBars(d) {
  return list(d && d.by_tool).map(t => {
    const by = (t && t.by) || {}
    const parts = ['approved', 'rejected_user', 'denied_rule', 'denied_hook', 'failed'].map(id => n(by[id]))
    return { key: String(t.tool), label: String(t.tool), count: n(t.count), refused: n(t.refused), failed: n(t.failed),
      rest: Math.max(0, n(t.count) - parts.reduce((a, b) => a + b, 0)), by: { approved: parts[0], rejected_user: parts[1], denied_rule: parts[2], denied_hook: parts[3], failed: parts[4] } }
  })
}

/** A horizontal-bar chart's table: label, count and the share/split columns that exist. */
export function barTable(kind, bars) {
  if (kind === 'rules') return { columns: ['Rule', 'Actions', 'Warn', 'Block or stop', 'Share', 'Window before'], rows: bars.map(b => [b.label, b.count, b.warn, b.block, b.share || '—', b.previous]) }
  if (kind === 'clients') return { columns: ['Client', 'Actions', 'Warn', 'Block or stop', 'Runs', 'Share'], rows: bars.map(b => [b.label, b.count, b.warn, b.block, b.runs, b.share || '—']) }
  return { columns: ['Tool', 'Calls', 'Approved', 'Refused by the user', 'Denied by a rule', 'Denied by a hook', 'Ran and failed'],
    rows: bars.map(b => [b.label, b.count, b.by.approved, b.by.rejected_user, b.by.denied_rule, b.by.denied_hook, b.by.failed]) }
}

/** The text alternative of a bar chart. */
export function barSummary(kind, bars, range, filtered = false) {
  const text = CHART_TEXT[kind] || {}
  if (!bars.length) return `${text.title}: ${emptyReason(kind, range, filtered)}`
  const first = bars.slice(0, 3).map(b => `${b.label} ${b.count}`).join(', ')
  return `${text.title} ${bars.length} shown in the last ${RANGE_WORDS[range] || 'window'}; most: ${first}.`
}

const rate = (a, b) => (b > 0 ? `${(100 * a / b).toFixed(1)}%` : null)

/** The guard-health strip from the firings and tool answers (either may be missing: its tile says why). Each tile is
    {key, label, value, sub, note}; a value that cannot be measured is '—' with the reason in `note`. Never a stand-in zero. */
export function healthTiles(firings, tools, range) {
  const w = RANGE_WORDS[range] || 'window'
  const f = firings && firings.available !== false && typeof firings.total === 'number' ? firings : null
  const t = tools && tools.available !== false && typeof tools.total === 'number' ? tools : null
  const blockRate = f && f.total > 0 ? rate(n(f.blocks), f.total) : null
  const refusal = t && t.total > 0 ? rate(n(t.refused), t.total) : null
  return [
    { key: 'block-rate', label: 'Block rate', value: blockRate || '—', to: '/guard',
      sub: blockRate ? `${n(f.blocks)} of ${f.total} guard actions were blocks or stops (last ${w})` : f ? `No guard action in the last ${w}` : 'Could not be read',
      note: blockRate ? `Actions: ${delta(f.total, f.previous_total, range).text}` : '' },
    { key: 'runs', label: 'Runs the guard acted on', value: f ? String(n(f.runs)) : '—', to: '/runs',
      sub: f ? `distinct sessions with at least one action (last ${w})` : 'Could not be read', note: '' },
    { key: 'tool-refusal', label: 'Tool refusal rate', value: refusal || '—', to: '/guard/tools',
      sub: refusal ? `${n(t.refused)} of ${t.total} tool calls refused (last ${w})` : t ? `No tool decision in the last ${w}` : 'Could not be read',
      note: refusal ? `Calls: ${delta(t.total, t.previous_total, range).text}` : '' },
    { key: 'wrong-blocks', label: 'Wrong blocks and time to resume', value: '—',
      sub: 'not measurable today',
      note: 'Nothing records whether a block was right, and held requests carry no run key, so neither a false-positive rate nor a time to resume can be shown.' },
  ]
}
