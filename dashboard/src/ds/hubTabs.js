// Which capability ids own each tab of a merged page (page-consolidation plan). A tab is hidden when ANY of its ids is
// excluded (ds/pageTabs.js); a hub root is excluded only when EVERY tab is. The old per-page `ui:` ids keep working on the new
// tab URLs. The server has the other copy (python/context_compiler/capabilities.py HUB_TABS); python/tests/test_hub_capabilities.py
// and hubTabs.test.js keep the two equal. Pure.
export const HUB_TABS = {
  incidents: {
    open: ['ui:incidents'],
    feed: ['feature:anomaly-detector', 'ui:anomalies'],
    agent: ['feature:anomaly-detector', 'ui:rogue'],
  },
  debug: {
    held: ['ui:debug'],
    setup: ['ui:debug-setup'],
    step: ['ui:debugger'],
  },
  guard: {
    guard: ['ui:guard'],
    security: ['ui:security'],
    alerts: ['ui:alerts'],
    tools: ['ui:tool-decisions'],
    attachments: ['ui:attachments'],
    approvals: ['ui:approvals'],
  },
  'settings/audit': {
    changes: ['ui:changes'],
    compliance: ['ui:compliance'],
    admin: [], // Admin audit: admin role only (the tab is omitted for others), no capability id of its own
  },
  // Overview tabs live at `/` and `/#suggestions`: the key is not a path (`#`), it only names the tabs for the old-URL rule below
  '#overview': {
    today: [],
    suggestions: ['ui:insights'],
  },
  connect: {
    applications: ['ui:connect'],
    connect: ['ui:connect'],
    sources: ['ui:sources'],
    routing: ['ui:connect'],
    playground: ['ui:playground'],
  },
  // Settings: only the Dictionary tab has an id; the other sections (and the workspace's own Settings tabs) are not gated
  settings: {
    general: [],
    privacy: [],
    configuration: [],
    telemetry: [],
    dictionary: ['ui:dictionary'],
  },
  runs: {
    list: ['ui:runs'],
    heatmap: ['ui:runs'],
    topology: ['ui:topology'],
    lineage: ['ui:lineage'],
    // Traces is the Traces page (ui:traces) mounted in place; Explore replaced "Other views" and keeps its id (ui:runs)
    traces: ['ui:runs', 'ui:traces'],
    explore: ['ui:runs'],
    compare: ['ui:runs'],
  },
  cost: {
    savings: ['ui:compression'],
    limits: ['ui:budget'],
    agents: ['ui:analytics'],
    models: ['ui:analytics'], // By model: the same ids as By agent (no capability id of its own)
    combined: ['ui:finsecops'],
  },
  quality: {
    dashboard: ['ui:evaluation'], // the observed Dashboard (first tab, the default): Results' id, so access is identical
    results: ['ui:evaluation'], // legacy id: Results is now part of the Dashboard tab; old URLs still resolve here, then open the Dashboard
    checks: ['ui:quality'],
    reliability: ['ui:reliability'],
  },
  // Offline evaluation (own page since 2026-11-27; these tabs were Quality's 'Evaluate (offline)' group, same capability ids)
  'offline-eval': {
    overview: ['ui:evaluation'], // the Evaluation front door shares the evaluation id: one switch for both
    probes: ['ui:evaluation'], // Safety probes (E4): the evaluation switch, so access is identical
    datasets: ['ui:datasets'],
    review: ['ui:datasets'], // the review queue and judge agreement belong to the datasets they approve and the labels they feed
    setups: ['ui:ab-tests'],
    runs: ['ui:ab-compare'],
  },
}

/** Old first segment -> [hub, tab] (ds/routeAliases.js redirects these). */
export const HUB_OLD_SEGMENTS = {
  anomalies: ['incidents', 'feed'], rogue: ['incidents', 'agent'], debugger: ['debug', 'step'],
  evaluation: ['quality', 'results'], reliability: ['quality', 'reliability'], 'ab-tests': ['offline-eval', 'setups'],
  'ab-compare': ['offline-eval', 'runs'], datasets: ['offline-eval', 'datasets'],
  approvals: ['guard', 'approvals'],
  playground: ['connect', 'playground'], dictionary: ['settings', 'dictionary'],
  topology: ['runs', 'topology'], lineage: ['runs', 'lineage'],
  insights: ['#overview', 'suggestions'], compression: ['cost', 'savings'], budget: ['cost', 'limits'], analytics: ['cost', 'agents'], finsecops: ['cost', 'combined'],
  changes: ['settings/audit', 'changes'], compliance: ['settings/audit', 'compliance'],
  security: ['guard', 'security'], alerts: ['guard', 'alerts'], 'tool-decisions': ['guard', 'tools'], attachments: ['guard', 'attachments'],
}

/** Tabs that moved to another hub: [old hub, tab, new hub]. The old URL (/quality/setups ...) redirects to the new hub's tab (ds/routeAliases.js),
 *  and decides the same capability ids until it does. python/context_compiler/capabilities.py has the other copy. */
export const HUB_MOVED_TABS = [
  ['quality', 'overview', 'offline-eval'], ['quality', 'probes', 'offline-eval'], ['quality', 'datasets', 'offline-eval'],
  ['quality', 'review', 'offline-eval'], ['quality', 'setups', 'offline-eval'], ['quality', 'runs', 'offline-eval'],
]

/** The ids of one tab (a new array each call). */
export const tabCapability = (hub, tab) => [...((HUB_TABS[hub] || {})[tab] || [])]

const WS = /^\/w\/[^/]+/

/**
 * The capability ids a page path needs, as {anyOf: [ids]} (excluded when ANY is) or {allTabs: [[ids], ...]} (a hub root:
 * excluded when EVERY tab is), or null when the path is not a merged page or an old alias of a tab. A sub-path that names
 * no tab (an incident id, `review`) belongs to the hub's first tab.
 */
export function hubPathRule(pathname) {
  const parts = String(pathname || '').split('?')[0].replace(WS, '').split('/').filter(Boolean)
  if (!parts.length) return null
  const old = HUB_OLD_SEGMENTS[parts[0]]
  if (old && parts.length === 1) return { anyOf: tabCapability(old[0], old[1]) }
  // a hub key may be a two-segment prefix (`settings/audit`); the longest matching key wins (`settings` is a hub too)
  const key = Object.keys(HUB_TABS).sort((a, b) => b.split('/').length - a.split('/').length).find((k) => k.split('/').every((seg, i) => parts[i] === seg))
  const tabs = HUB_TABS[key]
  if (!tabs) return old ? { anyOf: tabCapability(old[0], old[1]) } : null
  const sub = parts[key.split('/').length] || ''
  if (sub === '') return { allTabs: Object.values(tabs).map((ids) => [...ids]) }
  if (tabs[sub]) return { anyOf: [...tabs[sub]] }
  const moved = HUB_MOVED_TABS.find(([from, tab]) => from === key && tab === sub)
  if (moved) return { anyOf: tabCapability(moved[2], sub) }
  return { anyOf: [...Object.values(tabs)[0]] }
}
