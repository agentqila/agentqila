// The write side of the widget dashboards: duplicate, save, delete, default, export, import and CSV. The read side
// (schema, list, query) is ds/widgetsApi.js. Every call takes a `fetcher` (default apiFetch) so tests run against fixtures,
// and answers {ok, data} or {ok:false, status, error:{kind,message,errors,offerReload}} (never throws). Routes and shapes:
// docs/superpowers/specs/2026-11-20-widget-dashboards-api.md.
import { apiFetch } from '../api.js'
import { queryBody } from './widgets.js'
import { workspaceHeaders } from './widgetsApi.js'
import { adoptBody, classifyError, duplicateBody, keepMineBody, precheckImport, saveBody } from './widgetEditor.js'

const JSON_HEADERS = { 'Content-Type': 'application/json' }

async function call(fetcher, method, path, body) {
  let res
  try {
    // An org-level page of shared mode names a workspace in X-CC-Workspace (workspaceHeaders), as the reads do.
    res = await fetcher(path, method === 'GET' ? { headers: workspaceHeaders() } : { method, headers: { ...workspaceHeaders(), ...JSON_HEADERS }, body: JSON.stringify(body === undefined ? {} : body) })
  } catch (e) {
    return { ok: false, status: 0, error: { kind: 'network', message: `Could not reach the server: ${e && e.message ? e.message : e}`, errors: [], offerReload: false } }
  }
  let parsed = null
  try { parsed = await res.json() } catch { parsed = null }
  if (!res.ok) return { ok: false, status: res.status, error: classifyError(res.status, parsed) }
  return { ok: true, status: res.status, data: parsed }
}

const enc = (id) => encodeURIComponent(id)

export const fetchDashboard = (id, fetcher = apiFetch) => call(fetcher, 'GET', `/api/dashboards/${enc(id)}`)
/** The page listing as the server gives it: {page, dashboards:[summary], default}. */
export const fetchPageList = (page, fetcher = apiFetch) => call(fetcher, 'GET', `/api/dashboards?page=${enc(page)}`)
/** One click on a curated (or any) dashboard: POST /api/dashboards {page, name, from}. The original stays read-only. */
export const duplicateDashboard = (d, fetcher = apiFetch) => call(fetcher, 'POST', '/api/dashboards', duplicateBody(d))
/** The edit flow of a curated dashboard: POST /api/dashboards/{curated id}/my-copy {} makes this workspace's copy ("<Title>: my copy")
    or answers the one it already has (`created` says which). Admin only (403 otherwise). */
export const myCopy = (id, fetcher = apiFetch) => call(fetcher, 'POST', `/api/dashboards/${enc(id)}/my-copy`, {})
/** Save with expected_version. A 409 comes back as error.kind 'conflict' with offerReload. */
export const saveDashboard = (state, fetcher = apiFetch) => call(fetcher, 'PUT', `/api/dashboards/${enc(state.id)}`, saveBody(state))
/** "Keep my version": PUT with acknowledge_original:true (the spec is not touched; the original's version is acknowledged). */
export const keepMyVersion = (state, fetcher = apiFetch) => call(fetcher, 'PUT', `/api/dashboards/${enc(state.id)}`, keepMineBody(state))
/** "Reset to the new original": POST /api/dashboards/{id}/adopt-original {expected_version}. */
export const adoptOriginal = (state, fetcher = apiFetch) => call(fetcher, 'POST', `/api/dashboards/${enc(state.id)}/adopt-original`, adoptBody(state))
export const deleteDashboard = (id, fetcher = apiFetch) => call(fetcher, 'DELETE', `/api/dashboards/${enc(id)}`)
export const setDefaultDashboard = (id, fetcher = apiFetch) => call(fetcher, 'POST', `/api/dashboards/${enc(id)}/default`, {})
export const exportDashboard = (id, fetcher = apiFetch) => call(fetcher, 'GET', `/api/dashboards/${enc(id)}/export`)

/** Import a dashboard JSON text. The text is pre-checked against the schema (nothing is sent when it fails); the server then
    checks it again and a rejection comes back with its messages. Either way nothing is stored on failure. */
export async function importDashboard(text, schema, fetcher = apiFetch, name) {
  const pre = precheckImport(text, schema)
  if (!pre.ok) return { ok: false, status: 0, stored: false, error: { kind: 'invalid', message: 'This dashboard cannot be imported.', errors: pre.errors, offerReload: false } }
  const r = await call(fetcher, 'POST', '/api/dashboards/import', name ? { dashboard: pre.doc, name } : { dashboard: pre.doc })
  return r.ok ? r : { ...r, stored: false }
}

/** CSV of one widget: POST /api/widgets/query.csv with the same body as the query. An error answers JSON, shown as the error. */
export async function widgetCsv(spec, filter, fetcher = apiFetch) {
  let res
  try { res = await fetcher('/api/widgets/query.csv', { method: 'POST', headers: { ...workspaceHeaders(), ...JSON_HEADERS }, body: JSON.stringify(queryBody(spec, filter)) }) } catch (e) {
    return { ok: false, status: 0, error: { kind: 'network', message: `Could not reach the server: ${e && e.message ? e.message : e}`, errors: [], offerReload: false } }
  }
  const type = (res.headers && res.headers.get && res.headers.get('content-type')) || ''
  if (!res.ok || /json/i.test(type)) {
    let body = null
    try { body = await res.json() } catch { body = null }
    const inner = body && body.error && typeof body.error === 'object' ? body.error : null
    return { ok: false, status: res.status, error: inner ? { kind: 'other', message: inner.message || 'The export failed.', errors: [], offerReload: false } : classifyError(res.status, body) }
  }
  return { ok: true, status: res.status, data: await res.text(), filename: `${String(spec.id || spec.metric || 'widget')}.csv` }
}

/** Hand a text to the browser as a file (CSV, JSON). A no-op without a DOM. */
export function downloadText(filename, text, mime = 'text/plain') {
  if (typeof document === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) return false
  const url = URL.createObjectURL(new Blob([text], { type: `${mime};charset=utf-8` }))
  const a = document.createElement('a')
  a.href = url; a.download = filename
  document.body.appendChild(a); a.click(); a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
  return true
}
