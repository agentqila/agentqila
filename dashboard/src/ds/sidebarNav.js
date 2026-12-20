// Sidebar helpers: the 'N held' badge text for Debug, and whether the Debug item shows (debug mode on = the proxy answers).
export function heldBadge(state, paused) {
  if (state !== 'ok') return null
  const n = Array.isArray(paused) ? paused.length : 0
  return n > 0 ? `${n} held` : null
}
// `on`: the proxy's state from the Data sources read (true/false, null = unknown). It decides when known, so the menu, the
// banner and the chip agree; the forwarding poll decides only before the first read.
/** Where a sidebar row opens: a row with `toWhenOff` (Debug) opens that page while debug mode is off, its `to` while it is on. */
export const navTarget = (item, debugOn) => (item.toWhenOff && !debugOn ? item.toWhenOff : item.to)
/** A row is the current page when the path is under its `to` or, for Debug, under its `toWhenOff`'s parent. */
// the workspace pages (/w/<ws>/agents) light the tab their un-prefixed URL (/agents) names, as the Admin console's Workspaces tabs do
const WS_PREFIX = /^\/w\/[^/]+(?=\/)/
export const navActive = (item, pathname) => (!!item.toWhenOff && (pathname === item.to || pathname.startsWith(`${item.to}/`)))
  // a row that stands for a set of in-page tabs (Instance settings) stays on while any of its tabs is open
  || (item.tabs || []).some(t => pathname === t.to || pathname.startsWith(`${t.to}/`) || (WS_PREFIX.test(pathname) && (pathname.replace(WS_PREFIX, '') === t.to || pathname.replace(WS_PREFIX, '').startsWith(`${t.to}/`))))
export const debugItemVisible = (state, on = null) => (on === true || on === false ? on : state === 'ok')
