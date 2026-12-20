/* The run / runs / session scope of the Security, Guard, Alerts, Anomalies and Rogue pages (pure functions, no React).
   The contract is ds/scope.js and docs/handoff/c3-ui-compression-scope/shared-scope.md; this file only holds what those
   five pages share: which scope kinds they honour, how a scope is appended to their reads, the runs-behind lists with
   their cap note, and the Security view model.
   OWNER RULE: every figure traces to runs by id or is an explicit overall total; nothing is split that was not recorded. */
import { parseScope, scopeParams, overallScope } from './scope.js'

const fin = x => typeof x === 'number' && Number.isFinite(x)
const n = x => (fin(x) ? x : 0)
const list = x => (Array.isArray(x) ? x : [])

/* ScopeBar / ScopeSearch take a VIEWS id from ds/scope.js. These pages honour exactly what the 'compression' entry does
   (run, runs, session, overall), so they borrow it until the entries named in docs/handoff/c3-ui-scope-b2/apply.md are
   added; then change the right-hand sides to the page's own id. */
export const SCOPE_VIEWS = { security: 'compression', guard: 'compression', alerts: 'compression', anomalies: 'compression', rogue: 'compression' }
export const PAGE_KINDS = ['run', 'runs', 'session', 'overall']
export const RUNS_LISTED = 50

export const isScoped = scope => !!scope && (scope.kind === 'run' || scope.kind === 'runs' || scope.kind === 'session')

/** URL params -> a scope these pages honour (namespace and agent scopes fall back to overall). */
export function pageScope(params, defaultRange = '7d') {
  const s = parseScope(params, { defaultRange })
  return PAGE_KINDS.includes(s.kind) ? s : overallScope(s.range)
}

/** The scope's own query string for a read ('run=..', 'runs=..', 'session=..'); '' for overall, so overall reads stay as they were. */
export const scopeQuery = scope => (isScoped(scope) ? scopeParams(scope).toString() : '')

/** url with the scope appended (url unchanged for overall). */
export function withScopeQuery(url, scope) {
  const q = scopeQuery(scope)
  if (!q) return url
  return url + (url.includes('?') ? '&' : '?') + q
}

/** 'this run' | 'these runs' | 'this Session ID' | 'overall'. */
export function scopeWhat(scope) {
  if (!scope) return 'overall'
  return scope.kind === 'session' ? 'this Session ID' : scope.kind === 'run' ? 'this run' : scope.kind === 'runs' ? 'these runs' : 'overall'
}

/** Links to the runs behind a figure, capped at RUNS_LISTED, with the count note. ids may repeat. */
export function runLinks(ids, total, cap = RUNS_LISTED) {
  const seen = [...new Set(list(ids).filter(i => typeof i === 'string' && i))]
  const t = Math.max(fin(total) ? total : 0, seen.length)
  const shown = seen.slice(0, cap)
  const note = !t ? '' : shown.length >= t ? `All ${t} run${t === 1 ? '' : 's'} behind these figures.` : `Showing ${shown.length} of ${t} runs behind these figures.`
  return { links: shown.map(id => ({ id, short: id.slice(0, 8), to: `/runs/${id}` })), shown: shown.length, total: t, note }
}

/** The run ids of a list of rule firings (the root run, else the run), in order, without repeats. */
export function firingRunIds(firings) {
  return [...new Set(list(firings).map(f => (f && (f.root_run_id || f.run_id)) || '').filter(Boolean))]
}

/** Sentence for a scoped read that found nothing visible (404) or failed. */
export function scopedMissText(kind, err, noun = 'data') {
  const what = kind === 'session' ? 'Session ID' : kind === 'runs' ? 'selected runs' : 'run'
  if (/not found|404/i.test(String(err || ''))) return `No ${what} with this id was found. It may not exist, or you may not have access to it.`
  return `Could not load ${noun} for this ${what}: ${err}`
}

/** Security for a scope, from GET /api/safety and /api/moderation with the scope params. Rows with no run id cannot be
    placed in a run, so a scope never contains them; the coverage line says how many of the runs have any rows. */
export function securityScoped(safety, moderation) {
  const s = safety || {}
  const sc = s.scope || {}
  const m = moderation || null
  const inScope = n(sc.runs_in_scope)
  const withRows = n(sc.runs_with_rows)
  const runs = list(sc.runs).map(r => ({ id: r.run_id, to: `/runs/${r.run_id}`, pii: n(r.pii), secrets: n(r.secrets), blocks: n(r.blocks), guardrails: n(r.guardrails) }))
  return {
    pii: n(s.total_pii), secrets: n(s.total_secrets), blocked: n(s.blocks), guardrails: n(s.guardrail_count),
    events: list(s.guardrail_events), runs, inScope, withRows,
    moderation: m ? { scanned: n(m.total_scanned), blocked: n(m.total_blocked), score: fin(m.avg_safety_score) ? m.avg_safety_score : null } : null,
    coverage: !inScope ? '' : withRows >= inScope
      ? `All ${inScope} run${inScope === 1 ? '' : 's'} have safety rows.`
      : `${withRows} of ${inScope} run${inScope === 1 ? '' : 's'} (subagent runs included) have safety rows; the others have none recorded. Rows recorded without a run id cannot be placed in a run and are not counted here.`,
    list: runLinks(runs.map(r => r.id), withRows),
  }
}
