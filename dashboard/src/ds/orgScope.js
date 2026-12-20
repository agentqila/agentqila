// Scope of the org-wide Tool decisions and Attachments pages: overall (a time range, the unchanged read) or narrowed to
// one run, a few runs or one session (their whole life, subagent runs included: GET /api/scope/<page>).
import { parseScope, supports, overallScope, scopeParams, DEFAULT_RANGE } from './scope.js'
import { sinceFor } from './toolDecisionsView.js'

/** The scope from the URL params for a view id of ds/scope; a kind the view cannot honour is the overall page. */
export function orgScope(params, view, defaultRange = DEFAULT_RANGE) {
  const parsed = parseScope(params, { defaultRange })
  return supports(view, parsed.kind) ? parsed : overallScope(parsed.range)
}

/** The URL to read: the scoped route for a run / runs / session, else the overall summary since the range's start. */
export function orgScopeUrl(name, scope, now = Date.now()) {
  if (scope && ['run', 'runs', 'session'].includes(scope.kind)) return `/api/scope/${name}?${scopeParams(scope).toString()}`
  return `/api/${name}/summary?since=${encodeURIComponent(sinceFor(scope ? scope.range : DEFAULT_RANGE, now))}`
}
