// Capabilities in the UI (docs/capabilities.md): which optional features and parts this install, org or workspace has
// switched off. The server decides (Rust, cc-policy); this file only reads GET /api/capabilities/effective and lets a
// nav entry, a page or a panel say "excluded by policy". A failed read means "nothing is excluded": the server refuses
// an excluded route itself, so the UI never has to guess.
import { useSyncExternalStore } from 'react'
import { apiFetch } from '../api.js'
import { hubPathRule } from './hubTabs.js'
import { NAV_PAGES } from './navLayout.js'

/** The notice text of an excluded part: not "No data available" and not "off". */
export const EXCLUDED_LABEL = 'Excluded by policy'
export const EXCLUDED_HELP = 'Turned off by your administrator: capabilities.yaml / org settings.'

/** Dashboard path (first match wins, longest first) -> the capability that gates its nav entry and page. Merged pages
 *  (incidents, debug, quality) and the old paths that redirect into them are decided per tab by hubTabs.js instead
 *  (pathExcludedId); the sub-path entries below only name the main id of a tab path for callers that want one. */
export const PATH_CAPABILITY = [
  ['/debug/setup', 'ui:debug-setup'],
  ['/connect/sources', 'ui:sources'],
  ['/connect/playground', 'ui:playground'],
  ['/settings/dictionary', 'ui:dictionary'],
  ['/runs/topology', 'ui:topology'],
  ['/runs/lineage', 'ui:lineage'],
  ['/cost/savings', 'ui:compression'],
  ['/cost/limits', 'ui:budget'],
  ['/cost/agents', 'ui:analytics'],
  ['/cost/models', 'ui:analytics'],
  ['/cost/combined', 'ui:finsecops'],
  ['/settings/audit/changes', 'ui:changes'],
  ['/settings/audit/compliance', 'ui:compliance'],
  ['/guard/approvals', 'ui:approvals'],
  ['/guard/security', 'ui:security'],
  ['/guard/alerts', 'ui:alerts'],
  ['/guard/tools', 'ui:tool-decisions'],
  ['/guard/attachments', 'ui:attachments'],
  ['/debug/step', 'ui:debugger'],
  ['/quality/dashboard', 'ui:evaluation'],
  ['/quality/results', 'ui:evaluation'],
  ['/quality/checks', 'ui:quality'],
  ['/quality/reliability', 'ui:reliability'],
  ['/offline-eval/overview', 'ui:evaluation'],
  ['/offline-eval/probes', 'ui:evaluation'],
  ['/offline-eval/datasets', 'ui:datasets'],
  ['/offline-eval/review', 'ui:datasets'],
  ['/offline-eval/setups', 'ui:ab-tests'],
  ['/offline-eval/runs', 'ui:ab-compare'],
  // the old Quality URLs of these tabs redirect (ds/routeAliases.js); the same ids keep the redirect itself unblocked
  ['/quality/overview', 'ui:evaluation'],
  ['/quality/setups', 'ui:ab-tests'],
  ['/quality/runs', 'ui:ab-compare'],
  ['/quality/datasets', 'ui:datasets'],
  ['/quality/review', 'ui:datasets'],
  ['/quality/probes', 'ui:evaluation'],
  ['/incidents/feed', 'feature:anomaly-detector'],
  ['/incidents/agent', 'feature:anomaly-detector'],
  ['/incidents', 'ui:incidents'],
  ['/anomalies', 'feature:anomaly-detector'],
  ['/connect', 'ui:connect'],
  ['/tool-decisions', 'ui:tool-decisions'],
  ['/attachments', 'ui:attachments'],
  ['/approvals', 'ui:approvals'],
]

/** An effective-set answer as a lookup: `{id: {level, rule}}` of what is excluded. */
export function excludedMap(payload) {
  const out = {}
  const rows = payload && Array.isArray(payload.excluded) ? payload.excluded : []
  for (const r of rows) if (r && typeof r.id === 'string') out[r.id] = { level: r.level || '', rule: r.rule || '' }
  // Pages an admin switched off for this scope (Admin > Features; the server's `nav_hidden` / `features_off`): entries `nav:<key>`.
  const keys = payload && Array.isArray(payload.nav_hidden) ? payload.nav_hidden : []
  const why = {}
  for (const f of payload && Array.isArray(payload.features_off) ? payload.features_off : []) for (const k of (f && f.nav) || []) why[k] = f
  for (const k of keys) if (typeof k === 'string') out[`${NAV_PREFIX}${k}`] = { level: (why[k] && why[k].level) || '', rule: 'feature_switch' }
  return out
}

export const NAV_PREFIX = 'nav:'

/** The nav key whose page owns `path` (the longest of NAV_PAGES paths that is the path or a parent of it; '' when none). The root
 *  page '/' matches only itself. */
export function navKeyForPath(path) {
  const p = String(path || '').split('?')[0].replace(/(.)\/$/, '$1')
  let best = '', len = -1
  for (const [key, page] of Object.entries(NAV_PAGES)) {
    for (const base of page.paths) {
      if ((p === base || (base !== '/' && p.startsWith(base + '/'))) && base.length > len) { best = key; len = base.length }
    }
  }
  return best
}

export const isExcluded = (map, id) => !!(map && Object.prototype.hasOwnProperty.call(map, id))

/** The capability that gates `path` ('' when none does). */
export function capabilityForPath(path) {
  const p = String(path || '')
  for (const [prefix, id] of PATH_CAPABILITY) if (p === prefix || p.startsWith(prefix + '/')) return id
  return ''
}

/**
 * The excluded capability id that blocks `path` ('' when none does). A merged page's tab path, and an old path that
 * redirects to a tab, is blocked when ANY id of that tab is excluded; a merged page's root only when EVERY tab is; any other
 * path by its single PATH_CAPABILITY id. The server decides the same way (capabilities.ui_path_refusal).
 */
export function pathExcludedId(path, map) {
  // an admin switched the page's feature off for this scope (fails open: no hidden list, nothing hidden)
  const nav = navKeyForPath(path)
  if (nav && isExcluded(map, `${NAV_PREFIX}${nav}`)) return `${NAV_PREFIX}${nav}`
  const rule = hubPathRule(path)
  if (rule && rule.anyOf) return rule.anyOf.find((id) => isExcluded(map, id)) || ''
  if (rule && rule.allTabs) {
    const hit = rule.allTabs.map((ids) => ids.find((id) => isExcluded(map, id)) || '')
    return hit.every(Boolean) ? hit[0] : ''
  }
  const id = capabilityForPath(path)
  if (id && isExcluded(map, id)) return id
  return ''
}

/** A nav entry is shown unless its path is excluded (see pathExcludedId). */
export const navItemAllowed = (item, map) => !pathExcludedId(item && item.to, map)

/** One line for the notice, naming the deciding level when the server said it. */
export function excludedText(map, id) {
  const e = map && map[id]
  if (e && e.rule === 'feature_switch') return e.level ? `Switched off by an administrator (${e.level} level).` : 'Switched off by an administrator.'
  return e && e.level ? `${EXCLUDED_LABEL} (${e.level} level).` : `${EXCLUDED_LABEL}.`
}

// ---- the shared read (one fetch, every hook subscribes) ----
let current = {}
let started = false
const listeners = new Set()
const emit = () => listeners.forEach((f) => f())

/** Read the effective set again (after a workspace change, or in a test). */
export async function refreshCapabilities(fetcher) {
  const get = fetcher || (async () => {
    const r = await apiFetch('/api/capabilities/effective', { keepSession: true })
    if (!r.ok) throw new Error(String(r.status))
    return r.json()
  })
  let ok = true
  try {
    current = excludedMap(await get())
  } catch (_) {
    current = {}
    ok = false
  }
  started = ok // a failed read (not signed in yet) is tried again by the next component that asks
  emit()
}

const subscribe = (f) => {
  listeners.add(f)
  if (!started) { started = true; refreshCapabilities() }
  return () => listeners.delete(f)
}
const snapshot = () => current

/** The excluded map (re-renders when it changes). */
export const useExcludedMap = () => useSyncExternalStore(subscribe, snapshot, snapshot)

/** `{excluded, text}` for one capability id. */
export function useCapability(id) {
  const map = useExcludedMap()
  return { excluded: isExcluded(map, id), text: excludedText(map, id) }
}
