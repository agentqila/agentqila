/* Compare two runs (Runs > Compare): the words and shapes the page draws. Every number, delta and verdict is made by the
   server (Rust, GET /api/runs/compare); this file only formats them, builds the shareable address, and keeps the picks
   of the Runs list. Pure functions, no React. A figure a run did not record is null and reads "not recorded", never 0. */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export const MAX_PICKS = 2

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null)
const arr = (v) => (Array.isArray(v) ? v : [])
export const shortId = (id) => String(id || '').slice(0, 8)
export const cleanId = (v) => (typeof v === 'string' && UUID.test(v.trim()) ? v.trim().toLowerCase() : '')

/** The two ids of an address (`?a=&b=`): a malformed id reads as not chosen. */
export function pairOf(params) {
  const p = params instanceof URLSearchParams ? params : new URLSearchParams(params || '')
  return { a: cleanId(p.get('a') || ''), b: cleanId(p.get('b') || '') }
}

/** The address of a comparison; a side not chosen yet is left out. `base` is the Runs page (workspace prefix included). */
export function compareUrl(base, a, b) {
  const q = new URLSearchParams()
  if (cleanId(a)) q.set('a', cleanId(a))
  if (cleanId(b)) q.set('b', cleanId(b))
  const s = q.toString()
  return `${base || '/runs'}/compare${s ? `?${s}` : ''}`
}

/** The Runs list's picks after a checkbox change: at most two, the oldest pick drops when a third is added. */
export function togglePick(picks, id) {
  const list = arr(picks).filter((x) => x !== id)
  if (list.length === arr(picks).length) list.push(id)
  return list.slice(-MAX_PICKS)
}

const usd = (n) => (Math.abs(n) > 0 && Math.abs(n) < 0.01 ? (n < 0 ? '-<$0.01' : '<$0.01') : `${n < 0 ? '-' : ''}$${Math.abs(n).toFixed(2)}`)
const secs = (n) => {
  const s = Math.round(Math.abs(n))
  const body = s < 60 ? `${s}s` : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
  return n < 0 ? `-${body}` : body
}
const compact = (n) => {
  const a = Math.abs(n)
  const body = a < 1000 ? String(Math.round(a)) : a < 1e6 ? `${(a / 1000).toFixed(1)}k` : `${(a / 1e6).toFixed(2)}M`
  return n < 0 ? `-${body}` : body
}

/** One value of a fact row, by its unit. */
export function fmtValue(row, v) {
  if (row && row.kind === 'list') return arr(v).map((m) => String(m).replace('claude-', '')).join(', ') || 'not recorded'
  if (row && row.kind === 'text') return v === null || v === undefined || v === '' ? 'not recorded' : String(v)
  const n = num(v)
  if (n === null) return 'not recorded'
  switch (row && row.unit) {
    case 'usd': return (row.approximate ? '≈' : '') + usd(n)
    case 's': return secs(n)
    case 'score': return n.toFixed(2)
    case 'tokens': return compact(n)
    default: return String(Math.round(n * 100) / 100)
  }
}

/** The change from A to B, in words: `-50% (-$1.00)`, `same`, or `n/a` when a side did not record it. */
export function deltaText(row) {
  if (!row) return ''
  if (row.kind !== 'number') return row.same ? 'same' : 'differs'
  if (row.same) return 'same'
  const abs = num(row.abs)
  if (abs === null) return 'n/a'
  const absText = fmtValue({ ...row, approximate: false }, abs).replace(/^(\d)/, '+$1').replace(/^\$/, '+$')
  const pct = num(row.pct)
  return pct === null ? absText : `${pct > 0 ? '+' : ''}${Math.round(pct)}% (${absText})`
}

const BETTER = { a: { text: 'A better', tone: 'good' }, b: { text: 'B better', tone: 'good' } }
/** The verdict badge of a number row, or null (same, neutral, or a missing figure). */
export function betterBadge(row) {
  return row && row.kind === 'number' && BETTER[row.better] ? BETTER[row.better] : null
}

/** Which row tone: differing rows stand out. */
export const rowTone = (row) => (row && row.same === false ? 'differs' : 'same')

/** The nodes of the pipeline graph (window mode) for one side of the stage rows; a stage the side lacks is left out. */
export function stageNodes(stages, side) {
  return arr(stages).filter((s) => s && s[side]).map((s) => {
    const v = s[side]
    const ran = v.ran || 0
    return { id: s.component, ran, acted: v.acted || 0, errors: v.errors || 0, tokens_saved: v.tokens_saved || 0, usd_saved: 0,
      actions: { applied: v.acted || 0, ...(ran < (v.requests || 0) ? { skipped: (v.requests || 0) - ran } : {}) },
      state: ran === 0 ? 'off' : 'ran' }
  })
}
/** Requests the side's pipeline saw (the busiest stage), for the graph's "ran n of N". */
export const stageTotal = (stages, side) => arr(stages).reduce((m, s) => Math.max(m, (s && s[side] && s[side].requests) || 0), 0)

const STATE_WORD = { same: 'same', changed: 'changed', only_a: 'only in A', only_b: 'only in B' }
export const stageStateWord = (s) => STATE_WORD[s] || s
const SPAN_WORD = { same: '', differs: 'differs', only_a: 'only in A', only_b: 'only in B' }
export const spanStateWord = (s) => SPAN_WORD[s] || ''
const DIFF_WORD = { kind: 'kind', name: 'name', status: 'status', duration: 'duration', tokens: 'tokens' }
export const diffWords = (diffs) => arr(diffs).map((d) => DIFF_WORD[d] || d).join(', ')

/** One span cell: `tool · grep · 120 ms`. */
export function spanLine(s) {
  if (!s) return ''
  const ms = num(s.duration_ms)
  const parts = [s.category || s.kind, s.name, ms === null ? '' : ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`, /^(error|failed|blocked)$/i.test(s.status || '') ? s.status : '']
  return parts.filter(Boolean).join(' · ')
}

/** The summary sentence over the page. */
export function summaryLine(d) {
  if (!d) return ''
  if (d.identical_runs) return 'The same run on both sides: nothing differs.'
  const s = d.summary || {}
  return `${s.differing_facts || 0} of ${arr(d.facts).length} facts differ · ${s.changed_stages || 0} pipeline stage${s.changed_stages === 1 ? '' : 's'} changed · ${s.differing_spans || 0} span${s.differing_spans === 1 ? '' : 's'} differ`
}

/** A picker option label from a run row of GET /api/runs. */
export function optionLabel(r) {
  const title = String((r && (r.title || r.agent_name)) || '').trim() || `Run ${shortId(r && r.run_id)}`
  const when = r && r.started_at ? String(r.started_at).slice(0, 16).replace('T', ' ') : ''
  const cost = r && Number.isFinite(Number(r.total_cost_usd)) ? usd(Number(r.total_cost_usd)) : ''
  return [title.length > 48 ? `${title.slice(0, 47)}…` : title, shortId(r && r.run_id), [r && r.client, when].filter(Boolean).join(' '), cost].filter(Boolean).join(' · ')
}

/** The picker's options: the search results, plus the chosen run when it is not among them (a deep link). */
export function pickerOptions(results, chosen) {
  const rows = arr(results).filter((r) => r && r.run_id)
  const list = rows.map((r) => ({ id: r.run_id, label: optionLabel(r) }))
  if (chosen && !list.some((o) => o.id === chosen)) list.unshift({ id: chosen, label: `Run ${shortId(chosen)} (chosen; not in these results)` })
  return list
}

/** The honest sentence for an error of the comparison. */
export function errorSentence(message) {
  const m = String(message || '')
  if (/run not found/i.test(m)) return 'One of these runs is not available to you, or it does not exist. Pick two runs from the lists.'
  return m || 'The comparison could not be read.'
}

// ---- the dashboard row on top of the comparison: headline tiles with the major changes highlighted ----
const TILE_UNITS = ['usd', 'tokens', 's', 'score']      // the figures people compare first, in this order
const pctOf = (f) => { const p = num(f && f.pct); return p === null ? null : p }

/** The dashboard of a comparison: `tiles` (up to 6 number facts, differing ones first, the largest change first) and `major` (the key of the
 *  one tile with the biggest change where a side is better). Each tile: {key, label, a, b, delta, pct, tone: 'win' | 'loss' | 'neutral' | 'same',
 *  major}. A win is a change where B is better than A, a loss where A was better. Nothing is invented: a fact without a figure on both sides
 *  has no percentage and is never the major tile. */
export function dashboardTiles(facts) {
  const nums = arr(facts).filter((f) => f && f.kind === 'number')
  const rank = (f) => (f.same === false ? 0 : 1) * 1000 + (TILE_UNITS.indexOf(f.unit) < 0 ? 99 : TILE_UNITS.indexOf(f.unit)) * 10
  const withPct = (f) => Math.abs(pctOf(f) || 0)
  const picked = [...nums].sort((x, y) => (rank(x) - rank(y)) || (withPct(y) - withPct(x))).slice(0, 6)
  const judged = picked.filter((f) => BETTER[f.better] && pctOf(f) !== null && f.same === false)
  const top = judged.reduce((m, f) => (!m || withPct(f) > withPct(m) ? f : m), null)
  const tiles = picked.map((f) => ({
    key: f.key, label: f.label, a: fmtValue(f, f.a), b: fmtValue(f, f.b), delta: deltaText(f), pct: pctOf(f),
    tone: f.same ? 'same' : f.better === 'b' ? 'win' : f.better === 'a' ? 'loss' : 'neutral',
    major: !!top && top.key === f.key,
  }))
  return { tiles, major: top ? top.key : null }
}

/** One line for the major change, e.g. "Cost fell 98% (-$194.69): run B is better." Null when no judged change exists. */
export function majorSentence(facts) {
  const { tiles, major } = dashboardTiles(facts)
  const t = tiles.find((x) => x.key === major)
  if (!t || t.pct === null) return null
  const side = t.tone === 'win' ? 'B' : 'A'
  return `${t.label} ${t.pct < 0 ? 'fell' : 'rose'} ${Math.abs(Math.round(t.pct))}% from A to B (${t.delta.replace(/^[+-]?\d+% \(|\)$/g, '')}): run ${side} is better.`
}
