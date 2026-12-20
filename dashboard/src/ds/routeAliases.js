// Old URL -> new tab, as one pure data table (page-consolidation plan, section 5 "URL redirects"; owner rule: every old URL
// keeps working). 23 old paths redirect; `/debug/setup` is in the plan's table too but keeps its path (KEPT_PATHS).
// WIRED_ALIASES lists the ones the router redirects TODAY: a step adds an old path there only when the tab it points at is
// built (a redirect to a tab that does not exist would break the old page). App.jsx's AliasRedirect uses the wired ones.
//
// Rules, all in resolveAlias:
// - the query string is always kept;
// - the hash of the OLD url is kept; the table's own hash (only `/insights` -> `/#suggestions`, a tab named by the hash)
//   applies when the old url had none;
// - the same table applies under /w/<workspace>/... (shared mode); the prefix is kept;
// - a trailing slash is ignored; the match is on the whole path (so `/budget/x` is not an alias of `/budget`).
// The old path stays in PAGE_NAMES (shell.js) so Ctrl+K still finds it.
import { parseWsPath, wsPath } from '../shell.js'

/** [old path, new path, new hash ('' when none)]. */
export const ROUTE_ALIASES = [
  ['/insights', '/', 'suggestions'],
  ['/compression', '/cost/savings', ''],
  ['/budget', '/cost/limits', ''],
  ['/analytics', '/cost/agents', ''],
  ['/finsecops', '/cost/combined', ''],
  ['/topology', '/runs/topology', ''],
  ['/lineage', '/runs/lineage', ''],
  ['/security', '/guard/security', ''],
  ['/alerts', '/guard/alerts', ''],
  ['/tool-decisions', '/guard/tools', ''],
  ['/attachments', '/guard/attachments', ''],
  ['/anomalies', '/incidents/feed', ''],
  ['/rogue', '/incidents/agent', ''],
  ['/evaluation', '/quality/results', ''],
  ['/reliability', '/quality/reliability', ''],
  ['/ab-tests', '/offline-eval/setups', ''],
  ['/ab-compare', '/offline-eval/runs', ''],
  ['/datasets', '/offline-eval/datasets', ''],
  ['/debugger', '/debug/step', ''],
  ['/changes', '/settings/audit/changes', ''],
  ['/compliance', '/settings/audit/compliance', ''],
  ['/playground', '/connect/playground', ''],
  ['/dictionary', '/settings/dictionary', ''],
]

/** The old paths whose target tab exists and which the router redirects now (step 2: Incidents, Debug; step 3: Quality; step 4: Safety; step 5: Audit; step 6: Overview, Cost; step 7: Runs; step 8: Connect, Settings; step 9: Approvals). */
export const WIRED_ALIASES = [
  '/anomalies', '/rogue', '/debugger',
  '/evaluation', '/reliability', '/ab-tests', '/ab-compare', '/datasets',
  '/security', '/alerts', '/tool-decisions', '/attachments',
  '/changes', '/compliance',
  '/topology', '/lineage',
  '/playground', '/dictionary',
  '/approvals',
  '/insights', '/compression', '/budget', '/analytics', '/finsecops',
  '/system-map',
  '/quality/overview', '/quality/probes', '/quality/datasets', '/quality/review', '/quality/setups', '/quality/runs',
]

/** Aliases added after the plan's table (same rules): Approvals became a Safety tab in step 9 (plan section 10: "a Safety tab from day one"). */
export const POST_PLAN_ALIASES = [
  ['/approvals', '/guard/approvals', ''],
  ['/system-map', '/', ''],   // the System map page was removed (2026-11-23): its old URL opens the Overview
  // Offline evaluation became its own page (2026-11-27): the old Quality tabs of it keep working
  ['/quality/overview', '/offline-eval/overview', ''],
  ['/quality/probes', '/offline-eval/probes', ''],
  ['/quality/datasets', '/offline-eval/datasets', ''],
  ['/quality/review', '/offline-eval/review', ''],
  ['/quality/setups', '/offline-eval/setups', ''],
  ['/quality/runs', '/offline-eval/runs', ''],
]

/** Vocabulary aliases (E1, ECO plan section 4): the product words of the renamed Admin pages work as URLs too. The real routes keep their paths
 *  (/account/capabilities, /account/catalogs, /account/connectors), so no old link breaks. Wired as explicit routes in App.jsx (account routes). */
export const VOCAB_ALIASES = [
  ['/account/capmesh', '/account/capabilities', ''],
  ['/account/collections', '/account/catalogs', ''],
  ['/account/data-connectors', '/account/connectors', ''],
]

/** Paths the plan lists whose URL does not change. */
export const KEPT_PATHS = ['/debug/setup']

/** Routes that stay as they are and need no redirect (plan: "unchanged routes"). */
export const UNCHANGED_PATHS = ['/traces', '/trace', '/agent-run', '/handoffs', '/context-analytics',
  '/classic/context-analytics', '/classic/agent-run', '/classic/handoffs', '/classic/trace']

const BY_FROM = new Map([...ROUTE_ALIASES, ...POST_PLAN_ALIASES, ...VOCAB_ALIASES].map(([from, to, hash]) => [from, { to, hash }]))

const normal = (p) => {
  const s = typeof p === 'string' && p ? p : '/'
  return s.length > 1 ? s.replace(/\/+$/, '') || '/' : s
}

/**
 * Where an old URL now lives, or null when `pathname` is not an alias.
 * `resolveAlias('/w/ws1/budget', '?x=1', '#a')` -> '/w/ws1/cost/limits?x=1#a'. `live` (WIRED_ALIASES) limits it to the wired paths.
 */
export function resolveAlias(pathname, search = '', hash = '', live = null) {
  const inWs = parseWsPath(pathname)
  const path = normal(inWs ? inWs.tail : pathname)
  const hit = BY_FROM.get(path)
  if (!hit || (live && !live.includes(path))) return null
  const q = search && search !== '?' ? (search.startsWith('?') ? search : `?${search}`) : ''
  const h = hash && hash !== '#' ? (hash.startsWith('#') ? hash : `#${hash}`) : (hit.hash ? `#${hit.hash}` : '')
  const to = inWs ? wsPath(inWs.ws, hit.to) : hit.to
  return `${to}${q}${h}`
}

/** The old paths of the table (for a test or a link check). */
export const aliasPaths = () => ROUTE_ALIASES.map(([from]) => from)
