// Rule-firing analytics (Guard > Analytics), from GET /api/rules/analytics only. The server computes every count, share and
// change; this file formats them and decides where each row links. OWNER RULE: a row either links to its runs
// (/runs?ids=..., at most 50) or says it is an overall total (firings that carry no run) - never a bare number.
const fin = x => typeof x === 'number' && Number.isFinite(x)
const n = x => (fin(x) ? x : 0)
const list = x => (Array.isArray(x) ? x : [])
export const MAX_IDS = 50
export const RANGE_IDS = ['24h', '7d', '30d']

/** /runs link for run ids (cap 50, as the home.warnings tile); '' when there are none. */
export function runsUrl(ids, range = '7d') {
  const v = list(ids).filter(i => typeof i === 'string' && i).slice(0, MAX_IDS)
  return v.length ? `/runs?window=${RANGE_IDS.includes(range) ? range : '7d'}&ids=${v.join(',')}` : ''
}

/** How a row traces to runs: {kind:'runs', url, text} | {kind:'overall', url:'', text}. `unlinked` firings (no run) are
    always named as an overall total, next to the runs when a row has both. */
export function trace(row, range) {
  const url = runsUrl(row && row.run_ids, range)
  const runs = n(row && row.runs)
  const extra = n(row && row.unlinked) > 0 ? ` + ${row.unlinked} firing${row.unlinked === 1 ? '' : 's'} with no run (overall total)` : ''
  if (url) return { kind: 'runs', url, text: `${runs} run${runs === 1 ? '' : 's'}${runs > MAX_IDS ? ` (first ${MAX_IDS})` : ''}${extra}` }
  return { kind: 'overall', url: '', text: n(row && row.unlinked) > 0 ? `overall total: ${row.unlinked} firing${row.unlinked === 1 ? '' : 's'} with no run` : 'overall total (no run recorded)' }
}

/** 'up 50% (2 before)' | 'new (none before)' | 'same as before' text of a rule's change; the percent is the server's. */
export function changeText(r) {
  const prev = n(r && r.previous)
  if (!prev) return 'new (none in the window before)'
  if (!fin(r.change_pct)) return `${prev} before`
  if (r.change_pct === 0) return `same as the window before (${prev})`
  return `${r.change_pct > 0 ? 'up' : 'down'} ${Math.abs(r.change_pct)}% (${prev} before)`
}

const split = r => `${n(r.enforce)} enforce · ${n(r.shadow)} shadow`
const pct = r => (fin(r.share_pct) ? `${r.share_pct}%` : '')

/** A group row (by action / mode / trigger / client / model / namespace): label, count, server share, split and trace. */
export function groupRow(r, range) {
  return { key: String(r.key), label: String(r.key), count: n(r.count), share: pct(r), split: split(r), trace: trace(r, range) }
}

/** Top rules table rows. */
export function ruleRows(rows, range) {
  return list(rows).map(r => ({ id: r.rule_id, label: r.name || r.rule_id, count: n(r.count), share: pct(r), split: split(r),
    change: changeText(r), trace: trace(r, range) }))
}

/** Series buckets: label (day or hour of the server's bucket), counts, trace; `h` is the bar height in percent of the
    busiest bucket (display scale only). */
export function seriesRows(rows, unit, range) {
  const v = list(rows)
  const max = v.reduce((a, b) => Math.max(a, n(b.count)), 0)
  return v.map(b => ({ key: b.bucket, label: unit === 'hour' ? String(b.bucket).slice(11, 16) : String(b.bucket).slice(5, 10),
    title: `${String(b.bucket).replace('T', ' ').slice(0, unit === 'hour' ? 16 : 10)} UTC: ${n(b.count)} (${split(b)})`,
    count: n(b.count), h: max ? Math.round(100 * n(b.count) / max) : 0, trace: trace(b, range) }))
}

/** Whole-view model. d null/invalid -> null. */
export function analyticsModel(d, range) {
  if (!d || typeof d !== 'object' || !d.total) return null
  const t = d.total
  return {
    total: { count: n(t.count), previous: n(t.previous), split: split(t), trace: trace(t, range),
      text: `${n(t.count)} firing${t.count === 1 ? '' : 's'} (${split(t)}); ${n(t.previous)} in the window before` },
    topRules: ruleRows(d.top_rules, range),
    shadowOnly: ruleRows(d.shadow_only_rules, range),
    neverFired: list(d.never_fired_rules).map(id => ({ id, text: 'no firing in this range: no runs to show (overall total 0)' })),
    groups: [['By action', 'by_action'], ['By mode', 'by_mode'], ['By trigger', 'by_trigger'], ['By client', 'by_client'],
      ['By model', 'by_model'], ['By namespace', 'by_namespace']].map(([title, k]) => ({ id: k, title, rows: list(d[k]).map(r => groupRow(r, range)) })),
    series: seriesRows(d.series, d.unit, range),
    topRuns: list(d.top_runs).map(r => ({ id: r.run_id, count: n(r.count), split: split(r), client: r.client, url: `/runs/${r.run_id}` })),
    tool: d.by_tool && d.by_tool.recorded === false ? d.by_tool.reason : '',
    falsePositive: d.false_positive && d.false_positive.recorded === false ? d.false_positive.reason : '',
  }
}

/** Guide props: shadow-only rules are the thing to act on. */
export function analyticsGuide(m) {
  const base = { answers: 'Which rules fire, how (action, mode), when and where, and which shadow rules are ready to enforce?',
    watch: 'a rule whose firings rose against the window before, and shadow-only rules' }
  return m && m.shadowOnly.length ? { ...base, action: { label: 'Review shadow rules (Rules tab)', to: '/guard' } } : { ...base, healthy: true }
}

/** The strip on a rule's detail: one line from the same answer (request with ?rule=). */
export function ruleStrip(d, range = '7d') {
  const m = analyticsModel(d, range)
  if (!m) return null
  return { text: `${m.total.count} in ${range} (${m.total.split}); ${m.total.previous} in the window before`, trace: m.total.trace }
}
