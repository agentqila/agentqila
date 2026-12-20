import test from 'node:test'
import assert from 'node:assert/strict'
import {
  accessGate, accessRows, assetRows, buildTree, confirmMatches, createError, deleteBlock, deleteFailure, filterTree, heldCounts,
  heldLine, manageLine, peopleRows, filterPeople, PEOPLE_LEVELS, peopleEmptyLine, peopleCaption, whenAbs, whenRel, createdBy, detailsFacts, headerStrip, historyRows, HISTORY_SHOWN, HISTORY_NONE, mergeRuns, myAccessLine, nodeBadges, overviewFacts, renameError, runRows, runsEmptyLine, runsPath, treeCaption,
} from './namespaceConsole.js'

const nodes = [
  { id: 'org_default', kind: 'org', name: 'Organization', parent: null },
  { id: 'cat_default', kind: 'catalog', name: 'Default', parent: 'org_default' },
  { id: 'cat_fin', kind: 'catalog', name: 'Finance', parent: 'org_default' },
  { id: 'cat_ops', kind: 'catalog', name: 'Ops', parent: 'org_default' },
  { id: 'ns_default', kind: 'namespace', name: 'Default', parent: 'cat_default' },
  { id: 'ns_pay', kind: 'namespace', name: 'Payroll', parent: 'cat_fin' },
  { id: 'ns_tax', kind: 'namespace', name: 'Tax', parent: 'cat_fin' },
]
const info = {
  ns_default: { summary: { runs: 0, assets: {}, month_usd: 0 } },
  ns_pay: { summary: { runs: 12, assets: { agent: 2, tool: 1 }, month_usd: 4.5 } },
  ns_tax: { summary: { runs: 0, assets: {}, month_usd: 0 } },
  cat_default: { summary: { namespaces: 1, runs: 0, month_usd: 0 } },
  cat_fin: { summary: { namespaces: 2, runs: 12, month_usd: 4.5 } },
  cat_ops: { summary: { namespaces: 0, runs: 0, month_usd: 0 } },
}

test('tree: organization > catalogs > namespaces with badges', () => {
  const t = buildTree(nodes, info, { ns_pay: 2, cat_fin: 1 })
  assert.equal(t.org.id, 'org_default')
  assert.deepEqual(t.catalogs.map(c => c.id), ['cat_default', 'cat_fin', 'cat_ops'])
  const pay = t.catalogs[1].children[0]
  assert.deepEqual(pay.badges.map(b => b.text), ['12 runs', '3 assets', '2 grants'])
  assert.deepEqual(t.catalogs[1].children[1].badges.map(b => b.text), ['empty'])
  assert.deepEqual(t.catalogs[0].badges.map(b => b.text), ['Default', '1 namespace'])
  assert.deepEqual(t.catalogs[2].badges.map(b => b.text), ['empty'])
  assert.deepEqual(t.catalogs[1].badges.map(b => b.text), ['12 runs', '2 namespaces', '1 grant'])
})

test('badges: no answer yet shows nothing but Default; a mirror says Mirror', () => {
  assert.deepEqual(nodeBadges(nodes[5], undefined, 0, nodes), [])
  assert.deepEqual(nodeBadges(nodes[4], undefined, 0, nodes).map(b => b.text), ['Default'])
  assert.deepEqual(nodeBadges(nodes[5], { summary: { runs: 1, assets: {} }, mirror: { x: 1 } }, 0, nodes).map(b => b.text), ['Mirror', '1 run'])
})

test('search keeps matching catalogs whole and matching namespaces under their catalog', () => {
  const t = buildTree(nodes, info, {})
  assert.equal(filterTree(t, '').catalogs.length, 3)
  const f = filterTree(t, 'finance')
  assert.deepEqual(f.catalogs.map(c => [c.id, c.children.length]), [['cat_fin', 2]])
  const g = filterTree(t, 'PAY')
  assert.deepEqual(g.catalogs.map(c => [c.id, c.children.map(k => k.id)]), [['cat_fin', ['ns_pay']]])
  assert.equal(filterTree(t, 'ns_tax').catalogs[0].children[0].id, 'ns_tax')
  assert.equal(filterTree(t, 'zzz').catalogs.length, 0)
  assert.equal(treeCaption(t, ''), '3 catalogs · 3 namespaces')
  assert.equal(treeCaption(filterTree(t, 'zzz'), 'zzz'), 'Nothing matches')
})

test('delete guard: manage first, then built-in, mirror, then what it holds', () => {
  const none = { runs: 0, assets: 0, grants: 0, namespaces: 0 }
  const ns = { id: 'ns_x', kind: 'namespace', name: 'X' }
  assert.match(deleteBlock(ns, { canManage: false, held: none }), /manage privilege/)
  assert.match(deleteBlock({ id: 'ns_unassigned', kind: 'namespace', name: 'Unassigned' }, { canManage: true, held: none }), /built-in/)
  assert.match(deleteBlock({ id: 'cat_legacy', kind: 'catalog', name: 'Legacy' }, { canManage: true, held: none }), /built-in/)
  assert.match(deleteBlock(ns, { canManage: true, held: none, mirror: { a: 1 } }), /connector/)
  assert.equal(deleteBlock(ns, { canManage: true, held: { ...none, runs: 2, grants: 1 } }), 'Not empty: it holds 2 runs, 1 grant. Move or remove them first')
  assert.equal(deleteBlock(ns, { canManage: true, held: none }), '')
})

test('held counts come from the node answer and the tree', () => {
  const d = { summary: { runs: 3, assets: { agent: 1, tool: 2 } } }
  assert.deepEqual(heldCounts({ kind: 'namespace' }, d, 2), { runs: 3, assets: 3, grants: 2, namespaces: 0 })
  assert.deepEqual(heldCounts({ kind: 'catalog' }, { summary: { runs: 9 } }, 0, 2), { runs: 0, assets: 0, grants: 0, namespaces: 2 })
  assert.equal(heldLine({ runs: 0, assets: 0, grants: 0, namespaces: 0 }), '')
})

test('confirm and form checks', () => {
  assert.ok(confirmMatches({ name: 'Tax' }, 'Tax'))
  assert.ok(!confirmMatches({ name: 'Tax' }, 'tax'))
  assert.ok(!confirmMatches({ name: 'Tax' }, ''))
  assert.equal(createError('catalog', '  ', ''), 'Give it a name')
  assert.equal(createError('namespace', 'A', ''), 'Choose the catalog it goes in')
  assert.equal(createError('namespace', 'A', 'cat_x'), '')
  assert.equal(createError('catalog', 'x'.repeat(129)), 'A name is at most 128 characters')
  assert.equal(renameError({ name: 'A' }, ' A '), 'That is already its name')
  assert.equal(renameError({ name: 'A' }, 'B'), '')
})

test('delete failures explain the server answer', () => {
  assert.equal(deleteFailure(409, { error: 'not_empty', counts: { runs: 3, assets: 1, grants: 0, child_namespaces: 0, bindings: 1 } }),
    'Not deleted: it still holds 3 runs, 1 asset, 1 binding')
  assert.match(deleteFailure(403, { error: 'system_node' }), /built-in/)
  assert.match(deleteFailure(422, { error: 'confirm_mismatch' }), /does not match/)
  assert.match(deleteFailure(403, {}), /manage privilege/)
  assert.match(deleteFailure(500, {}), /HTTP 500/)
})

test('access rows: own grants before inherited, custom roles only on the path, source named', () => {
  const grants = [
    { principal: 'ann', principal_kind: 'user', scope: 'cat_fin', scope_name: 'Finance', privilege: 'read', inherited: true, granted_by: 'root' },
    { principal: 'bob', principal_kind: 'user', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'manage', inherited: false, granted_by: 'root' },
    { principal: 'grp', principal_kind: 'group', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'browse', inherited: false },
  ]
  const asg = [
    { id: 'a1', node_id: 'ns_pay', node_name: 'Payroll', principal_name: 'Cy', principal_kind: 'user', role_name: 'Auditor' },
    { id: 'a2', node_id: 'cat_other', node_name: 'Other', principal_name: 'Di', role_name: 'X' },
    { id: 'a3', node_id: 'cat_fin', node_name: 'Finance', principal_name: 'Ed', role_name: 'Lead' },
  ]
  const rows = accessRows(grants, asg, ['org_default', 'cat_fin', 'ns_pay'])
  assert.deepEqual(rows.map(r => [r.who, r.level, r.source]), [
    ['bob', 'Manage', 'Set here'], ['grp', 'Browse', 'Set here'], ['Cy', 'Auditor', 'Set here'],
    ['ann', 'Read', 'Inherited from Finance'], ['Ed', 'Lead', 'Inherited from Finance']])
  assert.equal(accessRows(grants, null, []).length, 3)
  assert.match(accessGate(false, ''), /manage privilege/)
  assert.equal(accessGate(true, ''), '')
  assert.match(accessGate(true, 'HTTP 500'), /HTTP 500/)
})

test('my access and manage lines come from the answers', () => {
  const d = { can_manage: false, effective: { privilege: 'read', source: { kind: 'grant', on: 'cat_fin', granted: 'read' } }, access: { allowed: true, reason: 'ok' } }
  assert.equal(myAccessLine(d, id => (id === 'cat_fin' ? 'Finance' : id)), 'Can read from the read grant on Finance.')
  assert.match(manageLine(d), /cannot manage this node.*Can read/)
  assert.equal(manageLine({ ...d, can_manage: true }), 'You can manage this node.')
  assert.equal(myAccessLine(null), '')
})

test('overview facts and asset rows', () => {
  const d = { path: [{ name: 'Organization' }, { name: 'Finance' }, { name: 'Payroll' }], created: { by: 'ann', at: '2026-11-01T10:00:00+00:00' },
    summary: { runs: 12, assets: { agent: 2 }, month_usd: 4.5, budget_usd: 10 } }
  const f = Object.fromEntries(overviewFacts({ id: 'ns_pay', kind: 'namespace', name: 'Payroll' }, d, 2))
  assert.equal(f.Path, 'Organization / Finance / Payroll')
  assert.equal(f.Created, 'ann on 2026-11-01')
  assert.equal(f.Runs, '12')
  assert.equal(f['Spend this month'], '$4.50')
  assert.equal(f['Monthly budget'], '$10.00')
  assert.equal(f['Grants on this node'], '2')
  assert.equal(Object.fromEntries(overviewFacts({ id: 'cat_x', kind: 'catalog', name: 'X' }, null, 0)).Created, 'Not recorded')
  assert.deepEqual(assetRows([{ id: 'a', kind: 'agent', name: 'payer', created_by: 'ann', description: 'd' }]),
    [{ id: 'a', type: 'agent', name: 'payer', owner: 'ann', description: 'd' }])
})

// ---- redesign helpers ----------------------------------------------------------------------------------------------

import { FIT_LOCAL_NOTE, filterByKind, fitCounts, pickInitialNode, treeRows } from './namespaceConsole.js'

test('pickInitialNode: the namespace with most runs, else the first catalog', () => {
  assert.equal(pickInitialNode(nodes, info), 'ns_pay')
  const quiet = { ...info, ns_pay: { summary: { runs: 0, assets: {}, month_usd: 0 } } }
  assert.equal(pickInitialNode(nodes, quiet), 'cat_default')
  assert.equal(pickInitialNode([{ id: 'org_default', kind: 'org', name: 'O', parent: null }], {}), '')
  assert.equal(pickInitialNode(nodes, {}), 'cat_default')
  assert.equal(pickInitialNode(null, {}), '')
})

test('treeRows: flat rows with depth, chevrons, icons and badges; collapsed catalogs hide their namespaces', () => {
  const t = buildTree(nodes, info, {})
  const open = treeRows(t, { expanded: new Set(['cat_fin']) })
  assert.deepEqual(open.map(r => r.id), ['cat_default', 'cat_fin', 'ns_pay', 'ns_tax', 'cat_ops'])
  const fin = open[1]
  assert.deepEqual([fin.depth, fin.hasChildren, fin.expanded, fin.kind], [0, true, true, 'catalog'])
  assert.deepEqual([open[2].depth, open[2].hasChildren, open[2].kind], [1, false, 'namespace'])
  assert.deepEqual(open[4].hasChildren, false)
  assert.ok(open[2].badges.some(b => b.id === 'runs'))
})

test('treeRows: a query expands every row that leads to a match', () => {
  const t = buildTree(nodes, info, {})
  const rows = treeRows(filterTree(t, 'tax'), { expanded: new Set(), query: 'tax' })
  assert.deepEqual(rows.map(r => r.id), ['cat_fin', 'ns_tax'])
})

test('filterByKind: catalogs only, namespaces only, empty only', () => {
  const t = buildTree(nodes, info, {})
  assert.equal(filterByKind(t, '').catalogs.length, 3)
  const cats = filterByKind(t, 'catalog')
  assert.deepEqual(cats.catalogs.map(c => c.children.length), [0, 0, 0])
  const ns = filterByKind(t, 'namespace')
  assert.deepEqual(ns.catalogs.map(c => c.id), ['cat_default', 'cat_fin'])
  const empty = filterByKind(t, 'empty')
  assert.deepEqual(empty.catalogs.map(c => [c.id, c.children.map(k => k.id)]), [['cat_default', ['ns_default']], ['cat_fin', ['ns_tax']], ['cat_ops', []]])
})

test('fitCounts: catalogs, namespaces and assets of this install', () => {
  assert.deepEqual(fitCounts(nodes, info), { catalogs: 3, namespaces: 3, assets: 3 })
  assert.deepEqual(fitCounts(nodes, {}), { catalogs: 3, namespaces: 3, assets: null })
  assert.ok(FIT_LOCAL_NOTE.includes('ws_default') && FIT_LOCAL_NOTE.includes('shared mode'))
})

import { CATALOG_HINT, CATALOG_LABEL, CATALOG_LABEL_PLURAL } from './terms.js'
import { KIND_FILTERS } from './namespaceConsole.js'
test('terms: the product word for a catalog is Catalog (label only)', () => {
  assert.equal(CATALOG_LABEL, 'Catalog')
  assert.equal(CATALOG_LABEL_PLURAL, 'Catalogs')
  assert.equal(CATALOG_HINT, 'a set of namespaces and their assets')
  assert.equal(KIND_FILTERS.find(([k]) => k === 'catalog')[1], 'Catalogs')
})

test('runs list: the query, the rows, paging and the empty line', () => {
  assert.equal(runsPath('ns_pay', 0), '/api/runs?namespace=ns_pay&paginate=true&limit=25&offset=0&sort=recent&since=1970-01-01T00%3A00%3A00Z')
  assert.match(runsPath('ns_pay', 25), /offset=25/)
  const r = { run_id: '7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e', started_at: '2026-11-17T10:00:00Z', ended_at: '2026-11-17T10:05:00Z', title: 'fix', model: 'claude-sonnet', agent_name: 'payer',
    total_cost_usd: 0.4, cost_usd: 0.1, input_tokens: 1000, cache_read_tokens: 2000, cache_write_tokens: 0, output_tokens: 500, errors: 0, guard_blocks: 0, active: null }
  const [row] = runRows([r])
  assert.equal(row.id, r.run_id)
  assert.equal(row.short, '7d1e2f3a')
  assert.equal(row.who, 'payer · claude-sonnet')
  assert.equal(row.cost, '$0.40')
  assert.equal(row.tokens, '3.5k')
  assert.equal(row.status, 'Ended')
  assert.equal(runRows([{ ...r, active: { expires_in_s: 5 } }])[0].status, 'Active')
  assert.equal(runRows([{ ...r, errors: 2 }])[0].status, 'Ended, 2 errors')
  assert.equal(runRows([{ ...r, agent_name: '', model: '' }])[0].who, '')
  assert.equal(runRows([{ ...r, total_cost_usd: undefined }])[0].cost, '$0.10')
  assert.equal(runRows([{ ...r, total_cost_usd: undefined, cost_usd: undefined }])[0].cost, '—')
  assert.deepEqual(runRows(null), [])
  // paging: append, never duplicate; the next offset is the server's
  const a = mergeRuns([], { runs: [{ run_id: 'a' }, { run_id: 'b' }], pagination: { has_more: true, next_offset: 2 } })
  assert.deepEqual([a.runs.length, a.hasMore, a.next], [2, true, 2])
  const b = mergeRuns(a.runs, { runs: [{ run_id: 'b' }, { run_id: 'c' }], pagination: { has_more: false, next_offset: null } })
  assert.deepEqual([b.runs.map(x => x.run_id).join(), b.hasMore], ['a,b,c', false])
  assert.equal(runsEmptyLine(0, 'Payroll'), 'No runs are assigned to Payroll yet. Move runs here below, or assign them when they start.')
  assert.match(runsEmptyLine(3, 'Payroll'), /not in the list/)
})

test('access rows carry what the grant dialogs need; only grants set here can be revoked', () => {
  const grants = [{ principal: 'bob', principal_kind: 'user', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'manage', inherited: false },
    { principal: 'ann', principal_kind: 'user', scope: 'cat_fin', scope_name: 'Finance', privilege: 'read', inherited: true }]
  const rows = accessRows(grants, [{ id: 'a1', node_id: 'ns_pay', principal_name: 'Cy', role_name: 'Auditor' }], ['org_default', 'cat_fin', 'ns_pay'])
  const by = Object.fromEntries(rows.map(r => [r.who, r]))
  assert.deepEqual([by.bob.revocable, by.bob.scope, by.bob.privilege], [true, 'ns_pay', 'manage'])
  assert.equal(by.ann.revocable, false)
  assert.equal(by.Cy.revocable, false)
})

// ---- People with access and the Details card ---------------------------------------------------------------------

const people = [
  { principal: 'root', kind: 'person', name: 'root', role: 'admin', level: 'manage', source: 'Org role admin', active: true, capped: false, also: [] },
  { principal: 'ops-ann', kind: 'person', name: 'ops-ann', role: 'operator', level: 'content', source: 'Org role operator', active: true, capped: false, also: [] },
  { principal: 'view-bob', kind: 'person', name: 'view-bob', role: 'viewer', level: 'read', source: 'Org role viewer', active: true, capped: false, also: ['Custom role Auditor'] },
  { principal: 'old-cy', kind: 'person', name: 'old-cy', role: 'viewer', level: 'none', source: 'Account disabled', active: false, capped: false, also: [] },
  { principal: 'grp_a', kind: 'group', name: 'Finance team', role: null, level: 'read', source: 'Inherited from Finance', active: true, capped: false, also: [] },
]
const grantsP = [
  { principal: 'view-bob', principal_kind: 'user', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'manage', inherited: false, granted_by: 'root' },
  { principal: 'grp_a', principal_kind: 'group', scope: 'cat_fin', scope_name: 'Finance', privilege: 'read', inherited: true, granted_by: 'root' },
  { principal: 'ghost', principal_kind: 'user', scope: 'ns_pay', scope_name: 'Payroll', privilege: 'read', inherited: false, granted_by: 'root' },
]

test('people rows: one row per person with the server level and source; grants set here are attached and revocable', () => {
  const rows = peopleRows(people, grantsP, [], [])
  assert.deepEqual(rows.map(r => r.principal), ['root', 'ops-ann', 'view-bob', 'old-cy', 'grp_a', 'ghost'])
  const bob = rows.find(r => r.principal === 'view-bob')
  assert.equal(bob.level, 'Read'); assert.equal(bob.levelKey, 'read'); assert.equal(bob.source, 'Org role viewer')
  assert.deepEqual(bob.also, ['Custom role Auditor', 'Granted here: Manage'])
  assert.equal(bob.revocable.length, 1); assert.equal(bob.revocable[0].scope, 'ns_pay')
  const grp = rows.find(r => r.principal === 'grp_a')
  assert.equal(grp.kind, 'group'); assert.equal(grp.revocable.length, 0) // inherited: changed where it is set
  const ghost = rows.find(r => r.principal === 'ghost') // a grantee the people answer does not list still shows
  assert.equal(ghost.level, 'Read'); assert.equal(ghost.source, 'Granted here'); assert.equal(ghost.revocable.length, 1)
  assert.equal(rows.find(r => r.principal === 'old-cy').status, 'Disabled')
  assert.equal(rows.find(r => r.principal === 'root').status, 'Active')
})

test('people rows degrade to the explicit grants and role assignments when the people answer is missing', () => {
  const asg = [{ id: 'a1', node_id: 'cat_fin', node_name: 'Finance', principal_name: 'Cy', principal_kind: 'user', role_name: 'Auditor' }]
  const rows = peopleRows(null, grantsP, asg, ['org_default', 'cat_fin', 'ns_pay'])
  assert.deepEqual(rows.map(r => r.principal).sort(), ['Cy', 'ghost', 'grp_a', 'view-bob'].sort())
  assert.equal(peopleRows(null, [], null, []).length, 0)
})

test('people filter: search by name, role or source, and a level select', () => {
  const rows = peopleRows(people, [], [], [])
  assert.deepEqual(filterPeople(rows, { query: 'ann' }).map(r => r.principal), ['ops-ann'])
  assert.deepEqual(filterPeople(rows, { query: 'finance' }).map(r => r.principal), ['grp_a'])
  assert.deepEqual(filterPeople(rows, { level: 'read' }).map(r => r.principal), ['view-bob', 'grp_a'])
  assert.deepEqual(filterPeople(rows, { level: 'none' }).map(r => r.principal), ['old-cy'])
  assert.equal(filterPeople(rows, { query: '', level: '' }).length, 5)
  assert.deepEqual(PEOPLE_LEVELS.map(l => l[0]), ['', 'manage', 'content', 'read', 'browse', 'none'])
})

test('people lines: honest empty state and caption', () => {
  assert.equal(peopleEmptyLine(0, 3), 'No explicit grants yet. People below reach this namespace through their organization role.')
  assert.equal(peopleEmptyLine(2, 3), '')
  assert.equal(peopleEmptyLine(0, 0), 'Nobody can reach this node yet.')
  assert.equal(peopleCaption(5, 5, false), '5 people, groups and applications')
  assert.equal(peopleCaption(2, 5, false), 'Showing 2 of 5')
  assert.equal(peopleCaption(500, 500, true), 'The first 500 are listed; narrow the search to find others')
})

test('dates: absolute UTC and relative', () => {
  const now = Date.parse('2026-11-18T12:00:00Z')
  assert.equal(whenAbs('2026-10-01T14:02:33+00:00'), '2026-10-01 14:02 UTC')
  assert.equal(whenAbs(''), '')
  assert.equal(whenRel('2026-11-18T08:00:00Z', now), 'today')
  assert.equal(whenRel('2026-11-17T08:00:00Z', now), 'yesterday')
  assert.equal(whenRel('2026-11-10T08:00:00Z', now), '8 days ago')
  assert.equal(whenRel('2026-10-01T08:00:00Z', now), '1 month ago')
  assert.equal(whenRel('2025-10-01T08:00:00Z', now), '1 year ago')
  assert.equal(whenRel('', now), '')
})

test('created by: the system is said plainly', () => {
  assert.equal(createdBy({ by: 'system', at: '2026-10-01T00:00:00Z' }).line, 'Created by the system at setup')
  assert.equal(createdBy({ by: 'root', at: '2026-10-01T00:00:00Z' }).who, 'root')
  assert.equal(createdBy(null).line, 'Creation not recorded')
})

test('details facts: name, id, kind, collection link, path, created, counts, spend, mirror', () => {
  const detail = {
    path: [{ id: 'org_default', name: 'Organization' }, { id: 'cat_fin', name: 'Finance' }, { id: 'ns_pay', name: 'Payroll' }],
    created: { by: 'ann', at: '2026-10-01T14:02:00+00:00' }, summary: { runs: 12, assets: { agent: 2, tool: 1 }, month_usd: 4.5, budget_usd: 10 },
    mirror: { owner: 'dbx-admin', source_type: 'schema', source_full_name: 'main.pay', mirrored_at: '2026-11-17T00:00:00Z' },
  }
  const node = { id: 'ns_pay', kind: 'namespace', name: 'Payroll', parent: 'cat_fin' }
  const f = detailsFacts(node, detail, { grants: 2, people: 5, children: 0, now: Date.parse('2026-11-18T12:00:00Z') })
  const get = k => f.find(x => x.key === k)
  assert.equal(get('name').value, 'Payroll')
  assert.equal(get('id').value, 'ns_pay'); assert.equal(get('id').copy, 'ns_pay')
  assert.equal(get('kind').value, 'Namespace')
  assert.deepEqual(get('collection').link, { id: 'cat_fin', name: 'Finance' })
  assert.equal(get('path').value, 'Organization / Finance / Payroll')
  assert.equal(get('created').value, 'ann · 2026-10-01 14:02 UTC (1 month ago)')
  assert.equal(get('mirror').value, 'Owner dbx-admin · main.pay')
  assert.equal(get('runs').value, '12'); assert.equal(get('assets').value, '3')
  assert.equal(get('people').value, '5'); assert.equal(get('grants').value, '2')
  assert.equal(get('spend').value, '$4.50 of a $10.00 budget')
  assert.equal(get('default'), undefined)
  assert.equal(get('changed'), undefined) // an older server sends no last_change: nothing is said about it
  const sys = detailsFacts({ id: 'ns_default', kind: 'namespace', name: 'Default', parent: 'cat_default' },
    { ...detail, mirror: null, created: { by: 'system', at: '2026-10-01T00:00:00Z' }, path: [] }, { grants: 0, people: 0, children: 0, now: 0 })
  assert.equal(sys.find(x => x.key === 'default').value, 'Yes, the built-in default')
  assert.ok(sys.find(x => x.key === 'created').value.startsWith('the system at setup'))
  const cat = detailsFacts({ id: 'cat_fin', kind: 'catalog', name: 'Finance', parent: 'org_default' },
    { path: [], created: null, summary: { namespaces: 2, runs: 12, month_usd: 4.5 } }, { grants: 0, people: 1, children: 2, now: 0 })
  assert.equal(cat.find(x => x.key === 'collection'), undefined)
  assert.equal(cat.find(x => x.key === 'namespaces').value, '2')
  assert.equal(cat.find(x => x.key === 'created').value, 'Not recorded')
})

test('header strip: a few short chips', () => {
  const detail = { created: { by: 'ann', at: '2026-10-01T14:02:00+00:00' }, summary: { runs: 12, assets: { agent: 2 }, month_usd: 4.5 }, mirror: null }
  const node = { id: 'ns_pay', kind: 'namespace', name: 'Payroll', parent: 'cat_fin' }
  const chips = headerStrip(node, { ...detail, path: [{ id: 'cat_fin', name: 'Finance', kind: 'catalog' }, { id: 'ns_pay', name: 'Payroll', kind: 'namespace' }] },
    { people: 5, now: Date.parse('2026-11-18T12:00:00Z') })
  assert.deepEqual(chips.map(c => c.key), ['created', 'collection', 'people', 'runs', 'assets', 'spend'])
  assert.equal(chips[0].text, 'Created by ann, 1 month ago')
  assert.equal(chips[1].text, 'In Finance')
  assert.equal(chips[2].text, '5 people with access')
})

test('details: the Last changed row reads the audit-backed last_change, and says so honestly when there is none', () => {
  const node = { id: 'ns_pay', kind: 'namespace', name: 'Payroll', parent: 'cat_fin' }
  const base = { path: [], created: { by: 'ann', at: '2026-10-01T14:02:00+00:00' }, summary: { runs: 0, assets: {}, month_usd: 0 }, mirror: null }
  const now = Date.parse('2026-11-18T12:00:00Z')
  const row = lc => detailsFacts(node, { ...base, last_change: lc }, { now }).find(x => x.key === 'changed')
  assert.equal(row({ actor: 'bob', action: 'catalog_node_rename', at: '2026-11-17T09:30:00+00:00', summary: 'Renamed' }).value,
    'bob \u00b7 2026-11-17 09:30 UTC (yesterday)')
  assert.equal(row({ actor: 'the system', action: 'catalog_node_create', at: '2026-11-18T01:00:00+00:00', summary: 'x' }).value,
    'the system \u00b7 2026-11-18 01:00 UTC (today)')
  assert.equal(row(null).value, HISTORY_NONE)
  assert.equal(row(undefined), undefined)
  const keys = detailsFacts(node, { ...base, last_change: null }, { now }).map(x => x.key)
  assert.equal(keys.indexOf('changed'), keys.indexOf('created') + 1)
})

test('history rows: who, what, absolute and relative time; the first few shown, the rest behind Show more', () => {
  const now = Date.parse('2026-11-18T12:00:00Z')
  const h = Array.from({ length: 7 }, (_, i) => ({ at: `2026-11-${String(17 - i).padStart(2, '0')}T09:30:00+00:00`, actor: i === 1 ? 'the system' : 'bob', action: 'catalog_budget_set', summary: `Set the monthly budget to $${i}.00`, detail: {} }))
  const v = historyRows(h, { now })
  assert.equal(HISTORY_SHOWN, 5)
  assert.equal(v.rows.length, 5); assert.equal(v.hidden, 2); assert.equal(v.empty, '')
  assert.deepEqual(v.rows[0], { key: '0', who: 'bob', what: 'Set the monthly budget to $0.00', abs: '2026-11-17 09:30 UTC', rel: 'yesterday' })
  assert.equal(v.rows[1].who, 'the system')
  const all = historyRows(h, { now, shown: 50 })
  assert.equal(all.rows.length, 7); assert.equal(all.hidden, 0)
  assert.equal(historyRows(h.slice(0, 2), { now }).hidden, 0)
  assert.deepEqual(historyRows([], { now }), { rows: [], hidden: 0, empty: HISTORY_NONE })
  assert.deepEqual(historyRows(null, { now }), { rows: [], hidden: 0, empty: HISTORY_NONE })
  assert.equal(HISTORY_NONE, 'No changes recorded since auditing began')
})
