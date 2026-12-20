/* Pure helpers of the pages that adopt the shared run / runs / session scope without owning a VIEWS entry
   (Evaluation, Quality, Reliability, Insights, Context analytics): the scope gate, the query string of a scoped read,
   and the "runs behind this figure" list (GET /api/scope/runs-behind). Content-free: ids, titles and counts only. */
import { parseScope, scopeParams, overallScope, supports } from './scope.js'

/* The ds/scope VIEWS key these pages borrow: it offers run / runs / session / overall, which is what they honour. When
   VIEWS has entries of their own ('evaluation', 'quality', 'reliability', 'insights', 'contextanalytics') point this at
   them (docs/handoff/c3-ui-scope-b3/apply.md). */
export const ANALYTIC_VIEW = 'compression'
export const RUNS_LISTED = 50
export const COUNTED = ['run', 'runs', 'session']
export const isCounted = scope => !!scope && COUNTED.includes(scope.kind)

/** URL params -> the scope this page honours (a namespace or agent scope in the URL falls back to overall). */
export function pageScope(params, defaultRange = '24h') {
  const parsed = parseScope(params, { defaultRange })
  return supports(ANALYTIC_VIEW, parsed.kind) ? parsed : overallScope(parsed.range)
}

/** The scope's run / runs / session params for a read, as '&run=ID' ('' for overall: overall reads stay exactly as before). */
export function scopeQs(scope) {
  if (!isCounted(scope)) return ''
  const q = scopeParams(scope).toString()
  return q ? `&${q}` : ''
}

/** Add the scope to a read's URL (which already has a query string, or none). Overall: the URL unchanged. */
export function scopedUrl(url, scope) {
  const q = scopeQs(scope)
  if (!q) return url
  return url.includes('?') ? url + q : `${url}?${q.slice(1)}`
}

const fin = x => typeof x === 'number' && Number.isFinite(x)
const n0 = x => (fin(x) ? x.toLocaleString('en-US') : '—')
const score = x => (fin(x) ? x.toFixed(3) : '—')
const tok = x => (fin(x) ? x.toLocaleString('en-US') : '—')

/* metric -> heading of the list, the count noun, and the columns (key, label, formatter) of its facts. */
export const BEHIND = {
  evaluation: { title: 'Runs behind these scores', noun: 'scored call', cols: [['scored', 'Scored calls', n0], ['avg_score', 'Mean score', score]] },
  reliability: { title: 'Runs behind these requests', noun: 'forwarded request', cols: [['requests', 'Forwarded', n0], ['failed', 'Failed', n0]] },
  telemetry: { title: 'Runs behind these figures', noun: 'telemetry packet', cols: [['packets', 'Packets', n0], ['avg_quality', 'Mean quality', score], ['tokens_saved', 'Content tokens removed', tok]] },
  usage: { title: 'Runs behind these models', noun: 'model call', cols: [['calls', 'Calls', n0], ['input_tokens', 'Input tokens', tok], ['output_tokens', 'Output tokens', tok]] },
}

/** The rows of the "runs behind" list from GET /api/scope/runs-behind: link, label and formatted facts (largest first). */
export function behindRows(data, metric) {
  const spec = BEHIND[metric]
  const rows = data && Array.isArray(data.runs) ? data.runs : []
  if (!spec) return []
  return rows.filter(r => r && r.run_id).slice(0, RUNS_LISTED).map(r => ({
    id: r.run_id, to: `/runs/${r.run_id}`, title: r.title || '', client: r.client || '', started: r.started_at || null,
    subagents: fin(r.subagents) ? r.subagents : 0,
    cells: spec.cols.map(([k, label, f]) => ({ key: k, label, text: f(r[k]) })),
    count: fin(r[spec.cols[0][0]]) ? r[spec.cols[0][0]] : 0,
  }))
}

/** The sentence that says which runs the list covers (counts always stated). */
export function behindNote(shown, total, noun = 'run') {
  const s = fin(shown) ? shown : 0; const t = fin(total) ? total : 0
  if (!t) return ''
  const pl = x => `${x} ${noun}${x === 1 ? '' : 's'}`
  return s >= t ? `All ${pl(t)} behind these figures.` : `Showing the ${pl(s)} with the most records of ${t}; the figures above include all ${t}.`
}

/** How many listed runs recorded nothing for this metric (only when the whole list is shown): said, never hidden. */
export function silentRuns(data, metric) {
  const spec = BEHIND[metric]
  const rows = data && Array.isArray(data.runs) ? data.runs : []
  if (!spec) return 0
  const total = fin(data && data.runs_total) ? data.runs_total : rows.length
  const listedSilent = rows.filter(r => !(fin(r[spec.cols[0][0]]) && r[spec.cols[0][0]] > 0)).length
  return rows.length >= total ? listedSilent : 0
}

/** Why a scoped read has no figures, in words: 404 means no run or Session ID of that id is visible to this user. */
export function scopeMiss(kind, err, what = 'figures') {
  const w = kind === 'session' ? 'Session ID' : kind === 'runs' ? 'selected runs' : 'run'
  if (/not found|404/i.test(String(err || ''))) return `No ${w} with this id was found. It may not exist, or you may not have access to it.`
  return `Could not load the ${what} for this ${w}: ${err}`
}

/** The subtitle of a scoped page: which runs it covers. */
export function scopedWhat(kind) {
  return kind === 'session' ? 'one Session ID' : kind === 'run' ? 'one run' : 'a few runs'
}
