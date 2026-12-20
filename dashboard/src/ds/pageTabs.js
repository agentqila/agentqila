// The tab plumbing of the page-consolidation plan (docs/superpowers/plans/2026-11-06-page-consolidation.md, sections 3, 8):
// which tabs a merged page shows, which one is open, and the URL that says so. Pure functions (node --test); the component
// that draws them is components/ds/PageTabs.jsx. An existing page component is mounted UNCHANGED as a tab body, so the
// rules here only decide visibility; they never touch what a body shows.
//
// A tab: {id, label, capability?: id | [ids], adminOnly?, orgWide?, leveled?}.
//  - capability (docs/capabilities.md, `ui:*` / `feature:*`): when ANY listed id is excluded the tab is hidden and a URL that
//    names it answers "excluded" (the server refuses the same route; the page shows the existing notice). A page whose tabs
//    are all excluded leaves the nav (pageAllExcluded).
//  - adminOnly: omitted (not disabled) for a principal who is not an admin.
//  - orgWide: in shared mode a principal without an org-level read sees the tab DISABLED with the nav's existing reason.
//
// URL sync, `mode`:
//  - 'path'  : <base>/<tab>      (`/cost/limits`; the default tab is the bare base `/cost`)
//  - 'hash'  : <base>#<tab>      (`/#suggestions`; the default tab is the bare base)
//  - 'query' : <base>?tab=<tab>  (other query parameters are kept)
// A /w/<workspace> prefix is part of `base` (callers pass the prefixed base).
import { isExcluded } from './capability.js'

/** The reason the nav gives a limited principal (shell.js navFor): kept word for word so both read the same. */
export const LIMITED_REASON = 'Organization-wide view: ask an admin'

const idsOf = (tab) => (Array.isArray(tab && tab.capability) ? tab.capability : tab && tab.capability ? [tab.capability] : [])

/** The excluded capability id that hides `tab` ('' when none does). `excluded` is capability.js's excludedMap. */
export const tabExcludedBy = (tab, excluded) => idsOf(tab).find((id) => isExcluded(excluded, id)) || ''

/**
 * The tabs a principal sees, in order: [{...tab, disabled, reason}]. Excluded and (for a non-admin) admin-only tabs are
 * omitted. `ctx` is the catalog context ({mode, role, org_wide}) or null.
 */
export function visibleTabs(tabs, { excluded = {}, ctx = null } = {}) {
  const isAdmin = !!ctx && ctx.role === 'admin'
  const limited = !!ctx && ctx.mode === 'shared' && !ctx.org_wide
  return (Array.isArray(tabs) ? tabs : [])
    .filter((t) => t && typeof t.id === 'string' && t.id)
    .filter((t) => !(t.adminOnly && !isAdmin))
    .filter((t) => !tabExcludedBy(t, excluded))
    // a tab whose data the server rolls up by level (`leveled`) stays open for a department admin: they read their department
    .map((t) => (limited && t.orgWide && !(t.leveled && ctx.department_admin) ? { ...t, disabled: true, reason: LIMITED_REASON } : { ...t, disabled: false, reason: '' }))
}

/** True when every tab of the page is excluded by policy (the page leaves the nav; its route answers 404). */
export const pageAllExcluded = (tabs, excluded) =>
  Array.isArray(tabs) && tabs.length > 0 && tabs.every((t) => !!tabExcludedBy(t, excluded))

/**
 * Which tab opens for the requested id: {id, status}. status: 'ok' (requested and shown, or no request -> the default),
 * 'excluded' (the id names a tab a capability hides), 'unknown' (names no tab; the default opens), 'denied' (the id names
 * an admin-only tab for a non-admin, or a disabled one: the default opens), 'none' (no tab is available at all).
 */
export function activeTab(tabs, requested, { excluded = {}, ctx = null, defaultId } = {}) {
  const all = Array.isArray(tabs) ? tabs : []
  const shown = visibleTabs(all, { excluded, ctx })
  const open = shown.filter((t) => !t.disabled)
  const fallback = (open.find((t) => t.id === defaultId) || open[0] || {}).id || ''
  if (!requested) return { id: fallback, status: fallback ? 'ok' : 'none' }
  const asked = all.find((t) => t.id === requested)
  if (!asked) return { id: fallback, status: fallback ? 'unknown' : 'none' }
  if (tabExcludedBy(asked, excluded)) return { id: '', status: 'excluded' }
  const hit = open.find((t) => t.id === requested)
  if (hit) return { id: hit.id, status: 'ok' }
  return { id: fallback, status: fallback ? 'denied' : 'none' }
}

const trimBase = (b) => (b && b.length > 1 ? b.replace(/\/+$/, '') : b || '/')

/** The tab id a location names ('' when none): `{mode, base, pathname, search, hash}`. */
export function tabFromLocation({ mode = 'path', base = '/', pathname = '', search = '', hash = '' } = {}) {
  if (mode === 'hash') return String(hash || '').replace(/^#/, '')
  if (mode === 'query') return new URLSearchParams(search || '').get('tab') || ''
  const b = trimBase(base)
  const prefix = b === '/' ? '/' : `${b}/`
  const p = String(pathname || '')
  if (!p.startsWith(prefix)) return ''
  const rest = p.slice(prefix.length).replace(/\/+$/, '')
  return rest.split('/')[0] || ''
}

/** The URL (path + query + hash) that opens tab `id`; the default tab is the bare page URL. Other query keys are kept. */
export function tabHref({ mode = 'path', base = '/', id = '', defaultId = '', search = '', hash = '' } = {}) {
  const isDefault = !id || id === defaultId
  const b = trimBase(base)
  if (mode === 'hash') return `${b}${search || ''}${isDefault ? '' : `#${id}`}`
  if (mode === 'query') {
    const q = new URLSearchParams(search || '')
    if (isDefault) q.delete('tab'); else q.set('tab', id)
    const s = q.toString()
    return `${b}${s ? `?${s}` : ''}${hash || ''}`
  }
  const path = isDefault ? b : `${b === '/' ? '' : b}/${id}`
  return `${path}${search || ''}${hash || ''}`
}

/**
 * The tab a key moves to, among the ids that can be opened: ArrowRight/ArrowLeft wrap, Home/End jump; null for any other key.
 * When the open tab is not in the list (an excluded tab's notice is showing) Left goes to the last tab and Right to the first.
 */
export function nextTabId(ids, openId, key) {
  const list = Array.isArray(ids) ? ids : []
  if (!list.length) return null
  const at = list.indexOf(openId)
  if (key === 'ArrowRight') return list[(at + 1) % list.length]
  if (key === 'ArrowLeft') return list[at < 0 ? list.length - 1 : (at - 1 + list.length) % list.length]
  if (key === 'Home') return list[0]
  if (key === 'End') return list[list.length - 1]
  return null
}

/** The query string to carry to another tab: `dropKeys` (parameters that only mean something on the tab being left, such as the Runs
 *  list's window, client, sort) are removed, every other key (scope keys) is kept. Returns '' or '?a=b'. */
export function tabSearch(search, dropKeys = []) {
  const q = new URLSearchParams(search || '')
  for (const k of dropKeys) q.delete(k)
  const t = q.toString()
  return t ? `?${t}` : ''
}
