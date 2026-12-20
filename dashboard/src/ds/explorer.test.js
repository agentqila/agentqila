import test from 'node:test'
import assert from 'node:assert/strict'
import { ASSET_KIND_LABELS, buildIndex, defaultTab, expandForPath, explorerPath, kindLabel, kindOfId, resolveTab,
  pageTabs, searchRequest, tabsFor, treeKey, visibleRows, whereRows } from './explorer.js'

// The client world of spec section 9: 1 organization, 50 catalogs x 20 schemas (1,051 nodes).
function world(catalogs = 50, schemas = 20) {
  const nodes = [{ id: 'org_default', name: 'Organization', kind: 'org', parent: null, privilege: 'read' }]
  for (let c = 0; c < catalogs; c++) {
    nodes.push({ id: `cat_${c}`, name: `Catalog ${c}`, kind: 'catalog', parent: 'org_default', privilege: 'read' })
    for (let s = 0; s < schemas; s++) {
      nodes.push({ id: `ns_${c}_${s}`, name: `schema_${c}_${s}`, kind: 'namespace', parent: `cat_${c}`, privilege: 'read' })
    }
  }
  return nodes
}

// A small tree: org > Finance > (payments, month_end), org > Default (path only) > ops.
const SMALL = [
  { id: 'org_default', name: 'Organization', kind: 'org', parent: null, privilege: 'read' },
  { id: 'cat_f', name: 'Finance', kind: 'catalog', parent: 'org_default', privilege: 'read' },
  { id: 'ns_pay', name: 'payments', kind: 'namespace', parent: 'cat_f', privilege: 'read' },
  { id: 'ns_me', name: 'month_end', kind: 'namespace', parent: 'cat_f', privilege: 'read' },
  { id: 'cat_d', name: 'Default', kind: 'catalog', parent: 'org_default', privilege: null },
  { id: 'ns_ops', name: 'ops', kind: 'namespace', parent: 'cat_d', privilege: 'browse' },
]
const ASSETS = {
  ns_pay: [{ id: 'asset_0000000000000001', name: 'refund_payment', kind: 'tool' },
    { id: 'asset_0000000000000002', name: 'payroll_agent', kind: 'agent' }],
  ns_me: [],
}

test('buildIndex: 1,051 nodes, roots and children in the answer order', () => {
  const idx = buildIndex(world())
  assert.equal(idx.byId.size, 1051)
  assert.deepEqual(idx.roots, ['org_default'])
  assert.equal(idx.children.get('org_default').length, 50)
  assert.equal(idx.children.get('cat_7').length, 20)
  assert.equal(idx.children.get('cat_7')[0], 'ns_7_0')
  assert.deepEqual(idx.children.get('ns_7_3'), [])
})

test('buildIndex: a missing parent, a cycle, duplicates and junk are ignored, never thrown on', () => {
  const idx = buildIndex([...SMALL,
    { id: 'ns_orphan', name: 'orphan', kind: 'namespace', parent: 'cat_gone' },
    { id: 'ns_under_orphan', name: 'x', kind: 'namespace', parent: 'ns_orphan' },
    { id: 'cat_a', name: 'a', kind: 'catalog', parent: 'cat_b' }, { id: 'cat_b', name: 'b', kind: 'catalog', parent: 'cat_a' },
    { id: 'cat_f', name: 'duplicate', kind: 'catalog', parent: 'org_default' },
    null, 7, 'x', {}, { name: 'no id' }, { id: 42 }])
  assert.deepEqual([...idx.byId.keys()].sort(), SMALL.map(n => n.id).sort())
  assert.equal(idx.byId.get('cat_f').name, 'Finance')
  assert.deepEqual(idx.children.get('cat_f'), ['ns_pay', 'ns_me'])
  for (const bad of [null, undefined, 'nodes', 3, {}, [null]]) {
    const e = buildIndex(bad)
    assert.equal(e.byId.size, 0)
    assert.deepEqual(e.roots, [])
  }
})

test('kindLabel: node kinds (Schema in both modes) and every asset kind of section 4', () => {
  assert.equal(kindLabel('org'), 'Catalogs')
  assert.equal(kindLabel('org', { inWorkspace: true }), 'Workspace catalogs')
  assert.equal(kindLabel('catalog'), 'Catalog')
  assert.equal(kindLabel('namespace'), 'Schema')
  assert.equal(kindLabel('namespace', { inWorkspace: true }), 'Schema')
  const want = { agent: 'Agent', mcp_server: 'MCP server', tool: 'Tool', prompt: 'Prompt', skill: 'Skill',
    context_pack: 'Context pack', policy: 'Policy', dataset: 'Dataset', a2ui_catalog: 'A2UI catalog' }
  assert.deepEqual(ASSET_KIND_LABELS, want)
  for (const [k, v] of Object.entries(want)) assert.equal(kindLabel(k), v)
  assert.equal(kindLabel('workflow'), 'workflow', 'an unknown R1 kind as stored')
  assert.equal(kindLabel('toString'), 'toString', 'no prototype lookups')
  assert.equal(kindLabel(null), '')
  assert.equal(kindLabel(Object.create(null)), '', 'a non-string kind never throws')
  assert.equal(kindLabel(undefined, null), '')
})

test('visibleRows: the collapsed default shows at most catalogs + path rows', () => {
  const idx = buildIndex(world())
  const first = visibleRows(idx, {})
  assert.equal(first.length, 51, 'the organization and its 50 catalogs')
  assert.ok(first.slice(1).every(r => r.kind === 'catalog' && !r.expanded && r.hasChildren && r.depth === 1))
  const path = ['org_default', 'cat_7', 'ns_7_3']
  const withPath = visibleRows(idx, { selectedPath: path })
  assert.ok(withPath.length <= 50 + path.length + 20, String(withPath.length))
  assert.equal(withPath.length, 51 + 20, 'the selected catalog opens; the selected schema has no assets loaded')
  const ns = withPath.find(r => r.id === 'ns_7_3')
  assert.equal(ns.depth, 2)
  assert.equal(ns.onPath, true)
  assert.equal(withPath.find(r => r.id === 'cat_8').expanded, false)
  // An explicit `expanded` is authoritative (a catalog on the path can be collapsed).
  assert.equal(visibleRows(idx, { expanded: ['org_default'], selectedPath: path }).length, 51)
  assert.equal(visibleRows(idx, { expanded: new Set() }).length, 1)
})

test('visibleRows: assets appear only under expanded schemas, with depth, kind and path-only flags', () => {
  const idx = buildIndex(SMALL)
  const closed = visibleRows(idx, { expanded: ['org_default', 'cat_f'], assets: ASSETS })
  assert.deepEqual(closed.map(r => r.id), ['org_default', 'cat_f', 'ns_pay', 'ns_me', 'cat_d'])
  assert.ok(!closed.some(r => r.kind === 'asset'))
  const open = visibleRows(idx, { expanded: ['org_default', 'cat_f', 'ns_pay', 'ns_me', 'cat_d'], assets: ASSETS })
  assert.deepEqual(open.map(r => [r.id, r.depth]), [['org_default', 0], ['cat_f', 1], ['ns_pay', 2],
    ['asset_0000000000000001', 3], ['asset_0000000000000002', 3], ['ns_me', 2], ['cat_d', 1], ['ns_ops', 2]])
  const tool = open.find(r => r.id === 'asset_0000000000000001')
  assert.equal(tool.kind, 'asset')
  assert.equal(tool.assetKind, 'tool')
  assert.equal(tool.parent, 'ns_pay')
  assert.equal(tool.hasChildren, false)
  // A schema with no assets loaded may have some; one loaded empty has none.
  assert.equal(open.find(r => r.id === 'ns_me').hasChildren, false)
  assert.equal(open.find(r => r.id === 'ns_me').expanded, false)
  assert.equal(open.find(r => r.id === 'ns_ops').hasChildren, true)
  assert.equal(open.find(r => r.id === 'cat_d').pathOnly, true, 'R1 "(path only)"')
  assert.equal(open.find(r => r.id === 'cat_f').pathOnly, false)
  // Malformed assets maps and rows are ignored.
  assert.equal(visibleRows(idx, { expanded: ['org_default', 'cat_f', 'ns_pay'], assets: { ns_pay: 'x' } }).length, 5)
  assert.equal(visibleRows(idx, { expanded: ['org_default', 'cat_f', 'ns_pay'], assets: { ns_pay: [null, {}] } })
    .find(r => r.id === 'ns_pay').hasChildren, false)
})

test('visibleRows: a query keeps the matches and their ancestors, expanded, and searches loaded assets', () => {
  const idx = buildIndex(SMALL)
  const rows = visibleRows(idx, { expanded: [], assets: ASSETS, query: '  REFUND ' })
  assert.deepEqual(rows.map(r => [r.id, r.expanded, r.match]), [['org_default', true, false], ['cat_f', true, false],
    ['ns_pay', true, false], ['asset_0000000000000001', false, true]])
  assert.deepEqual(visibleRows(idx, { query: 'ops' }).map(r => [r.id, r.match]),
    [['org_default', false], ['cat_d', false], ['ns_ops', true]])
  // A matching catalog is shown without its children (they do not match).
  assert.deepEqual(visibleRows(idx, { query: 'finance' }).map(r => r.id), ['org_default', 'cat_f'])
  assert.equal(visibleRows(idx, { query: 'finance' })[1].expanded, false)
  assert.deepEqual(visibleRows(idx, { query: 'nothing matches' }), [])
  assert.equal(visibleRows(idx, { query: '   ' }).length, 3, 'a blank query is no query')
  // Over the big world: a schema name matches in one catalog only.
  const big = visibleRows(buildIndex(world()), { query: 'schema_12_1' })
  assert.deepEqual(big.map(r => r.id), ['org_default', 'cat_12', 'ns_12_1', ...Array.from({ length: 10 }, (_, i) => `ns_12_${10 + i}`)])
})

test('visibleRows: malformed input answers [] or ignores the bad part', () => {
  for (const bad of [null, undefined, {}, { byId: 1 }, 'x']) assert.deepEqual(visibleRows(bad, {}), [])
  const idx = buildIndex(SMALL)
  assert.equal(visibleRows(idx).length, 3)
  assert.equal(visibleRows(idx, null).length, 3)
  assert.equal(visibleRows(idx, { expanded: 'nope', query: 42, selectedPath: 'x' }).length, 1)
})

test('expandForPath: the ancestors of a node or a loaded asset, root first', () => {
  const idx = buildIndex(SMALL)
  assert.deepEqual(expandForPath(idx, 'ns_pay'), ['org_default', 'cat_f'])
  assert.deepEqual(expandForPath(idx, 'cat_f'), ['org_default'])
  assert.deepEqual(expandForPath(idx, 'org_default'), [])
  assert.deepEqual(expandForPath(idx, 'asset_0000000000000002', ASSETS), ['org_default', 'cat_f', 'ns_pay'])
  assert.deepEqual(expandForPath(idx, 'asset_ffffffffffffffff', ASSETS), [])
  assert.deepEqual(expandForPath(idx, 'asset_0000000000000002'), [])
  assert.deepEqual(expandForPath(idx, 'asset_0000000000000002', { ns_gone: ASSETS.ns_pay }), [], 'schema not in the tree')
  assert.deepEqual(expandForPath(null, 'ns_pay'), [])
  assert.deepEqual(expandForPath(idx, null), [])
  // Expanding the answer makes the node visible.
  const rows = visibleRows(idx, { expanded: expandForPath(idx, 'asset_0000000000000002', ASSETS), assets: ASSETS })
  assert.ok(rows.some(r => r.id === 'asset_0000000000000002'))
})

test('treeKey: every key at the first, a middle, the last and a leaf row', () => {
  const idx = buildIndex(SMALL)
  const rows = visibleRows(idx, { expanded: ['org_default', 'cat_f', 'ns_pay'], assets: ASSETS })
  // org_default(0,open) cat_f(1,open) ns_pay(2,open) asset1(3) asset2(3) ns_me(2,empty) cat_d(1,closed)
  const k = (id, key) => treeKey(rows, id, key)
  const none = { select: null, toggle: null, open: null }
  const sel = id => ({ ...none, select: id })
  const tog = id => ({ ...none, toggle: id })

  // First row (the organization, expanded).
  assert.deepEqual(k('org_default', 'ArrowDown'), sel('cat_f'))
  assert.deepEqual(k('org_default', 'ArrowUp'), none)
  assert.deepEqual(k('org_default', 'ArrowRight'), sel('cat_f'), 'expanded: enters the first child')
  assert.deepEqual(k('org_default', 'ArrowLeft'), tog('org_default'), 'expanded: collapses')
  assert.deepEqual(k('org_default', 'Enter'), { ...none, open: 'org_default' })
  assert.deepEqual(k('org_default', 'Home'), none)
  assert.deepEqual(k('org_default', 'End'), sel('cat_d'))

  // A middle row (an expanded schema).
  assert.deepEqual(k('ns_pay', 'ArrowDown'), sel('asset_0000000000000001'))
  assert.deepEqual(k('ns_pay', 'ArrowUp'), sel('cat_f'))
  assert.deepEqual(k('ns_pay', 'ArrowRight'), sel('asset_0000000000000001'))
  assert.deepEqual(k('ns_pay', 'ArrowLeft'), tog('ns_pay'))
  assert.deepEqual(k('ns_pay', 'Enter'), { ...none, open: 'ns_pay' })
  assert.deepEqual(k('ns_pay', 'Home'), sel('org_default'))
  assert.deepEqual(k('ns_pay', 'End'), sel('cat_d'))

  // The last row (a collapsed catalog).
  assert.deepEqual(k('cat_d', 'ArrowDown'), none)
  assert.deepEqual(k('cat_d', 'ArrowUp'), sel('ns_me'))
  assert.deepEqual(k('cat_d', 'ArrowRight'), tog('cat_d'), 'collapsed: expands')
  assert.deepEqual(k('cat_d', 'ArrowLeft'), sel('org_default'), 'collapsed: goes to the parent')
  assert.deepEqual(k('cat_d', 'Enter'), { ...none, open: 'cat_d' })
  assert.deepEqual(k('cat_d', 'Home'), sel('org_default'))
  assert.deepEqual(k('cat_d', 'End'), none)

  // A leaf (an asset; and a schema loaded empty).
  const leaf = 'asset_0000000000000002'
  assert.deepEqual(k(leaf, 'ArrowDown'), sel('ns_me'))
  assert.deepEqual(k(leaf, 'ArrowUp'), sel('asset_0000000000000001'))
  assert.deepEqual(k(leaf, 'ArrowRight'), none)
  assert.deepEqual(k(leaf, 'ArrowLeft'), sel('ns_pay'))
  assert.deepEqual(k(leaf, 'Enter'), { ...none, open: leaf })
  assert.deepEqual(k(leaf, 'Home'), sel('org_default'))
  assert.deepEqual(k(leaf, 'End'), sel('cat_d'))
  assert.deepEqual(k('ns_me', 'ArrowRight'), none)
  assert.deepEqual(k('ns_me', 'ArrowLeft'), sel('cat_f'))

  // An expanded schema whose assets are still loading: Right has nowhere to go.
  const loading = visibleRows(idx, { expanded: ['org_default', 'cat_d', 'ns_ops'] })
  assert.equal(loading.find(r => r.id === 'ns_ops').expanded, true)
  assert.deepEqual(treeKey(loading, 'ns_ops', 'ArrowRight'), none)

  // Other keys, no selection, malformed input.
  assert.deepEqual(k('ns_pay', 'a'), none)
  assert.deepEqual(k('ns_pay', ' '), none)
  assert.deepEqual(k('gone', 'ArrowDown'), sel('org_default'))
  assert.deepEqual(k(null, 'Home'), sel('org_default'))
  assert.deepEqual(k(null, 'End'), sel('cat_d'))
  assert.deepEqual(k(null, 'ArrowUp'), sel('cat_d'))
  assert.deepEqual(k(null, 'Enter'), none)
  for (const bad of [null, undefined, [], 'rows', [null, 3]]) assert.deepEqual(treeKey(bad, 'x', 'ArrowDown'), none)
})

test('kindOfId and defaultTab from the id prefix', () => {
  assert.equal(kindOfId('org_default'), 'org')
  assert.equal(kindOfId('cat_f'), 'catalog')
  assert.equal(kindOfId('ns_p'), 'namespace')
  assert.equal(kindOfId('asset_0123456789abcdef'), 'asset')
  for (const bad of ['x', '', null, 3, 'catalog']) assert.equal(kindOfId(bad), null)
  assert.equal(defaultTab('org'), 'catalogs')
  assert.equal(defaultTab('catalog'), 'schemas')
  assert.equal(defaultTab('namespace'), 'assets')
  assert.equal(defaultTab('asset'), 'overview')
  assert.equal(defaultTab('nope'), null)
})

test('tabsFor: each kind x canManage x mode; usage only for a tool or MCP server in shared mode', () => {
  for (const mode of ['local', 'shared']) {
    for (const canManage of [false, true]) {
      const perms = canManage ? ['permissions'] : []
      assert.deepEqual(tabsFor('org', { canManage, mode }), ['catalogs'])
      assert.deepEqual(tabsFor('catalog', { canManage, mode }), ['schemas', 'overview', ...perms])
      assert.deepEqual(tabsFor('namespace', { canManage, mode }), ['assets', 'overview', ...perms])
      for (const assetKind of [...Object.keys(ASSET_KIND_LABELS), 'workflow', undefined]) {
        const usage = mode === 'shared' && (assetKind === 'tool' || assetKind === 'mcp_server') ? ['usage'] : []
        assert.deepEqual(tabsFor('asset', { canManage, mode, assetKind }), ['overview', ...usage, 'policy', ...perms],
          `${mode} ${canManage} ${assetKind}`)
      }
    }
  }
  assert.deepEqual(tabsFor('catalog', { canManage: 'yes' }), ['schemas', 'overview'], 'only a true flag')
  assert.deepEqual(tabsFor('nope'), [])
  assert.deepEqual(tabsFor('asset', null), ['overview', 'policy'])
  assert.ok(!tabsFor('asset', { canManage: true, mode: 'shared', assetKind: 'tool' }).includes('versions'), 'R5')
})

test('pageTabs: a readable page has its tabs; a browse-only schema shows only the assets its own grants open', () => {
  const opts = { canManage: true, mode: 'shared' }
  assert.deepEqual(pageTabs('namespace', true, [], opts), tabsFor('namespace', opts))
  assert.deepEqual(pageTabs('catalog', true, null, opts), tabsFor('catalog', opts))
  assert.deepEqual(pageTabs('org', false, null, opts), ['catalogs'], 'the org page always lists its catalogs')
  // contract 5 (A4): not readable, but the API listed the assets an asset grant opens: those, no other tab
  assert.deepEqual(pageTabs('namespace', false, [{ id: 'asset_0123456789abcdef' }], opts), ['assets'])
  assert.deepEqual(pageTabs('namespace', false, [], opts), [])
  assert.deepEqual(pageTabs('namespace', false, null, opts), [])
  assert.deepEqual(pageTabs('catalog', false, [{ id: 'asset_0123456789abcdef' }], opts), [], 'only a schema')
  assert.deepEqual(pageTabs('namespace', 'yes', [], opts), [], 'only a true flag')
})

test('resolveTab: an unknown tab renders the default', () => {
  const tabs = tabsFor('namespace', { canManage: false })
  assert.equal(resolveTab(tabs, 'overview'), 'overview')
  assert.equal(resolveTab(tabs, 'permissions'), 'assets')
  assert.equal(resolveTab(tabs, undefined), 'assets')
  assert.equal(resolveTab([], 'x'), null)
  assert.equal(resolveTab(null, 'x'), null)
})

test('explorerPath: local and workspace bases; the default tab has no segment', () => {
  assert.equal(explorerPath('/context-catalog', 'ns_p', 'assets'), '/context-catalog/ns_p')
  assert.equal(explorerPath('/context-catalog', 'ns_p', 'overview'), '/context-catalog/ns_p/overview')
  assert.equal(explorerPath('/context-catalog', 'ns_p'), '/context-catalog/ns_p')
  assert.equal(explorerPath('/context-catalog', 'cat_f', 'schemas'), '/context-catalog/cat_f')
  assert.equal(explorerPath('/context-catalog', 'cat_f', 'permissions'), '/context-catalog/cat_f/permissions')
  assert.equal(explorerPath('/context-catalog', 'org_default', 'catalogs'), '/context-catalog/org_default')
  assert.equal(explorerPath('/context-catalog', 'asset_0123456789abcdef', 'overview'), '/context-catalog/asset_0123456789abcdef')
  assert.equal(explorerPath('/w/ws_fin/context-catalog', 'asset_0123456789abcdef', 'usage'),
    '/w/ws_fin/context-catalog/asset_0123456789abcdef/usage')
  assert.equal(explorerPath('/w/ws_fin/context-catalog/', 'ns_p', 'overview'), '/w/ws_fin/context-catalog/ns_p/overview')
  assert.equal(explorerPath('/w/ws_fin/context-catalog', null), '/w/ws_fin/context-catalog')
  assert.equal(explorerPath('/context-catalog', ''), '/context-catalog')
  assert.equal(explorerPath('/context-catalog', 'ns_p/../x', 'overview'), '/context-catalog')
  assert.equal(explorerPath('/context-catalog', 'ns_p', 'a/b'), '/context-catalog/ns_p')
  assert.equal(explorerPath(null, 'ns_p', 'overview'), '/context-catalog/ns_p/overview')
})

test('searchRequest: null under 2 characters, trimmed, capped at 64, kind when given', () => {
  assert.equal(searchRequest(''), null)
  assert.equal(searchRequest('a'), null)
  assert.equal(searchRequest('  a  '), null)
  assert.equal(searchRequest(null), null)
  assert.equal(searchRequest(42), null)
  assert.equal(searchRequest('re'), 'q=re')
  assert.equal(searchRequest('  refund  '), 'q=refund')
  assert.equal(searchRequest('a&b=c', ''), 'q=a%26b%3Dc')
  assert.equal(searchRequest('refund', 'tool'), 'q=refund&kind=tool')
  assert.equal(searchRequest('refund', null), 'q=refund')
  const long = 'x'.repeat(100)
  assert.equal(new URLSearchParams(searchRequest(long)).get('q'), 'x'.repeat(64))
  assert.equal(new URLSearchParams(searchRequest(`${'y'.repeat(63)} z`)).get('q'), 'y'.repeat(63), 'trimmed after the cut')
  assert.equal(Array.from(new URLSearchParams(searchRequest('é'.repeat(70))).get('q')).length, 64)
  assert.equal(new URLSearchParams(searchRequest('ab%_\\')).get('q'), 'ab%_\\', 'escaping is the server\'s')
})

test('whereRows: bound workspaces with links and words, sorted by name; null or junk is none', () => {
  const rows = whereRows({ where: [
    { workspace_id: 'ws_b', name: 'Team B', status: 'archived', access: 'read_write', bound_by: 'ann', bound_at: '2026-11-01T10:00:00+00:00' },
    { workspace_id: 'ws_a', name: 'Team A', status: 'active', access: 'read_only', bound_by: null, bound_at: null },
    'junk', { name: 'no id' }] })
  assert.deepEqual(rows.map(r => [r.id, r.href, r.access_label, r.archived, r.by]), [
    ['ws_a', '/account/workspaces/ws_a', 'read only', false, '—'],
    ['ws_b', '/account/workspaces/ws_b', 'read and write', true, 'ann']])
  assert.deepEqual(whereRows({ where: null }), [])
  assert.deepEqual(whereRows(null), [])
})
