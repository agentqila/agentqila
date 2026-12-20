// Render test of the Namespaces console parts: tree with search and badges, the tabs (overview, access, assets, runs,
// settings) for a manager and for someone who cannot manage, the delete guard, and the page itself (first paint).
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
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Namespaces console parts', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-nsc-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import FitPanel from ${P('pages', 'NamespaceFit.jsx')}
import { ConsoleTree, NodeHeader, OverviewTab, AccessTab, DetailsTab, AssetsTab, RunsTab, SettingsTab } from ${P('pages', 'NamespaceConsole.jsx')}
import { AdminNamespaces } from ${P('pages', 'Admin.jsx')}
import { buildTree } from ${P('ds', 'namespaceConsole.js')}
const nodes = [
  { id: 'org_default', kind: 'org', name: 'Organization', parent: null },
  { id: 'cat_default', kind: 'catalog', name: 'Default', parent: 'org_default' },
  { id: 'cat_fin', kind: 'catalog', name: 'Finance', parent: 'org_default' },
  { id: 'ns_default', kind: 'namespace', name: 'Default', parent: 'cat_default' },
  { id: 'ns_pay', kind: 'namespace', name: 'Payroll', parent: 'cat_fin' },
  { id: 'ns_tax', kind: 'namespace', name: 'Tax', parent: 'cat_fin' },
]
const info = { ns_pay: { summary: { runs: 12, assets: { agent: 2 }, month_usd: 4.5 } }, ns_tax: { summary: { runs: 0, assets: {}, month_usd: 0 } },
  ns_default: { summary: { runs: 0, assets: {}, month_usd: 0 } }, cat_fin: { summary: { runs: 12, namespaces: 2, month_usd: 4.5 } } }
const tree = buildTree(nodes, info, { ns_pay: 2 })
const noop = () => {}
const base = { query: '', onQuery: noop, selected: 'ns_pay', onSelect: noop, create: null, onCreate: noop, catalogs: nodes.filter(n => n.kind === 'catalog'), onSubmitCreate: noop, canCreate: true }
const eff = { privilege: 'manage', source: { kind: 'grant', on: 'cat_fin', granted: 'manage' } }
const payDetail = { node: nodes[4], path: [{ id: 'org_default', name: 'Organization' }, { id: 'cat_fin', name: 'Finance' }, { id: 'ns_pay', name: 'Payroll' }],
  can_manage: true, effective: eff, access: { allowed: true, reason: 'ok' }, created: { by: 'ann', at: '2026-11-01T10:00:00+00:00' },
  summary: { runs: 12, assets: { agent: 2 }, month_usd: 4.5, budget_usd: null }, assets: [{ id: 'asset_1', kind: 'agent', name: 'payer', created_by: 'ann', description: 'Pays' }], mirror: null }
const taxDetail = { ...payDetail, summary: { runs: 0, assets: {}, month_usd: 0 }, assets: [], node: nodes[5] }
const viewer = { ...payDetail, can_manage: false, effective: { privilege: 'read', source: { kind: 'grant', on: 'cat_fin', granted: 'read' } } }
const grants = [{ principal: 'bob', principal_kind: 'user', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'manage', inherited: false, granted_by: 'root' },
  { principal: 'ann', principal_kind: 'user', scope: 'cat_fin', scope_name: 'Finance', privilege: 'read', inherited: true, granted_by: 'root' }]
const assignments = [{ id: 'a1', node_id: 'cat_fin', node_name: 'Finance', principal_name: 'Cy', principal_kind: 'user', role_name: 'Auditor' }]
const pay = nodes[4], tax = nodes[5], dflt = nodes[3]
const NOW = Date.parse('2026-11-18T12:00:00Z')
const ppl = { truncated: false, error: '', list: [
  { principal: 'root', kind: 'person', name: 'root', role: 'admin', level: 'manage', source: 'Org role admin', active: true, capped: false, also: [] },
  { principal: 'ops-ann', kind: 'person', name: 'ops-ann', role: 'operator', level: 'content', source: 'Org role operator', active: true, capped: false, also: [] },
  { principal: 'bob', kind: 'person', name: 'bob', role: 'viewer', level: 'read', source: 'Org role viewer', active: true, capped: false, also: [] },
  { principal: 'old-cy', kind: 'person', name: 'old-cy', role: 'viewer', level: 'none', source: 'Account disabled', active: false, capped: false, also: [] },
  { principal: 'grp_f', kind: 'group', name: 'Finance team', role: null, level: 'read', source: 'Inherited from Finance', active: true, capped: false, also: [] }] }
const runList = [
  { run_id: '7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e', started_at: '2026-11-17T10:00:00Z', agent_name: 'payer', model: 'claude-sonnet', total_cost_usd: 0.4, input_tokens: 1000, output_tokens: 500, errors: 0, active: null },
  { run_id: '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d', started_at: '2026-11-16T09:00:00Z', model: 'claude-haiku', total_cost_usd: 0.02, input_tokens: 10, output_tokens: 5, errors: 1, active: { expires_in_s: 30 } }]
const inRouter = el => <MemoryRouter>{el}</MemoryRouter>
console.log('@@' + JSON.stringify({
  tree: renderToString(<ConsoleTree tree={tree} {...base} />),
  search: renderToString(<ConsoleTree tree={tree} {...base} query="tax" />),
  none: renderToString(<ConsoleTree tree={tree} {...base} query="zzz" />),
  createNs: renderToString(<ConsoleTree tree={tree} {...base} create="namespace" />),
  noCreate: renderToString(<ConsoleTree tree={tree} {...base} canCreate={false} />),
  overview: renderToString(<OverviewTab node={pay} detail={payDetail} grantCount={2} nameOf={id => id} />),
  overviewViewer: renderToString(<OverviewTab node={pay} detail={viewer} grantCount={2} nameOf={id => (id === 'cat_fin' ? 'Finance' : id)} />),
  access: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={assignments} pathIds={['org_default', 'cat_fin', 'ns_pay']} nameOf={id => id} canManage mode="shared" />),
  accessPeople: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage mode="local" people={ppl} onGrant={noop} onRevoke={noop} />),
  accessZero: renderToString(<AccessTab detail={payDetail} grants={[]} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage mode="local" people={ppl} onGrant={noop} onRevoke={noop} />),
  accessPeopleError: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage mode="local" people={{ list: [], truncated: false, error: 'HTTP 503' }} />),
  details: renderToString(<DetailsTab node={pay} detail={payDetail} grantCount={2} childCount={0} people={ppl} nameOf={id => id} onSelect={noop} now={NOW} />),
  detailsSystem: renderToString(<DetailsTab node={dflt} detail={{ ...taxDetail, node: dflt, created: { by: 'system', at: '2026-10-01T00:00:00+00:00' } }} grantCount={0} childCount={0} people={null} nameOf={id => id} now={NOW} />),
  detailsHistory: renderToString(<DetailsTab node={pay} detail={{ ...payDetail, last_change: { actor: 'bob', action: 'catalog_budget_set', at: '2026-11-17T09:30:00+00:00', summary: 'Set the monthly budget to $5.00' } }} grantCount={2} childCount={0} people={ppl} history={{ loading: false, error: '', list: Array.from({ length: 7 }, (_, i) => ({ at: '2026-11-1' + (7 - i) + 'T09:30:00+00:00', actor: i === 1 ? 'the system' : 'bob', action: 'catalog_budget_set', summary: 'Change ' + i, detail: {} })) }} nameOf={id => id} onSelect={noop} now={NOW} />),
  detailsNoHistory: renderToString(<DetailsTab node={pay} detail={{ ...payDetail, last_change: null }} grantCount={2} childCount={0} people={ppl} history={{ loading: false, error: '', list: [] }} nameOf={id => id} onSelect={noop} now={NOW} />),
  detailsHistoryError: renderToString(<DetailsTab node={pay} detail={payDetail} grantCount={2} childCount={0} history={{ loading: false, error: 'HTTP 503', list: [] }} nameOf={id => id} now={NOW} />),
  headerStrip: renderToString(<NodeHeader node={pay} detail={payDetail} onSelect={noop} tabs={null} people={5} now={NOW} />),
  headerNoStrip: renderToString(<NodeHeader node={pay} detail={payDetail} onSelect={noop} tabs={null} strip={false} />),
  overviewStrip: renderToString(<OverviewTab node={pay} detail={payDetail} grantCount={2} nameOf={id => id} people={5} onDetails={noop} now={NOW} />),
  accessLocal: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage mode="local" />),
  accessViewer: renderToString(<AccessTab detail={viewer} grants={[]} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage={false} mode="shared" />),
  assets: renderToString(<AssetsTab node={pay} detail={payDetail} />),
  assetsHidden: renderToString(<AssetsTab node={pay} detail={{ ...payDetail, assets: null }} />),
  accessActions: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={assignments} pathIds={['org_default', 'cat_fin', 'ns_pay']} nameOf={id => id} canManage mode="shared" onGrant={noop} onRevoke={noop} />),
  accessNote: renderToString(<AccessTab detail={payDetail} grants={grants} grantsError="" assignments={null} pathIds={[]} nameOf={id => id} canManage mode="shared" grantNote="Granting and revoking is for organization admins." />),
  runs: renderToString(inRouter(<RunsTab node={pay} detail={payDetail} canManage onAssign={noop} known={{}} />)),
  runsTable: renderToString(inRouter(<RunsTab node={pay} detail={payDetail} canManage onAssign={noop} known={{}} runs={{ list: runList, hasMore: true, next: 25, loading: false, error: '' }} onMore={noop} />)),
  runsEnd: renderToString(inRouter(<RunsTab node={pay} detail={payDetail} canManage onAssign={noop} known={{}} runs={{ list: runList, hasMore: false, next: null, loading: false, error: '' }} onMore={noop} />)),
  runsEmpty: renderToString(inRouter(<RunsTab node={tax} detail={taxDetail} canManage onAssign={noop} known={{}} runs={{ list: [], hasMore: false, next: null, loading: false, error: '' }} onMore={noop} />)),
  runsError: renderToString(inRouter(<RunsTab node={pay} detail={payDetail} canManage onAssign={noop} known={{}} runs={{ list: [], hasMore: false, next: null, loading: false, error: 'HTTP 503' }} onMore={noop} />)),
  runsViewer: renderToString(inRouter(<RunsTab node={pay} detail={viewer} canManage={false} onAssign={noop} known={{}} />)),
  runsCatalog: renderToString(inRouter(<RunsTab node={nodes[2]} detail={null} canManage onAssign={noop} known={{}} />)),
  settingsFull: renderToString(<SettingsTab node={pay} detail={payDetail} grantCount={2} childCount={0} onRename={noop} onDelete={noop} />),
  settingsEmpty: renderToString(<SettingsTab node={tax} detail={taxDetail} grantCount={0} childCount={0} onRename={noop} onDelete={noop} />),
  settingsViewer: renderToString(<SettingsTab node={tax} detail={{ ...taxDetail, can_manage: false }} grantCount={0} childCount={0} onRename={noop} onDelete={noop} />),
  settingsSystem: renderToString(<SettingsTab node={dflt} detail={{ ...taxDetail, node: dflt }} grantCount={0} childCount={0} onRename={noop} onDelete={noop} />),
  fit: renderToString(<FitPanel counts={{ catalogs: 2, namespaces: 3, assets: 5 }} selected={{ kind: 'namespace', name: 'Payroll' }} mode="local" onClose={noop} />),
  fitShared: renderToString(<FitPanel counts={{ catalogs: 2, namespaces: 3, assets: null }} selected={null} mode="shared" onClose={noop} />),
  header: renderToString(<NodeHeader node={pay} detail={payDetail} onSelect={noop} tabs={null} />),
  headerViewer: renderToString(<NodeHeader node={pay} detail={viewer} onSelect={noop} tabs={null} />),
  overviewEmpty: renderToString(<OverviewTab node={tax} detail={taxDetail} grantCount={0} nameOf={id => id} />),
  page: renderToString(<MemoryRouter><AdminNamespaces /></MemoryRouter>),
}))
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // tree: org, catalogs, namespaces, badges, search box, caption, create buttons, selected node marked
    assert.ok(h.tree.includes('Search catalogs and namespaces') && h.tree.includes('Organization') && h.tree.includes('data-testid="tree-ns_pay"'))
    assert.ok(h.tree.includes('12 runs') && h.tree.includes('1 asset') === false && h.tree.includes('2 assets') && h.tree.includes('data-testid="badge-empty"'))
    assert.ok(h.tree.includes('aria-selected="true"') && h.tree.includes('data-testid="new-catalog"') && h.tree.includes('data-testid="new-namespace"'))
    assert.ok(h.tree.includes('2 catalogs') && h.tree.includes('3 namespaces'))
    assert.ok(h.search.includes('tree-ns_tax') && !h.search.includes('tree-ns_pay') && h.search.includes('Showing'))
    assert.ok(h.none.includes('Nothing matches'))
    assert.ok(h.createNs.includes('data-testid="create-form"') && /<select[^>]*aria-label="Catalog"/.test(h.createNs) && h.createNs.includes('Finance'))
    assert.ok(h.noCreate.includes('data-testid="disabled-action"') === false && h.noCreate.includes('Needs the manage privilege') && !h.noCreate.includes('data-testid="new-catalog"'))
    // overview
    assert.ok(h.overview.includes('data-testid="overview-strip"') && h.overview.includes('Created by ann') && h.overview.includes('$4.50') && h.overview.includes('data-testid="spend-note"'))
    assert.ok(h.overview.indexOf('overview-strip') < h.overview.indexOf('ns-stats') && !h.overview.includes('data-testid="fact-'))
    assert.ok(h.overview.includes('You can manage this node.') && h.overviewViewer.includes('cannot manage this node') && h.overviewViewer.includes('Can read'))
    // access: own and inherited rows with sources, custom role, my access, caps note
    assert.ok(h.access.includes('bob') && h.access.includes('Granted here') && h.access.includes('Inherited from Payroll') === false && h.access.includes('Inherited from Finance'))
    assert.ok(h.access.includes('Auditor') && h.access.includes('Custom role Auditor') && h.access.includes('data-testid="my-access"'))
    assert.ok(h.accessLocal.includes('data-testid="roles-note"') && h.accessLocal.includes('only in shared mode'))
    assert.ok(h.accessViewer.includes('data-testid="access-gate"') && !h.accessViewer.includes('data-testid="access-table"') && h.accessViewer.includes('Can read'))
    // assets and runs
    assert.ok(h.assets.includes('payer') && h.assets.includes('agent') && h.assets.includes('ann'))
    assert.ok(h.assetsHidden.includes('not visible to you'))
    assert.ok(h.runs.includes('12 runs in this namespace') && h.runs.includes('Move runs into Payroll') && h.runs.includes('Move runs here') && !h.runs.includes('data-testid="disabled-action"'))
    assert.ok(h.runsViewer.includes('Needs the manage privilege') && /<textarea[^>]*disabled/.test(h.runsViewer))
    assert.ok(h.runsCatalog.includes('Runs belong to namespaces'))
    // access: one table; Grant and Revoke only when the page hands the actions over, and only on grants set here
    assert.ok(!h.access.includes('data-testid="grant-open"') && !h.access.includes('data-testid="revoke-open"') && !h.access.includes('explorer-permissions'))
    assert.ok(h.accessActions.includes('data-testid="grant-open"') && (h.accessActions.match(/data-testid="revoke-open"/g) || []).length === 1)
    assert.ok(h.accessActions.includes('Where it comes from') && h.accessActions.includes('data-testid="cap-note"') && h.accessActions.includes('Auditor'))
    assert.ok(h.accessNote.includes('data-testid="grant-note"') && h.accessNote.includes('organization admins') && !h.accessNote.includes('grant-open'))
    // runs: the table links each run, shows status, agent and model, cost, tokens, and pages with Load more
    assert.ok(h.runsTable.includes('data-testid="runs-table"') && (h.runsTable.match(/data-testid="run-row"/g) || []).length === 2)
    assert.ok(h.runsTable.includes('href="/runs/7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e"') && h.runsTable.includes('>7d1e2f3a<') && h.runsTable.includes('payer · claude-sonnet'))
    assert.ok(h.runsTable.includes('$0.40') && h.runsTable.includes('1.5k') && h.runsTable.includes('Active') && h.runsTable.includes('Ended') && h.runsTable.includes('data-testid="runs-more"'))
    assert.ok(h.runsTable.includes('Move runs here') && h.runsTable.indexOf('runs-table') < h.runsTable.indexOf('assign-runs'))
    assert.ok(!h.runsEnd.includes('data-testid="runs-more"') && h.runsEnd.includes('2 runs listed'))
    assert.ok(h.runsEmpty.includes('data-testid="runs-empty"') && h.runsEmpty.includes('No runs are assigned to Tax yet') && !h.runsEmpty.includes('runs-table'))
    assert.ok(h.runsError.includes('Runs not loaded: HTTP 503'))
    // settings: delete blocked with the reason, offered when empty, disabled for viewers and built-ins
    assert.ok(h.settingsFull.includes('Not empty: it holds 12 runs, 2 assets, 2 grants') && h.settingsFull.includes('data-testid="delete-blocked"') && !h.settingsFull.includes('Type the name to confirm'))
    assert.ok(h.settingsEmpty.includes('Type the name to confirm') && h.settingsEmpty.includes('data-testid="delete-wait"') && h.settingsEmpty.includes('Type the exact name first'))
    assert.ok(h.settingsViewer.includes('Needs the manage privilege') && h.settingsViewer.includes('data-testid="delete-blocked"') && /<input[^>]*aria-label="New name"[^>]*disabled/.test(h.settingsViewer))
    assert.ok(h.settingsSystem.includes('built-in node'))
    // the page: heading, tree and detail panes, nothing selected yet
    assert.ok(h.page.includes('data-testid="admin-namespaces"') && h.page.includes('data-testid="ns-tree"') && h.page.includes('data-testid="nothing-selected"'))
    // the header says Collection (the shared term), with its one-line meaning, and the How this fits button
    assert.ok(h.page.includes('Catalogs hold namespaces') && h.page.includes('a set of namespaces and their assets') && h.page.includes('data-testid="fit-toggle"'))
    assert.ok(!h.page.includes('data-testid="fit-panel"') && h.fit.includes('data-testid="fit-diagram"') && h.fit.includes('Membership is not access') && h.fit.includes('data-testid="fit-here"'))
    assert.ok(h.fit.includes('Local mode: one organization and one workspace (ws_default)') && !h.fitShared.includes('Local mode:') && h.fit.includes('Catalog'))
    // the tree: icons, a toolbar above the tree, the kinds select, the shared tree rows
    assert.ok(h.tree.indexOf('data-testid="new-catalog"') < h.tree.indexOf('role="tree"') && h.tree.includes('data-testid="tree-kinds"') && h.tree.includes('data-testid="tree-guide"'))
    assert.ok(h.header.includes('MANAGE') && h.header.includes('Organization') && h.header.includes('data-testid="chip-created"') && h.header.includes('Created by ann') && h.header.includes('ns_pay') && h.headerViewer.includes('READ-ONLY'))
    // people with access: every principal with the level and source, merged with the grants; Revoke only on grants set here
    assert.ok(h.accessPeople.includes('People with access') && (h.accessPeople.match(/data-testid="people-row"/g) || []).length === 6)
    assert.ok(h.accessPeople.includes('Org role admin') && h.accessPeople.includes('Org role operator') && h.accessPeople.includes('Account disabled') && h.accessPeople.includes('Disabled'))
    assert.ok(h.accessPeople.includes('Finance team') && h.accessPeople.includes('Group') && h.accessPeople.includes('Inherited from Finance') && h.accessPeople.includes('Granted here: Manage'))
    assert.ok((h.accessPeople.match(/data-testid="revoke-open"/g) || []).length === 1 && h.accessPeople.includes('data-testid="grant-open"'))
    assert.ok(/<input[^>]*type="search"[^>]*aria-label="Search people"|aria-label="Search people"/.test(h.accessPeople) && /<select[^>]*aria-label="Level"/.test(h.accessPeople) && h.accessPeople.includes('No access'))
    assert.ok(!h.accessPeople.includes('data-testid="no-grants-line"') && h.accessPeople.includes('data-testid="people-caption"'))
    assert.ok(h.accessZero.includes('No explicit grants yet. People below reach this namespace through their organization role.') && h.accessZero.includes('Org role operator') && !h.accessZero.includes('data-testid="revoke-open"'))
    assert.ok(h.accessPeopleError.includes('People not loaded (HTTP 503); showing the explicit grants only.') && h.accessPeopleError.includes('bob'))
    // details tab: name, id with a copy button, kind, collection link, path, created by and at, counts, spend; nothing about a last change
    assert.ok(h.details.includes('data-testid="tab-details"') && h.details.includes('Organization / Finance / Payroll') && h.details.includes('data-testid="copy-id"') && h.details.includes('ns_pay'))
    assert.ok(h.details.includes('ann') && h.details.includes('2026-11-01 10:00 UTC') && h.details.includes('(2 weeks ago)') === false && h.details.includes('Namespace') && h.details.includes('>Finance<'))
    assert.ok(h.details.includes('data-testid="fact-people"') && h.details.includes('$4.50 of') === false && h.details.includes('$4.50') && h.details.includes('Explicit grants') && !h.details.includes('Last changed'))
    // history: last changed row, the first five changes with who / what / when, then Show more; honest when empty
    assert.ok(h.detailsHistory.includes('data-testid="fact-changed"') && h.detailsHistory.includes('Last changed') && h.detailsHistory.includes('bob'))
    assert.equal((h.detailsHistory.match(/data-testid="history-row"/g) || []).length, 5)
    assert.ok(h.detailsHistory.includes('Recent changes') && h.detailsHistory.includes('Change 0') && !h.detailsHistory.includes('Change 5'))
    assert.ok(h.detailsHistory.includes('data-testid="history-more"') && h.detailsHistory.includes('Show more (2)') && h.detailsHistory.includes('the system'))
    assert.ok(h.detailsNoHistory.includes('data-testid="history-empty"') && h.detailsNoHistory.includes('No changes recorded since auditing began'))
    assert.ok(!h.detailsNoHistory.includes('history-more') && h.detailsNoHistory.includes('data-testid="fact-changed"'))
    assert.ok(h.detailsHistoryError.includes('Changes not loaded: HTTP 503') && !h.details.includes('recent-changes'))
    assert.ok(h.detailsSystem.includes('the system at setup') && h.detailsSystem.includes('Yes, the built-in default'))
    // the header strip (not on Overview, which opens with its own strip)
    assert.ok(h.headerStrip.includes('data-testid="header-strip"') && h.headerStrip.includes('5 people with access') && h.headerStrip.includes('In Finance') && h.headerStrip.includes('12 runs'))
    assert.ok(!h.headerNoStrip.includes('data-testid="header-strip"') && h.overviewStrip.includes('5 people with access') && h.overviewStrip.includes('data-testid="strip-more"'))
    assert.ok(h.overviewEmpty.includes('No assets yet. Assets appear when a connector or run registers them.') && h.overviewEmpty.includes('data-testid="stat-grants"'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
