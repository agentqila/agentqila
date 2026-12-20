// The fetch layer of the widget dashboards: the ONLY file that knows the routes and body shapes. The final shapes are in
// docs/superpowers/specs/2026-11-20-widget-dashboards-api.md (backend, Rust-validated):
//   GET  /api/dashboards/schema        -> {metrics:[{key,label,unit,value_kind,dimensions,filters,chart_types,tooltip}], windows:[ids], panels:[{key,label,component,pages}], ...}
//   GET  /api/dashboards?page=         -> {page, dashboards:[summary], default:"curated:<page>" | "<workspace dashboard id>"}
//   GET  /api/dashboards/{id}          -> {id, name, version, read_only, spec:{widgets, regions, filter_bar, footer, default_window, fixed_panels?}, ...}
//   POST /api/widgets/query {spec, filter:{window,workspace?,application?,agent?}, page?}
//        -> {rows:[{key,value,series?}], empty, error:{code,message}|null, as_of, window, metric, previous?, subs?, trend?, ignored_filters}
import { apiFetch, currentWorkspace, rememberedWorkspace } from '../api.js'
import { useStore } from '../store.js'
import { dashboardList, defaultDashboardId, normalizeResult, queryBody } from './widgets.js'

export const QUERY_TIMEOUT_MS = 30 * 1000

async function readJson(res) {
  try { return await res.json() } catch { return null }
}

/** The workspace header of a dashboard call. Dashboards are stored per workspace, so an org-level page in shared mode (no workspace
    in its URL: /account/cost, /account/monitor) names the caller's first workspace; the numbers still follow the caller's own run set. */
export function workspaceHeaders(state) {
  let st = state
  if (!st) { try { st = useStore.getState() } catch { st = null } }
  if (currentWorkspace() || !st) return {}
  const shared = st.catalogContext && st.catalogContext.mode === 'shared'
  const first = Array.isArray(st.workspaces) ? st.workspaces[0] : null
  // the workspace the user last worked in, else the first of theirs
  const mine = rememberedWorkspace()
  const id = (mine && Array.isArray(st.workspaces) && st.workspaces.some(w => (w.id || w.workspace_id) === mine) ? mine : null) || (first && (first.id || first.workspace_id))
  return shared && id ? { 'X-CC-Workspace': String(id) } : {}
}

/** On an org-level page of shared mode (no workspace in the URL) the widgets are scoped to the workspace named in the header; its
    name for the page's notice, else ''. */
export function orgPageWorkspace(state) {
  const h = workspaceHeaders(state)
  const id = h['X-CC-Workspace']
  if (!id) return null
  let st = state
  if (!st) { try { st = useStore.getState() } catch { st = null } }
  const w = st && Array.isArray(st.workspaces) ? st.workspaces.find(x => (x.id || x.workspace_id) === id) : null
  return { id, name: (w && (w.name || w.title)) || id }
}

const withWs = (opts = {}) => ({ ...opts, headers: { ...workspaceHeaders(), ...(opts.headers || {}) } })

async function getJson(path, fetcher) {
  const res = await fetcher(path, withWs())
  const body = await readJson(res)
  if (!res.ok || !body || typeof body !== 'object') {
    const e = body && body.error
    const msg = (e && (e.message || (typeof e === 'string' ? (body.message || body.reason || e) : ''))) || (body && typeof body.detail === 'string' && body.detail) || `request failed (HTTP ${res.status})`
    throw new Error(String(msg))
  }
  return body
}

export const fetchSchema = (fetcher = apiFetch) => getJson('/api/dashboards/schema', fetcher)

/** The page's dashboard list answer, as the server sends it. */
export const fetchDashboardList = (page, fetcher = apiFetch) => getJson(`/api/dashboards?page=${encodeURIComponent(page)}`, fetcher)

/** The dashboards of a page as an array (kept for callers that only list them). */
export async function fetchDashboards(page, fetcher = apiFetch) {
  return dashboardList(await fetchDashboardList(page, fetcher))
}

/** One dashboard with its body (`spec`). */
export const fetchDashboard = (id, fetcher = apiFetch) => getJson(`/api/dashboards/${encodeURIComponent(id)}`, fetcher)

/** The dashboard a page shows (the workspace default, else the curated one): list, then that dashboard's body. */
export async function fetchPageDashboard(page, fetcher = apiFetch) {
  const list = await fetchDashboardList(page, fetcher)
  const id = defaultDashboardId(list)
  if (!id) throw new Error('The server returned no dashboard for this page.')
  const dashboard = await fetchDashboard(id, fetcher)
  return { dashboard, list: dashboardList(list), defaultId: id }
}

/** Run one widget. Never throws: a network failure, an HTTP error or a client-side timeout comes back as {error:{code,message}}. */
export async function queryWidget(spec, filter, { fetcher = apiFetch, timeoutMs = QUERY_TIMEOUT_MS, page } = {}) {
  const ctl = typeof AbortController !== 'undefined' ? new AbortController() : null
  let timedOut = false
  const timer = ctl ? setTimeout(() => { timedOut = true; ctl.abort() }, timeoutMs) : null
  try {
    const res = await fetcher('/api/widgets/query', withWs({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(queryBody(spec, filter, page)), ...(ctl ? { signal: ctl.signal } : {}) }))
    const body = await readJson(res)
    if (!res.ok && !(body && body.error)) {
      const detail = body && typeof body.detail === 'string' ? `: ${body.detail}` : ''
      return { rows: [], asOf: null, empty: false, error: { code: `http_${res.status}`, message: `The query failed (HTTP ${res.status})${detail}.` } }
    }
    return normalizeResult(body)
  } catch (e) {
    if (timedOut) return { rows: [], asOf: null, empty: false, error: { code: 'timeout', message: `The query took longer than ${Math.round(timeoutMs / 1000)} s and was stopped.` } }
    return { rows: [], asOf: null, empty: false, error: { code: 'network', message: `Could not reach the server: ${e && e.message ? e.message : e}` } }
  } finally {
    if (timer) clearTimeout(timer)
  }
}
