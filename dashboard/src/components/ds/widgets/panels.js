// The panel registry of the renderer: Rust names a panel (`spec.panel`, e.g. "pipeline_graph", see `panels` in
// GET /api/dashboards/schema); this map says which EXISTING component draws it, unchanged. A widget naming a panel nobody
// registered shows an error state, never an empty box. The components that need a page's reads (Overview's /api/overview,
// the Savings tab's reads, the account cost read) take them from the provider the page wraps its dashboard in
// (OverviewData, CompressionData, AccountCostData); the registry itself holds no state.
import { OVERVIEW_PANELS } from './OverviewPanels'
import { COST_PANELS } from './CostPanels'

const PANELS = new Map(Object.entries({ ...OVERVIEW_PANELS, ...COST_PANELS }))

export function registerPanel(name, component) { PANELS.set(String(name), component) }
export function panelComponent(name, extra) { return (extra && extra[name]) || PANELS.get(String(name)) || null }
export function registeredPanels() { return Array.from(PANELS.keys()) }
