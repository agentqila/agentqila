/* Prompt effectiveness (pure, no React): the words and rows for GET /api/prompt-effectiveness. Figures are the
   server's (Rust prompt_outcome); this file only shapes and words them. The waste index is a composite of cost, tool
   errors, repeated calls, cache misses and suspected rework: it is always shown next to its components, never alone,
   and the page always carries the honesty sentence (the proxy cannot see satisfaction). An unknown figure is "—". */

import { clientLabel } from './clientFilter.js'
import { fmtCost, pct, UNKNOWN } from './delegation.js'

export const HONESTY = 'The proxy cannot see whether you were satisfied; these are cost and rework signals only.'
export const NOT_ENOUGH_SCORED = 'not enough scored prompts'
const LEGACY_HINT = 'runs recorded before client detection'
export const MIN_SEGMENTS_FOR_INDEX = 20
export const BUCKET_LABELS = { '<40': 'clarity under 40', '40-69': 'clarity 40-69', '>=70': 'clarity 70 and over' }

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])
const num1 = v => (isNum(v) ? (Math.round(v * 10) / 10).toString() : UNKNOWN)

/** The sentence the section must carry: the server's copy, else the fixed one. */
export function honesty(d) { return (d && d.copy && d.copy.honesty) || HONESTY }

/** Buckets from the server's [name, count, median cost, rework rate] tuples. */
export function bucketRows(rel) {
  return arr(rel && rel.buckets).map(b => ({ bucket: b[0], label: BUCKET_LABELS[b[0]] || b[0], count: b[1], median_cost: b[2], rework_rate: b[3] }))
}

/** 'moderate: low score → higher waste (rho -0.32, 25 scored prompts)', or 'not enough scored prompts (n of 20)'. */
export function relationText(rel) {
  if (!rel) return UNKNOWN
  if (!isNum(rel.rho)) {
    if (rel.verdict === NOT_ENOUGH_SCORED || rel.verdict == null) return `${NOT_ENOUGH_SCORED} (${rel.n || 0} scored)`
    return `${rel.verdict} (${rel.n} scored prompts)`
  }
  return `${rel.band}: ${rel.verdict} (rho ${rel.rho.toFixed(2).replace('-', '−')}, ${rel.n} scored prompts)`
}

/** Waste index cell: always with its scale and direction, or why there is none (never a bare number, never 0). */
export function wasteText(c) {
  if (!c || !c.waste_available || !isNum(c.waste_index_median)) {
    return `not enough prompts for an index (${c ? c.segments || 0 : 0} of ${MIN_SEGMENTS_FOR_INDEX})`
  }
  return `${Math.round(c.waste_index_median)} of 100 (median, lower is better)`
}

/** One column per client, in the server's order, with the components first and the composite last (so the
 *  composite is never rendered without them). */
export function columns(d) {
  return Object.entries((d && d.per_client) || {}).map(([key, c]) => ({
    key,
    label: key === '(unknown)' ? key : (c.client_label || clientLabel(key)),
    hint: key === 'legacy' ? LEGACY_HINT : '',
    rows: [
      ['Prompts', String(c.segments)],
      ['Median cost per prompt (est.)', fmtCost(c.median_cost)],
      ['Median model calls', num1(c.median_calls)],
      ['Tool errors per model call', isNum(c.tool_error_rate) ? c.tool_error_rate.toFixed(2) : UNKNOWN],
      ['Follow-up came fast (suspected rework)', pct(c.rework_rate)],
      ['Asked a clarifying question first', pct(c.asked_first_rate)],
      ['Used sub-agents', pct(c.delegation_rate)],
      ['Waste index', wasteText(c)],
    ],
    relation: relationText(c.relation),
    buckets: bucketRows(c.relation),
  }))
}

/** Headline: 'Prompts scored under 40 cost 2.8× more in Claude Code; no clear link in Codex'. One clause per client
 *  that has a relation; a client with too few scored prompts says so. '' when there are no clients. */
export function headline(d) {
  const out = []
  for (const col of columns(d)) {
    const c = d.per_client[col.key]
    const rel = c && c.relation
    if (!rel || rel.verdict === NOT_ENOUGH_SCORED || rel.verdict == null) { out.push(`${NOT_ENOUGH_SCORED} in ${col.label}`); continue }
    const low = col.buckets.find(b => b.bucket === '<40'), high = col.buckets.find(b => b.bucket === '>=70')
    if (rel.verdict.startsWith('low score') && low && high && low.count && high.count && high.median_cost > 0) {
      const r = low.median_cost / high.median_cost
      out.push(`${out.length ? 'prompts' : 'Prompts'} scored under 40 cost ${r.toFixed(1)}× ${r >= 1 ? 'more' : 'less'} than those scored 70 and over in ${col.label}`)
    } else if (rel.verdict.startsWith('high score')) {
      out.push(`${out.length ? 'higher' : 'Higher'}-scored prompts led to more waste in ${col.label}`)
    } else {
      out.push(`no clear link between prompt score and waste in ${col.label}`)
    }
  }
  const s = out.join('; ')
  return s ? s[0].toUpperCase() + s.slice(1) : ''
}

/** Worst prompts: link to the run page turn. */
export function worstRows(d) {
  return arr(d && d.worst).map(w => ({
    key: `${w.run_id}:${w.turn_seq}`,
    run_id: w.run_id,
    href: `/runs/${encodeURIComponent(w.run_id)}?turn=${w.turn_seq}`,
    client: w.client_label || clientLabel(w.client),
    turn: w.turn_seq,
    cost: fmtCost(w.cost_usd),
    calls: String(w.model_calls),
    errors: String(w.tool_errors),
    rework: w.rework_suspected ? 'suspected' : '—',
    score: isNum(w.score) ? String(w.score) : UNKNOWN,
    waste: isNum(w.waste_index) ? String(Math.round(w.waste_index)) : UNKNOWN,
  }))
}

/** The url of the read (days window, optional ?clients=). */
export function promptUrl(days, clientsQ, limit = 50) {
  return `/api/prompt-effectiveness?days=${Number(days) || 7}&limit=${limit}${clientsQ ? `&clients=${clientsQ}` : ''}`
}

/** What to show for a body: loading / unavailable / empty / ready. */
export function viewKind(d) {
  if (!d) return 'loading'
  if (d.available === false) return 'unavailable'
  if (!d.segments) return 'empty'
  return 'ready'
}

export const emptyText = d => (d && d.note) || 'no human prompts in this window'
