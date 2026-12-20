// View-model rules for the compact top bar: one row, icon-first, text in tooltips and accessible names.

/** 'Organization / General / Default': the full breadcrumb path as text (tooltip and accessible name). */
export const crumbPath = (items) => (Array.isArray(items) ? items : []).map((c) => c && c.label).filter(Boolean).join(' / ')

/** Keep the first crumb and the last `tail` crumbs; the ones between collapse into one ellipsis entry
    {ellipsis: true, label: '…', hidden: [crumbs], title: full path}. Short paths (<= tail + 2) are returned unchanged. */
export function collapseCrumbs(items, tail = 2) {
  const list = Array.isArray(items) ? items.filter(Boolean) : []
  if (list.length <= tail + 2) return list
  const hidden = list.slice(1, list.length - tail)
  return [list[0], { ellipsis: true, label: '…', hidden, title: crumbPath(list) }, ...list.slice(list.length - tail)]
}

/** The events badge: '' for none, the count up to 999, then '999+'. */
export function eventBadge(n) {
  const v = Number.isFinite(n) ? Math.max(0, Math.floor(n)) : 0
  if (v === 0) return ''
  return v > 999 ? '999+' : String(v)
}

/** '1,234 events' / '1 event' / '0 events': the events control's accessible name and tooltip. */
export function eventsLabel(n) {
  const v = Number.isFinite(n) ? Math.max(0, Math.floor(n)) : 0
  return `${v.toLocaleString('en-US')} event${v === 1 ? '' : 's'}`
}

/** The live indicator's shape per state, so colour is never the only carrier. */
export const LIVE_SHAPE = { connected: 'filled dot', reconnecting: 'hollow ring', disconnected: 'square' }

/** 'Live updates: connected (filled dot)': the compact indicator's accessible name. */
export const liveAria = (state) => `Live updates: ${state} (${LIVE_SHAPE[state] || 'unknown'})`

/** 'demo-admin, admin': the avatar's tooltip and accessible name. */
export function userLabel(user) {
  const name = (user && user.username) || 'user'
  const role = (user && user.role) || 'viewer'
  return `${name}, ${role}`
}

/** 'Scope: All bound catalogs': the scope button's tooltip and accessible name. */
export const scopeLabel = (current) => `Scope: ${current || 'none'}`

/** 'Local time: 11:08:51': the clock's tooltip and accessible name. */
export const clockLabel = (d) => `Local time: ${d instanceof Date && !Number.isNaN(d.getTime()) ? d.toLocaleTimeString() : 'unknown'}`

/** What a crumb is, for the small type label and its tooltip: Organization, Department, Workspace, or null for a page.
 *  Derived from where the crumb points, so the crumb lists themselves keep their {label, to} shape. */
export function crumbKind(crumb, pathname = '') {
  if (!crumb || !crumb.to && crumb.to !== '') return null
  const inWs = /^\/w\/[^/]+/.test(pathname || '')
  if (crumb.to === '/account' && inWs) return { kind: 'Organization', tip: 'The organization this workspace belongs to.' }
  if (inWs && /^\/w\/[^/]+\/?$/.test(crumb.to)) return { kind: 'Workspace', tip: 'The workspace you are looking at. Runs, costs and guard on this page are scoped to it.' }
  if (inWs && (crumb.to === '/account/departments' || crumb.to === '') ) return { kind: 'Department', tip: 'The department this workspace belongs to.' }
  return null
}
