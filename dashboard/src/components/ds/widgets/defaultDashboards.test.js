// Parity of the curated dashboards with the Classic pages (spec section 7.1-7.3). The curated dashboards are Rust data; this reads a
// snapshot of them (fixtures/curated.json, from `python dashboard/scripts/gen-widget-fixture.py`; python/tests/test_widget_fixture_fresh.py
// keeps it equal to the core). Owner rule: no tile, chart, table or panel the Classic page shows may be missing from the Dashboard
// view. A Classic-only element is a failing test: every testid of a Classic page source is either in the curated dashboard (a widget,
// a region or a fixed panel) or in the short EXCEPTIONS / KNOWN_GAPS lists below, each with its reason.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { layoutBlocks, dashboardWidgets } from '../../../ds/widgets.js'

const here = (p) => fileURLToPath(new URL(p, import.meta.url))
const FIX = JSON.parse(readFileSync(here('./fixtures/curated.json'), 'utf8'))
const dash = (key) => FIX.curated.find((d) => d.key === key)
const src = (p) => readFileSync(here(`../../../${p}`), 'utf8')
const ids = (d) => new Set(d.widgets.map((w) => w.id))
const byId = (d, id) => d.widgets.find((w) => w.id === id)

// ---- the rows of the parity table: [Classic element, widget id, testid it must carry] ---------------------------------------
const ROWS_71 = [
  ['Outcomes: Spend in window', 'outcome_spend', 'overview-outcome-spend'], ['Outcomes: Runs in window', 'outcome_runs', 'overview-outcome-runs'],
  ['Outcomes: Pipeline errors', 'outcome_pipeline_errors', 'overview-outcome-errors'], ['Outcomes: Decisions and findings', 'outcome_decisions', 'overview-outcome-decisions'],
  ['Platform strip', 'platform_strip', 'platform-strip'], ['Needs attention', 'needs_attention', 'needs-attention'], ['Running now / Quiet runs', 'running_now', 'running-now'],
  ['Tile Budget this month', 'tile_budget', 'budget-tile'], ['Tile Spend in window', 'tile_spend', 'overview-tile-spend'], ['Tile Cache hit rate', 'tile_cache_hit', 'overview-tile-cache'],
  ['Tile Compression', 'tile_compression', 'overview-tile-compression'], ['Tile Runs', 'tile_runs', 'overview-tile-runs'], ['Tile Safety', 'tile_safety', 'overview-tile-safety'],
  ['Tile Guard', 'tile_guard', 'guard-tile'], ['Tile Evaluation', 'tile_evaluation', 'evaluation-tile'], ['Tile Observability', 'tile_observability', 'observability-tile'],
  ['Tile Unattributed', 'tile_unattributed', 'overview-tile-unattributed'], ['Origin coverage tile', 'tile_origin_coverage', 'origin-coverage'],
  ['PathSplit', 'path_split', 'path-split'], ['LlmSpendPanel', 'llm_spend', 'llm-spend-panel'], ['TopFixesPanel', 'top_fixes', 'top-fixes'],
  ['Most expensive runs table', 'top_runs', 'overview-top-runs'], ['Trend latency P95', 'trend_latency', 'trend-latency'], ['Trend overhead', 'trend_overhead', 'trend-overhead'],
  ['Trend anomalies per day', 'trend_anomalies', 'trend-anomalies'], ['Trend held per day', 'trend_held', 'trend-held'], ['Trend card latency', 'trend_card_latency', 'trend-card-latency'],
  ['Trend card overhead', 'trend_card_overhead', 'trend-card-overhead'], ['Pipeline across runs graph', 'pipeline_graph', 'pipeline-graph'],
]
const REGIONS_71 = [['outcomes', 'overview-outcomes'], ['tiles', 'overview-tiles'], ['trends', 'overview-trends']]
const ROWS_72 = [
  ['Tile Runs (+ failed delta)', 'ct_tile_runs', 'ct-tile-runs'], ['Tile Denied calls', 'ct_tile_denied', 'ct-tile-denied'],
  ['Tile Spend this month', 'ct_tile_spend', 'ct-tile-spend'], ['Tile Saved by compression', 'ct_tile_savings', 'ct-tile-savings'], ['Trend (runs per day)', 'ct_trend_runs', 'ct-trend-runs'],
]
// Control Tower keeps these as the existing components in place (section 15 call 1): the curated dashboard lists them as fixed_panels.
const FIXED_72 = [['Verdict', 'verdict', 'ct-verdict'], ['Platform health', 'platform_health', 'ct-platform'], ['Needs attention', 'signals_attention', 'ct-attention'], ['Healthy', 'signals_healthy', 'ct-healthy'],
  ['Not set up', 'signals_not_set_up', 'ct-notsetup'], ['Alerts', 'alerts', 'ct-alerts'], ['Access hygiene', 'access_hygiene', 'ct-hygiene'], ['What changed', 'change_feed', 'ct-changes'],
  ['Departments', 'cards_departments', 'ct-cards-departments'], ['Workspaces', 'cards_workspaces', 'ct-cards-workspaces'], ['Onboarding queue', 'cards_onboarding', 'ct-cards-onboarding'], ['Conformance', 'cards_conformance', 'ct-cards-conformance']]
const ROWS_73 = [
  ['Account Cost: Spend', 'cost_spend', 'tile-spend'], ['Forecast, this month', 'cost_forecast', 'tile-forecast'], ['Provider cache savings', 'cost_cache_savings', 'tile-cache'],
  ['AQ compression savings', 'cost_compression_savings', 'tile-compression'], ['Daily chart', 'cost_daily', 'cost-daily-chart'], ['Spend by workspace with budget status', 'cost_by_workspace', 'cost-table'],
  ['Savings: tokens', 'comp_tokens', 'comp-tokens'], ['Savings: dollars', 'comp_usd', 'comp-usd'], ['Savings: smaller by', 'comp_pct', 'comp-pct'], ['Savings: requests touched', 'comp_touched', 'comp-touched'],
  ['Savings: quality change', 'comp_quality', 'comp-quality'], ['Savings: stages acting', 'comp_stages', 'comp-stages'], ['Tokens saved over time', 'comp_trend', 'comp-trend'],
  ['Savings by agent', 'comp_by_agent', 'comp-agents'], ['Savings by namespace', 'comp_by_namespace', 'comp-namespaces'], ['By stage table', 'comp_stage_table', 'comp-stage-table'],
  ['What compression could touch', 'comp_reach', 'comp-reach'], ['What compression would save', 'comp_shadow', 'comp-shadow'], ['Where nothing was eligible', 'comp_idle', 'comp-idle'],
  ['By model table', 'model_table', 'cost-by-model-table'], ['By model bar', 'model_bar', 'cost-by-model-bar'], ['Models view (drill target)', 'models_drill', 'models-view'],
]

const rowsTest = (name, key, rows) => test(name, () => {
  const d = dash(key)
  for (const [what, id, testid] of rows) {
    const w = byId(d, id)
    assert.ok(w, `${key}: "${what}" has no widget ${id}`)
    assert.equal(w.testid, testid, `${key}: "${what}" lost its testid`)
  }
})
rowsTest('every_parity_row_of_7_1_is_present_with_its_testid', 'overview', ROWS_71)
rowsTest('every_parity_row_of_7_2_is_present_with_its_testid', 'control_tower', ROWS_72)
rowsTest('every_parity_row_of_7_3_is_present_with_its_testid', 'cost', ROWS_73)

test('regions keep the Classic containers and the filter bar and footer carry the range, updated-ago and spend scope', () => {
  const o = dash('overview')
  for (const [id, testid] of REGIONS_71) assert.equal(o.regions.find((r) => r.id === id).testid, testid)
  assert.equal(o.regions.find((r) => r.id === 'tiles').collapsible, true, 'Classic keeps the metric tiles in a collapsed <details>')
  for (const k of ['overview', 'control_tower', 'cost']) {
    assert.ok(dash(k).filter_bar.includes('window'), `${k}: time range`)
    assert.ok(dash(k).footer.includes('updated_ago'), `${k}: updated-ago in the footer`)
    if (k === 'overview') assert.deepEqual(dash(k).footer, ['as_of', 'updated_ago', 'spend_scope'])
  }
  assert.ok(dash('cost').regions.some((r) => r.testid === 'cost-tiles') && dash('control_tower').regions.some((r) => r.testid === 'ct-tiles'))
})

test('Control Tower: only the 4 tiles and the trend are widgets; every fixed panel is listed and still in ControlTowerView', () => {
  const d = dash('control_tower')
  assert.deepEqual(d.widgets.map((w) => w.id).sort(), ROWS_72.map((r) => r[1]).sort())
  assert.deepEqual(d.widgets.filter((w) => w.kind === 'panel'), [], 'no panel widget on Control Tower: its panels stay fixed')
  assert.deepEqual(d.fixed_panels.map((p) => [p.panel, p.testid]).sort(), FIXED_72.map((r) => [r[1], r[2]]).sort())
  const ct = src('components/ds/ControlTowerView.jsx')
  for (const [what, , testid] of FIXED_72) {
    if (testid.startsWith('ct-cards-')) continue   // the cards are `<Cards label=...>` (data-testid built from the label)
    // Access hygiene left the Classic page (2026-11-29 re-plan: its counts are the strip of Admin > Users). The curated spec
    // (crates/cc-observe widgets.rs) still lists the panel: removing it is a curated-dashboard version bump, a follow-up.
    if (testid === 'ct-hygiene') { assert.ok(!ct.includes('"ct-hygiene"'), 'ct-hygiene is gone from the Classic page'); continue }
    assert.ok(ct.includes(`"${testid}"`), `${what}: ${testid} is no longer in ControlTowerView`)
  }
  for (const label of ['department', 'workspace']) assert.ok(ct.includes(`label="${label}"`) || ct.includes(`\`ct-\${label}-`), `${label} cards`)
  assert.ok(ct.includes('Onboarding queue') && ct.includes('Department policy conformance'))
})

test('every panel a curated dashboard names has a component registered in the renderer, and that component exists in the source', () => {
  const reg = src('components/ds/widgets/OverviewPanels.jsx') + src('components/ds/widgets/CostPanels.jsx')
  const registered = new Set([...reg.matchAll(/^\s+([a-z_]+): [A-Za-z]+,?$/gm)].map((m) => m[1]))
  const named = new Set()
  for (const d of FIX.curated) for (const w of d.widgets) if (w.kind === 'panel') named.add(w.panel)
  const schemaKeys = new Set(FIX.panels.map((p) => p.key))
  for (const p of named) {
    assert.ok(schemaKeys.has(p), `${p} is not in the schema's panel registry`)
    assert.ok(registered.has(p), `panel ${p} (${(FIX.panels.find((x) => x.key === p) || {}).component}) has no component registered in the renderer`)
  }
})

test('widgets of the Overview lay out as the Classic page orders them: panels, outcomes, running now, tiles, then the long panels, trends, graph', () => {
  const order = layoutBlocks({ curated_key: 'overview', spec: dash('overview') }).map((b) => (b.region ? `region:${b.region.id}` : b.widgets.map((w) => w.id).join('+')))
  assert.deepEqual(order, ['platform_strip+needs_attention', 'region:outcomes', 'running_now', 'region:tiles', 'path_split+llm_spend+top_fixes+top_runs', 'region:trends', 'pipeline_graph'].map((s) => s))
  assert.equal(dashboardWidgets({ spec: dash('overview') }).length, 29)
})

// ---- Classic-only elements: the testids of the Classic page sources --------------------------------------------------------
const testidsOf = (text) => new Set([...text.matchAll(/(?:data-testid|testid)="([^"]+)"/g)].map((m) => m[1]))
const covered = (key) => {
  const d = dash(key)
  const s = new Set(d.widgets.map((w) => w.testid).filter(Boolean))
  for (const r of d.regions) s.add(r.testid)
  for (const p of d.fixed_panels || []) s.add(p.testid)
  return s
}

// Present in a Classic page source and legitimately not a widget of its own. Each has its reason.
const EXCEPTIONS = {
  overview: {
    'as-of': 'dashboard footer (as_of)', 'overview-metric-details': 'the collapsed region wrapper: region `tiles` (testid overview-tiles) is collapsible',
    'decision-bar': 'inside FiredPanel, reused by the pipeline_graph panel', 'stage-head': 'inside FiredPanel, reused by the pipeline_graph panel',
    'evaluation-honesty-tip': 'inside InsightTile, reused by the evaluation_tile panel', 'observability-ok-tip': 'inside InsightTile, reused by the observability_tile panel',
  },
  control_tower: {
    'ct-causes': 'inside the Needs attention cards (signals_attention panel)', 'ct-copy': 'page header toolbar (kept in both views)', 'ct-refresh': 'page header toolbar (kept in both views)',
    'ct-window': 'page header window select (drives the widgets in the Dashboard view)', 'ct-updated': 'page header (kept in both views)', 'ct-platform-sources': 'inside the platform_health panel',
    'ct-verdict-action': 'inside the verdict panel', 'ct-verdict-title': 'inside the verdict panel', 'monitor-alerts': 'inside the alerts panel', 'monitor-tracked-alerts': 'inside the alerts panel',
  },
  cost: {
    'account-cost': 'the page (tabs stay)', 'account-cost-overview': 'the Classic Overview wrapper (the Dashboard is the other view of this tab)',
    'account-cost-budgets': 'Budgets tab: forms stay a tab (section 7.3)', 'account-cost-department-budgets': 'Budgets tab: the department budget table and its dialog are forms and stay a tab (section 7.3)', 'department-budgets-table': 'Budgets tab (department budgets)', 'account-cost-reconciliation': 'Reconciliation tab: stays a tab', 'account-cost-settings': 'Settings tab: stays a tab',
    'action-status': 'tab forms', 'bound-line': 'budget dialog', 'budgets-table': 'Budgets tab', 'class-counts': 'Reconciliation tab', 'cost-fail-line': 'Settings tab', 'discrepancies-toggle': 'Reconciliation tab',
    'discrepancy-table': 'Reconciliation tab', 'enforce-line': 'budget dialog', 'outside-cc': 'Reconciliation tab', 'recon-cc': 'Reconciliation tab', 'recon-diff': 'Reconciliation tab',
    'recon-empty': 'Reconciliation tab', 'recon-gateway': 'Reconciliation tab', 'recon-gw': 'Reconciliation tab', 'recon-runs': 'Reconciliation tab', 'recon-truncated': 'Reconciliation tab',
    'reconcile-job': 'Reconciliation tab', 'reconcile-now': 'Reconciliation tab', 'used-bar': 'inside the by-workspace table (cost_by_workspace, the account table is reused in shared mode)',
    // Savings tab of the local hub (Compression.jsx), counted-scope view: one run / a few runs / one session. The Dashboard is the overall view.
    'comp-scoped': 'one run / session scope: Classic only by design (the dashboard is the overall view)', 'comp-open-run': 'scoped view', 'comp-scope-error': 'scoped view', 'comp-scope-session': 'scoped view',
    'comp-scope-what': 'scoped view', 'comp-runs-behind': 'scoped view', 'comp-runs-note': 'scoped view',
    'comp-reach-empty': 'inside ReachSection (reused)', 'comp-reach-steps': 'inside ReachSection (reused)', 'comp-reach-summary': 'inside ReachSection (reused)', 'comp-shadow-row': 'inside ShadowSection (reused)',
    'comp-shadow-summary': 'inside ShadowSection (reused)', 'comp-shadow-table': 'inside ShadowSection (reused)', 'comp-agents-cut': 'note of the agents list: the bar widget has its own limit',
  },
}
// REAL GAPS: Classic shows it, the curated dashboard has no widget or panel for it yet. Closing one means adding it to the Rust curated data
// (crates/cc-observe/src/widgets.rs) and the panel registry, then removing it here. Kept as an exact list so a new gap fails the test.
const KNOWN_GAPS = {
  overview: [],
  control_tower: [],
  cost: [],
}
const CLASSIC = { overview: ['pages/Overview.jsx', 'components/PipelineGraphCard.jsx'], control_tower: ['components/ds/ControlTowerView.jsx'], cost: ['pages/account/Cost.jsx', 'pages/Compression.jsx'] }

for (const key of ['overview', 'control_tower', 'cost']) {
  test(`classic_only_elements_fail_${key}: every testid of the Classic page is a widget, region or fixed panel, an exception, or a listed gap`, () => {
    const cov = covered(key)
    const uncovered = new Set()
    for (const f of CLASSIC[key]) for (const t of testidsOf(src(f))) if (!cov.has(t)) uncovered.add(t)
    const exc = new Set(Object.keys(EXCEPTIONS[key] || {}))
    const gaps = new Set(KNOWN_GAPS[key])
    const unexplained = [...uncovered].filter((t) => !exc.has(t) && !gaps.has(t)).sort()
    assert.deepEqual(unexplained, [], `Classic-only element(s) of ${key} with no widget: ${unexplained.join(', ')}`)
    assert.deepEqual([...gaps].filter((g) => !uncovered.has(g)), [], 'a listed gap is closed or gone: remove it from KNOWN_GAPS')
    assert.deepEqual([...exc].filter((e) => !uncovered.has(e)), [], 'an exception no longer exists in the Classic source: remove it from EXCEPTIONS')
  })
}

test('known gaps are what the report says they are', () => {
  assert.deepEqual(KNOWN_GAPS.cost, [], 'comp-bands, comp-dictionary and savings-story are panels of the curated Cost dashboard now')
  assert.deepEqual(KNOWN_GAPS.overview, [])
})

test('the Classic pages keep their code: no widget import in Overview.jsx, ControlTowerView.jsx (beyond the two optional props), Compression.jsx', () => {
  for (const f of ['pages/Overview.jsx', 'pages/Compression.jsx', 'components/ds/ControlTowerView.jsx']) assert.ok(!/widgets\//.test(src(f)), `${f} imports a widget module`)
  const ct = src('components/ds/ControlTowerView.jsx')
  assert.ok(ct.includes('tilesSlot ? tilesSlot(win) : <div className="grid gap-3 sm:grid-cols-2" data-testid="ct-tiles">'), 'the two Classic tiles (spend, savings) are untouched when no slot is given')
})
