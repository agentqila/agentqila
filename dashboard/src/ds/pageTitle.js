// The browser tab title of a page: "Anomaly feed · Incidents · AgentQila". It comes from the same trail the breadcrumbs draw
// (shell.js breadcrumbs), so the tab, the history entry and the screen-reader announcement on navigation all say where you are.
// The page, then its parent page when the page is a tab of it (the parent's address is a prefix of the page's), then the product.
import { breadcrumbs } from '../shell.js'

export const PRODUCT_TITLE = 'AgentQila'
export const DEFAULT_TITLE = 'AgentQila — AI control plane'

export function pageTitle(pathname) {
  let crumbs = []
  try { crumbs = breadcrumbs(pathname || '/', null) } catch { crumbs = [] }
  const last = crumbs[crumbs.length - 1]
  if (!last || !last.label) return DEFAULT_TITLE
  const parts = [last.label]
  const prev = crumbs[crumbs.length - 2]
  const isParentPage = prev && prev.to && prev.to !== '/' && last.to && last.to !== prev.to && String(last.to).startsWith(`${String(prev.to).replace(/\/+$/, '')}/`)
  if (isParentPage && prev.label !== last.label) parts.push(prev.label)
  if (last.label === 'Overview' && !isParentPage) return `Overview · ${PRODUCT_TITLE}`
  return [...parts, PRODUCT_TITLE].join(' · ')
}
