// The SPA side of the page-view counter (page-consolidation plan, section 9; the server side is POST /api/usage/page).
// What is sent: ONLY a route pattern such as `/runs/:runId` (never a run id, query, hash or workspace id). Nothing is sent
// while the org setting `usage.page_views` is off (the default): the setting is read once and remembered, and a report
// is dropped when it is off. The server refuses an off or invalid report itself; this file just avoids the traffic.
import { PAGE_NAMES, parseWsPath } from '../shell.js'

/** Pages that exist only in a workspace or have a parameter; (regex on the path without /w/<ws>) -> pattern. */
const DYNAMIC = [
  [/^\/runs\/[^/]+\/replay$/, '/runs/:runId/replay'],
  [/^\/runs\/[^/]+\/provenance$/, '/runs/:runId/provenance'],
  [/^\/runs\/(?!heatmap$|topology$|lineage$|traces$|explore$|compare$|other$)[^/]+$/, '/runs/:runId'],
  [/^\/incidents\/(?!feed$|agent$)[^/]+$/, '/incidents/:incidentId'],
  [/^\/span\/[^/]+$/, '/span/:spanId'],
  [/^\/context-catalog\/[^/]+(\/[^/]+)?$/, '/context-catalog/:nodeId'],
]
const WS_ONLY = ['/context-catalog', '/tools', '/prompts', '/agents', '/projects']

/** The route pattern of a location pathname, or '' when it is not a page worth counting (account, admin, unknown). */
export function pagePattern(pathname) {
  const inWs = parseWsPath(pathname || '')
  let p = String(inWs ? inWs.tail : pathname || '/').split('?')[0].split('#')[0]
  p = p.length > 1 ? p.replace(/\/+$/, '') || '/' : p
  if (p === '/account' || p.startsWith('/account/') || p === '/admin' || p.startsWith('/admin/')) return ''
  if (Object.prototype.hasOwnProperty.call(PAGE_NAMES, p) || WS_ONLY.includes(p)) return p
  for (const [re, pat] of DYNAMIC) if (re.test(p)) return pat
  return ''
}

let enabled = null // null = not read yet
export const resetPageViews = () => { enabled = null }
export const setPageViewsEnabled = (on) => { enabled = !!on }

/** Report one page open; `api` is {get(path) -> json|null, post(path, body)} (injected in tests). Never throws. */
export async function reportPageView(pattern, api) {
  if (!pattern) return false
  try {
    if (enabled === null) {
      const s = await api.get('/api/usage/settings')
      if (!s || typeof s !== 'object') return false // unreadable: ask again on the next page, do not remember "off"
      enabled = !!s.page_views
    }
    if (!enabled) return false
    await api.post('/api/usage/page', { page: pattern })
    return true
  } catch (_) {
    return false
  }
}
