// Per-tab mount test: the static ledger harvest over-approximates (it counts a hub's sources whatever tab is open), so this
// renders each tab of the merged pages (react-dom/server over an esbuild bundle, like the app) and asserts the tab shows its
// OWN page, that the quality harness exists once, and that the A/B Compare sections are in both Quality tabs.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))

const MARKS = {
  '/incidents': { has: ['incident-list'], not: ['anomalies-page', 'rogue-page'] },
  '/incidents/feed': { has: ['anomalies-page'], not: ['incident-list', 'rogue-page'] },
  '/incidents/agent': { has: ['rogue-page'], not: ['incident-list', 'anomalies-page'] },
  '/debug': { has: ['debug-page'], not: ['debug-setup-page', 'Add Breakpoint Condition'] },
  '/debug/setup': { has: ['debug-setup-page'], not: ['debug-page', 'Add Breakpoint Condition'] },
  '/debug/step': { has: ['Add Breakpoint Condition'], not: ['debug-page', 'debug-setup-page'] },
  // the bare /quality opens the observed Dashboard (first tab, plan 2026-11-12); the Evaluation front door is /offline-eval (its own page, 2026-11-27)
  '/quality': { has: ['qdash-loading', 'quality-headline', 'pagetab-body-dashboard', 'pagetabs-group-Observed', 'eval-mode-note', 'eval-production'], not: ['pagetabs-group-Evaluate (offline)', 'pagetab-overview', 'pagetab-setups', 'pagetab-datasets', 'eval-front-door-loading', 'quality-honesty-tip', 'quality-harness', 'eval-datasets', 'eval-compare', 'eval-calibration'] },
  '/quality/dashboard': { has: ['qdash-loading', 'pagetab-body-dashboard'], not: ['eval-front-door-loading', 'quality-harness'] },
  '/quality/checks': { has: ['quality-honesty-tip'], not: ['eval-mode-note', 'quality-harness'] },
  '/quality/reliability': { has: ['re:<h[12][^>]*>Reliability<'], not: ['eval-mode-note', 'quality-harness'] },
  // Offline evaluation: its own page; the Evaluation front door is the default, and the tab strip is the six offline tabs
  '/offline-eval': { has: ['offline-eval-hub', 'offline-eval-headline', 'eval-front-door-loading', 'pagetab-body-overview', 'pagetab-probes', 'pagetab-datasets', 'pagetab-review', 'pagetab-setups', 'pagetab-runs', 're:data-testid="pagetab-overview"[^>]*>Evaluation<'], not: ['pagetab-dashboard', 'pagetab-checks', 'pagetab-reliability', 'pagetabs-group-', 'eval-mode-note', 'quality-honesty-tip', 'quality-harness', 'eval-production', 'eval-datasets', 'eval-compare', 'eval-calibration'] },
  '/offline-eval/overview': { has: ['eval-front-door-loading'], not: ['eval-mode-note', 'quality-honesty-tip', 'quality-harness', 'eval-production', 'eval-datasets', 'eval-compare', 'eval-calibration'] },
  '/offline-eval/setups': { has: ['quality-harness', 'setups-per-source', 'Loading A/B comparison data', 'setups-to-runs'], not: ['eval-mode-note'] },
  '/offline-eval/runs': { has: ['Loading A/B comparison data', 'runs-harness-note', 'runs-to-setups'], not: ['quality-harness', 'setups-per-source'] },
  '/offline-eval/datasets': { has: ['Dataset Management'], not: ['quality-harness', 'eval-mode-note'] },
  '/guard': { has: ['guard-howto', 'safety-same-data', 'guard-graphs', 'gv-health', 'gv-firings', 'gv-loops'], not: ['alerts-page', 'tool-decisions-page', 'attachments-page', 'guard-graph-secrets', 'guard-graph-tools'] },
  // (the Security tab shows its loading state first, so its findings graph is covered by guardChartsRender.test.js, not here)
  '/guard/security': { has: ['re:<h[12][^>]*>Security<', 'safety-same-data'], not: ['guard-howto', 'alerts-page', 'guard-graphs', 'guard-graph-tools'] },
  '/guard/alerts': { has: ['alerts-page'], not: ['guard-howto', 'tool-decisions-page', 'guard-graphs'] },
  '/guard/tools': { has: ['tool-decisions-page', 'guard-graph-tools', 'gv-tools', 'gv-toolsBy'], not: ['guard-howto', 'alerts-page', 'guard-graphs', 'guard-graph-secrets'] },
  '/guard/approvals': { has: ['approvals-page'], not: ['guard-howto', 'alerts-page'] },
  '/guard/attachments': { has: ['attachments-page'], not: ['guard-howto', 'tool-decisions-page'] },
  '/settings/audit': { has: ['change-log', 'audit-same-data', 'settings-tabs'], not: ['scope-bar'], localOnly: true },
  '/settings/audit/changes': { has: ['change-log'], not: ['scope-bar'] },
  '/settings/audit/admin': { has: ['change-log'], not: ['admin-refused'] }, // omitted for a non-admin: the default tab opens
  '/connect': { has: ['connect-page'], not: ['sources-panel', 'Prompt Playground'] },
  '/connect/sources': { has: ['sources-panel'], not: ['connect-page', 'Prompt Playground'] },
  '/connect/playground': { has: ['Prompt Playground'], not: ['connect-page', 'sources-panel'] },
  '/connect/routing': { has: ['routing-panel', 'routing-howto'], not: ['connect-page', 'sources-panel', 'Prompt Playground'] },
  // Settings: the sources panel moved out; General says so and links to it. Dictionary and Audit sit under the Settings strip
  // (not shown in a workspace, whose Settings has its own tabs)
  '/settings': { has: ['sources-moved-link', 'settings-tabs'], not: ['sources-panel'], localOnly: true },
  '/settings/dictionary': { has: ['settings-dictionary', 'settings-tabs', 're:Compression Dictionary'], not: ['change-log'], localOnly: true },
  '/w/ws1/settings/dictionary': { has: ['settings-dictionary', 're:Compression Dictionary'], not: ['settings-tabs'] },
  '/w/ws1/settings/audit': { has: ['change-log'], not: ['settings-tabs'] },
  '/runs': { has: ['runs-path-filter'], not: ['runs-slot-chips', 'heat-topology-link', 'topology-overall-link', 'lineage-pick', 'runs-explore'] },
  '/runs/heatmap': { has: ['heat-topology-link'], not: ['runs-path-filter', 'topology-overall-link', 'lineage-pick'] },
  '/runs/topology': { has: ['topology-overall-link', 'run-search'], not: ['runs-path-filter', 'heat-topology-link', 'lineage-pick'] },
  '/runs/lineage': { has: ['lineage-pick'], not: ['runs-path-filter', 'topology-overall-link', 'heat-topology-link'] },
  '/runs/traces': { has: ['pagetab-body-traces', 'pagetab-explore', 're:Traces'], not: ['runs-path-filter', 'lineage-pick', 'runs-explore'] },
  // Compare: two pickers and the choose-two note; the address (?a=&b=) holds both runs and is read by the page
  '/runs/compare': { has: ['runs-compare', 'compare-picker-a', 'compare-picker-b', 'compare-select-a', 'compare-search-b', 'compare-choose'], not: ['runs-path-filter', 'lineage-pick', 'runs-explore'] },
  '/runs/compare?a=11111111-1111-4111-8111-111111111111': { has: ['runs-compare', 'compare-choose', 'One more.', 'Open run A'], not: ['compare-facts'] },
  '/runs/explore': { has: ['runs-explore', 'runs-explore-traces', 'runs-explore-trace', 'runs-explore-agents', 'runs-explore-context', 'runs-explore-open-traces', 'runs-explore-choose-context', 'runs-explore-classic', '/classic/agent-run', '/classic/handoffs', '/classic/trace', '/classic/context-analytics', 'still work, and the earlier pages stay at /classic/*', 're:What fills the context window', 'pagetab-traces'],
    not: ['runs-path-filter', 'lineage-pick', 'runs-other-views', 'runs-other-classic-trace'] },
  // the run page: the Views strip (links to the run's own tabs, the open one marked), the classic version of the open view
  // under a workspace the links keep the prefix
  '/runs/other': { has: [], not: ['runs-explore', 'runs-path-filter'] },   // a redirect only (Navigate renders nothing here); its target is tested in runViewStrip.test.js otherViewsTarget
  '/w/ws1/runs/explore': { has: ['runs-explore', 'href="/w/ws1/runs/traces"', 'href="/w/ws1/classic/trace"', 'href="/w/ws1/runs"'], not: ['runs-path-filter'] },
  '/w/ws1/runs/traces': { has: ['pagetab-body-traces', 'pagetab-explore'], not: ['runs-path-filter'] },
  '/runs/11111111-1111-4111-8111-111111111111': { has: ['aria-label="Sections of this run"'], not: ['run-views', 'run-view-classic', 'runs-path-filter'] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=trace': { has: ['run-view-classic', 'Classic Execution Trace', '/classic/trace'], not: [] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=context': { has: ['Classic Context analytics', '/classic/context-analytics?run=11111111-1111-4111-8111-111111111111'], not: ['Classic Execution Trace'] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=agents': { has: ['Classic Agent runs', 'Classic Handoffs', '/classic/handoffs', 'Lists sessions, not this run'], not: ['Classic Context analytics'] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=timeline': { has: [], not: ['run-views', 'run-view-classic'] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=turns&view=events': { has: [], not: ['run-views', 'run-view-classic'] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=trace&view=spans': { has: [], not: [] },
  '/runs/11111111-1111-4111-8111-111111111111?tab=topology': { has: [], not: ['Classic Agent runs', 'Classic Handoffs'] },
  '/': { has: ['overview-trends', 'running-now-section', 'Checking what is running'], not: ['insights-page'] },
  '/#suggestions': { has: ['insights-page', 'suggestions-why'], not: ['overview-trends'] },
  // the local sidebar: current shape, the legacy arrays (rollback) and a limited principal's disabled rows
  'sidebar|current': { has: ['aria-label="Main"', 'nav-overview', 'nav-cost', 'nav-guard', 'nav-quality', 'nav-incidents', 'nav-connect', 'data-testid="nav-debug"', 'href="/debug/setup"', 'nav-settings'], not: ['Governance', 'Anomalies', 'Compression', 'nav-debug-setup'] },
  'sidebar|legacy': { has: ['Monitoring', 'Governance', 'Tools', 'Anomalies', 'Compression', 'Change log'], not: ['Cost and savings', 'nav-cost"'] },
  'sidebar|limited': { has: ['role="link"', 'aria-disabled="true"', 'tabindex="0"', 'aria-describedby="nav-why--cost"', 'id="nav-why--cost"', 'Organization-wide view: ask an admin', 'nav-runs', 'nav-guard', 'data-testid="nav-debug"'], not: [] },
  // the shared workspace sidebar: 8 page links, the Workspace group collapsed unless the open page is one of its items
  'nav|/w/ws1/cost': { has: ['href="/w/ws1/guard"', 'href="/w/ws1/settings"', 'nav-group-toggle', 'aria-expanded="true"', 'href="/w/ws1/context-catalog"'], not: ['href="/w/ws1/anomalies"', 'href="/w/ws1/compression"'] },
  'nav|/w/ws1/context-catalog': { has: ['aria-expanded="true"', 'href="/w/ws1/context-catalog"'], not: [] },
  // no catalog context yet (mode unknown): the headline waits and fetches nothing org-wide
  '/cost': { has: ['Compression &amp; efficiency', 'Reading what compression saved'], not: ['Budget Monitor', 'delegation-summary'] },
  '/cost/savings': { has: ['Compression &amp; efficiency'], not: ['Budget Monitor', 'delegation-summary'] },
  '/cost/limits': { has: ['Budget Monitor'], not: ['Compression &amp; efficiency', 'delegation-summary'] },
  '/cost/agents': { has: ['delegation-summary', 'prompt-effect'], not: ['Budget Monitor', 'Compression &amp; efficiency'] },
  '/cost/models': { has: ['models-wait', 'pagetab-body-models'], not: ['Budget Monitor', 'Compression &amp; efficiency', 'delegation-summary'] },
  '/cost/combined': { has: ['pagetab-body-combined'], not: ['Budget Monitor', 'Compression &amp; efficiency', 'delegation-summary'] },
  // a shared-mode principal without an org-wide read gets the reason instead of org-wide headline figures
  'limited|/cost': { has: ['Organization-wide figures need an org-wide read'], not: ['Compression took'] },
  'limited|/incidents': { has: ['Organization-wide figures need an org-wide read'], not: [] },
  'limited|/guard': { has: ['Organization-wide figures need an org-wide read'], not: [] },
  // the eval sections read one workspace: outside a workspace in shared mode they say so (release-4 review)
  'orgwide|/quality': { has: ['eval-ws-note', 'eval-production'], not: [] },
  'orgwide|/offline-eval/datasets': { has: ['eval-ws-note', 'eval-datasets'], not: [] },
  'orgwide|/w/ws1/quality': { has: ['eval-production'], not: ['eval-ws-note'] },
  // an admin sees the Admin audit tab and the link to it; everyone else gets neither
  '/settings/audit/compliance': { has: ['scope-bar', 'audit-same-data'], not: ['change-log', 're:Open the same data as (<!-- -->)?Admin audit'] },
  'admin|/settings/audit/compliance': { has: ['scope-bar', 're:Open the same data as (<!-- -->)?Admin audit', 'pagetab-admin'], not: ['change-log'] },
  'admin|/settings/audit/admin': { has: ['pagetab-body-admin', 'pagetab-admin'], not: ['change-log'] },
}
// every hub also under a workspace prefix (/w/ws1/...): the same tabs, with the same bodies
for (const [k, m] of Object.entries({ ...MARKS })) {
  if (k.startsWith('admin|') || k.startsWith('orgwide|') || k.startsWith('sidebar|') || k.startsWith('nav|') || k.startsWith('limited|') || k.startsWith('/w/') || m.localOnly) continue
  MARKS[k === '/' ? '/w/ws1' : k.startsWith('/#') ? `/w/ws1${k.slice(1)}` : `/w/ws1${k}`] = m
}

test('each tab of Incidents, Debug and Quality renders its own page; the harness exists once; the A/B sections are in both Compare tabs', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-hub-'))
  try {
    const imp = (n) => `import ${n} from ${JSON.stringify(join(DASH, 'src', 'pages', 'hubs', `${n}.jsx`).split(String.fromCharCode(92)).join('/'))}`
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
${imp('IncidentsHub')}
${imp('DebugHub')}
${imp('QualityHub')}
${imp('OfflineEvalHub')}
${imp('SafetyHub')}
${imp('AuditHub')}
${imp('CostHub')}
${imp('OverviewHub')}
${imp('RunsHub')}
${imp('ConnectHub')}
import Sidebar from ${JSON.stringify(join(DASH, 'src', 'components', 'Sidebar.jsx').split(String.fromCharCode(92)).join('/'))}
import { NAV_LEGACY } from ${JSON.stringify(join(DASH, 'src', 'shell.js').split(String.fromCharCode(92)).join('/'))}
import AppShell from ${JSON.stringify(join(DASH, 'src', 'components', 'AppShell.jsx').split(String.fromCharCode(92)).join('/'))}
import { workspaceNav } from ${JSON.stringify(join(DASH, 'src', 'shell.js').split(String.fromCharCode(92)).join('/'))}
${imp('SettingsDictionary')}
import Settings from ${JSON.stringify(join(DASH, 'src', 'pages', 'Settings.jsx').split(String.fromCharCode(92)).join('/'))}
import RunPage from ${JSON.stringify(join(DASH, 'src', 'pages', 'RunPage.jsx').split(String.fromCharCode(92)).join('/'))}
import { useStore } from ${JSON.stringify(join(DASH, 'src', 'store.js').split(String.fromCharCode(92)).join('/'))}
const hubs = { incidents: <IncidentsHub />, debug: <DebugHub />, quality: <QualityHub />, 'offline-eval': <OfflineEvalHub />, guard: <SafetyHub />, settings: <AuditHub />, cost: <CostHub />, overview: <OverviewHub />, runs: <RunsHub />, connect: <ConnectHub />, settingsDictionary: <SettingsDictionary />, settingsGeneral: <Settings /> }
const out = {}
for (const p of JSON.parse(process.argv[2])) {
  if (p.startsWith('sidebar|')) {
    // the local sidebar: current, the legacy arrays injected (the rollback shape), and for a limited principal (disabled rows)
    const kind = p.slice(8)
    Object.assign(useStore.getInitialState(), kind === 'limited' ? { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'shared', org_wide: false } } : { user: { role: 'admin' }, catalogContext: { role: 'admin', mode: 'local' } })
    out[p] = renderToString(<MemoryRouter initialEntries={['/runs']}><Sidebar navSource={kind === 'legacy' ? NAV_LEGACY : undefined} /></MemoryRouter>)
    continue
  }
  if (p.startsWith('nav|')) {
    const at = p.slice(4)
    out[p] = renderToString(<MemoryRouter initialEntries={[at]}><AppShell area="workspace" areas={[]} nav={workspaceNav('ws1')} topBar={null}>x</AppShell></MemoryRouter>)
    continue
  }
  const admin = p.startsWith('admin|')
  const limited = p.startsWith('limited|')
  const orgwide = p.startsWith('orgwide|')
  const path = admin ? p.slice(6) : limited || orgwide ? p.slice(8) : p
  const seg = path.split('#')[0].split('/').filter(Boolean)
  const rest = seg[0] === 'w' ? seg.slice(2) : seg
  let hub = rest[0] || 'overview'
  if (hub === 'runs' && /^[0-9a-f]{8}-/.test(rest[1] || '')) hub = 'runPage'
  if (hub === 'settings' && rest[1] === 'dictionary') hub = 'settingsDictionary'
  else if (hub === 'settings' && !rest[1]) hub = 'settingsGeneral'
  // react-dom/server reads the store's INITIAL state, so the role is set on that object (a setState would not be seen)
  Object.assign(useStore.getInitialState(), admin ? { user: { role: 'admin' }, catalogContext: { role: 'admin', mode: 'local' } } : orgwide ? { user: { role: 'admin' }, catalogContext: { role: 'admin', mode: 'shared', org_wide: true } } : limited ? { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'shared', org_wide: false } } : { user: null, catalogContext: null })
  out[p] = renderToString(<MemoryRouter initialEntries={[path]}><Routes>{hub === 'runPage' ? [<Route key="a" path="/runs/:runId" element={<RunPage />} />, <Route key="b" path="/w/:ws/runs/:runId" element={<RunPage />} />] : <Route path="*" element={hubs[hub]} />}</Routes></MemoryRouter>)
}
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs'), JSON.stringify(Object.keys(MARKS))], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    for (const [p, m] of Object.entries(MARKS)) {
      const found = (x) => (x.startsWith('re:') ? new RegExp(x.slice(3)).test(html[p]) : html[p].includes(x))
      for (const x of m.has) assert.ok(found(x), `${p} should show ${x}`)
      for (const x of m.not) assert.ok(!found(x), `${p} should not show ${x}`)
    }
    assert.equal((html['/offline-eval/setups'].match(/data-testid="quality-harness"/g) || []).length, 1)
    // outcome evaluation sections (docs/eval.md "Dashboard mount points"): each mounts once, in its tab only, beside the
    // old section, and no testid of a quality tab is duplicated
    const EVAL = { '/quality': 'eval-production', '/quality/checks': 'eval-calibration', '/offline-eval/setups': 'eval-compare', '/offline-eval/datasets': 'eval-datasets' }
    const OLD = { '/quality': 'eval-mode-note', '/quality/checks': 'quality-honesty-tip', '/offline-eval/setups': 'quality-harness', '/offline-eval/datasets': 'Dataset Management' }
    const count = (h, id) => (h.match(new RegExp(`data-testid="${id}"`, 'g')) || []).length
    for (const pre of ['', '/w/ws1']) {
      for (const [tab, id] of Object.entries(EVAL)) {
        const h = html[pre + tab]
        assert.equal(count(h, id), 1, `${pre + tab} mounts ${id} once`)
        assert.ok(h.includes(OLD[tab]), `${pre + tab} still mounts its old section`)
        for (const [other, oid] of Object.entries(EVAL)) if (other !== tab) assert.equal(count(h, oid), 0, `${pre + tab} does not mount ${oid}`)
        const ids = [...h.matchAll(/data-testid="([^"]+)"/g)].map((m) => m[1])
        const dup = ids.filter((x, i) => ids.indexOf(x) !== i && x.startsWith('eval-'))
        assert.deepEqual(dup, [], `${pre + tab} has no duplicate eval testid`)
      }
    }
    assert.ok(html['/quality'].includes('Filter judged quality by client'), 'Results passes the hub ClientFilter chips to EvalProduction')
    for (const p of ['/quality', '/w/ws1/quality', '/quality/checks', '/w/ws1/offline-eval/datasets']) assert.equal(count(html[p], 'eval-ws-note'), 0, `${p}: local or in-workspace view needs no workspace note`)
    assert.equal(count(html['orgwide|/quality'], 'eval-ws-note'), 1)
    // tab bar semantics: each tab names its panel, the panel its tab, one tab is in the tab order
    const h = html['/incidents/feed']
    assert.ok(h.includes('aria-controls="incidents-hub-panel"') && h.includes('id="incidents-hub-panel"') && h.includes('aria-labelledby="incidents-hub-tab-feed"'))
    assert.equal((h.match(/role="tab"[^>]*tabindex="0"|tabindex="0"[^>]*role="tab"/g) || []).length, 1)
    assert.ok(!h.includes('role="status"') || !/data-testid="incidents-headline"[^>]*role="status"/.test(h), 'the static headline is not a live region')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
