// Plain-words labels that say what a figure is (and is not), and the small helpers that decide when to show them.
// Nothing here changes a number; the server computes every figure. Keep each sentence in one place so a page and its
// tooltip never disagree.

const num = v => (Number.isFinite(Number(v)) ? Number(v) : 0)
const fmt = v => num(v).toLocaleString('en-US')

/** Overview Safety: the cc_runs counters are lifetime; the per-request facts are counted in the window. Neither is Guard. */
export const SAFETY_LIFETIME = 'pipeline warnings, lifetime of active runs, not Guard firings'
export const SAFETY_WINDOW = 'pipeline warnings on requests in this window, not Guard firings'
export const safetyNote = scope => (scope === 'window' ? SAFETY_WINDOW : SAFETY_LIFETIME)

/** A tile whose server scope is not the window says so. */
export const LIFETIME_RUNS = 'lifetime of runs active in this window'
export const scopeNote = scope => (scope && scope !== 'window' ? LIFETIME_RUNS : '')

/** Observability ok_pct counts pipeline stages. */
export const OK_PCT_NOTE = 'pipeline stages, not provider success'

/** Every dollar figure is recomputed from usage rows with the price table in force today. */
export const PRICE_NOTE = "priced with today's price table"

/** The Runs heatmap's cost metric. */
export const HEATMAP_COST_NOTE = 'lifetime cost placed in the start bucket'

/** 'data starts 2026-11-04' from an ISO time, or '' when there is no row. */
export function firstDataNote(iso) {
  if (!iso) return ''
  const d = String(iso).slice(0, 10)
  return /^\d{4}-\d{2}-\d{2}$/.test(d) ? `data starts ${d}` : ''
}

/** Reach: 'N of M requests'. */
export function reachCount(n, m) {
  return `${fmt(n)} of ${fmt(m)} requests`
}

/** 'showing top N' when a list was cut at `cap` (the shown count reached it and the total is larger or unknown). */
export function showingTop(shown, total, cap) {
  const s = num(shown)
  const cut = total == null ? s >= num(cap) : num(total) > s
  return cut ? `showing top ${fmt(s)}${total == null ? '' : ` of ${fmt(total)}`}` : ''
}

/** True when a counter has ever been non-zero in the rows read: a figure that is always 0 is not shown. */
export const everNonZero = (values) => (Array.isArray(values) ? values : []).some(v => num(v) > 0)

/** Cache-miss ranges worth offering: from the smallest, up to the first one that reaches back to the first row. */
export function rangesForData(firstIso, nowMs = Date.now(), all = [['24h', 24], ['7d', 168], ['30d', 720]]) {
  const t = firstIso ? Date.parse(firstIso) : NaN
  if (!Number.isFinite(t)) return all.map(r => r[0])
  const ageH = Math.max(0, (nowMs - t) / 3600000)
  const out = []
  for (const [id, hours] of all) {
    out.push(id)
    if (hours >= ageH) break
  }
  return out
}
