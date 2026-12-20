import test from 'node:test'
import assert from 'node:assert/strict'
import { statusChip, ownerChip, filterRows, filterOptions, costText, lastSeenText, rowActions, healthTiles, stripTiles, tileMark, stripSummary, filterHref, filterFromSearch, trafficNote,
  WITHHOLD_REASON, RETIRE_AGENT_REASON, canRequestException, expiresFromDays, exceptionBody, editRequest, exceptionChip, exceptionActions, nodeFromSearch, levelGroups, selectedLevel, withNode, severityChip, rollupView, FILTER_LABELS, SORT, setByChip, lockChip, policyValueText, browseTabs, browseDefaultTab, filterPills, policyAssets, REGISTRY_NOTE } from './registryView.js'

const rows = [
  { name: 'Bash', kind: 'tool', status: 'shadow', tags: ['shadow', 'new'], calls: 5, idle_days: 0 },
  { name: 'gh', kind: 'mcp_server', status: 'registered', tags: [], asset_id: 'asset_a', calls: 2, idle_days: 3 },
  { name: 'old', kind: 'tool', status: 'unused', tags: ['unused', 'no_owner'], asset_id: 'asset_b', no_owner: true, calls: 0, idle_days: null },
  { name: 'planner', kind: 'agent', status: 'unused', tags: ['unused'], calls: 0, idle_days: 40 },
]

test('every status chip has an icon and words, never colour alone', () => {
  for (const s of ['registered', 'shadow', 'unused']) { const c = statusChip({ status: s }); assert.ok(c.icon && c.text.length > 3, s) }
  assert.deepEqual(['registered', 'shadow', 'unused'].map((s) => statusChip({ status: s }).text), ['Registered', 'Shadow', 'Unused'])
  assert.equal(statusChip(null).id, 'unknown')
})

test('the No owner chip is for registered rows without an owner, with an icon and the words', () => {
  assert.deepEqual(ownerChip(rows[2]), { text: 'No owner', icon: '■', tone: 'bad' })
  assert.deepEqual(ownerChip(rows[0]), { text: 'No owner', icon: '■', tone: 'bad' })
  assert.equal(ownerChip(rows[1]), null)
})

test('filters use the tags Rust put on the rows; an unknown filter shows everything', () => {
  assert.equal(filterRows(rows, 'all').length, 4)
  assert.deepEqual(filterRows(rows, 'shadow').map((r) => r.name), ['Bash'])
  assert.deepEqual(filterRows(rows, 'unused').map((r) => r.name), ['old', 'planner'])
  assert.deepEqual(filterRows(rows, 'new').map((r) => r.name), ['Bash'])
  assert.deepEqual(filterRows(rows, 'no_owner').map((r) => r.name), ['old'])
  assert.equal(filterRows(rows, 'bogus').length, 4)
  assert.deepEqual(filterRows(null, 'shadow'), [])
})

test('the filter dropdown lists the fixed set with the server counts', () => {
  const o = filterOptions({ all: 4, shadow: 1, unused: 2 }, ['all', 'shadow', 'unused', 'new'])
  assert.deepEqual(o.map((x) => x.value), ['all', 'shadow', 'unused', 'new'])
  assert.equal(o[1].label, 'Shadow (not registered) (1)')
  assert.equal(o[3].label, FILTER_LABELS.new, 'no count known: the bare label')
  assert.equal(filterOptions(null, null).length, Object.keys(FILTER_LABELS).length)
})

test('cost and last seen are plain: unknown is a dash, never $0.00', () => {
  assert.equal(costText(null), '—'); assert.equal(costText(0), '$0.00'); assert.equal(costText(0.004), '< $0.01'); assert.equal(costText(12.345), '$12.35')
  assert.deepEqual(rows.map(lastSeenText), ['today', '3d ago', 'never', '40d ago'])
  assert.equal(lastSeenText({ idle_days: 1 }), 'yesterday')
})

test('Register calls the admin asset write; Withhold calls the withhold write for a shadow tool and is disabled with the reason for an agent', () => {
  const [reg, wh] = rowActions(rows[0], { isAdmin: true, registerNamespace: 'ns_default' })
  assert.equal(reg.enabled, true)
  assert.deepEqual(reg.request, { method: 'POST', path: '/api/admin/catalog/assets', body: { namespace_id: 'ns_default', kind: 'tool', name: 'Bash', description: 'Registered from traffic the proxy saw' } })
  assert.equal(wh.enabled, true); assert.equal(wh.label, 'Withhold')
  assert.deepEqual(wh.request, { method: 'POST', path: '/api/admin/catalog/registry/withhold', body: { kind: 'tool', name: 'Bash', namespace_id: 'ns_default', reason: 'Withheld from the registry: seen in traffic, not registered' } })
  const [, whAgent] = rowActions({ name: 'ghost', kind: 'agent', status: 'shadow' }, { isAdmin: true, registerNamespace: 'ns_default' })
  assert.equal(whAgent.enabled, false); assert.equal(whAgent.reason, WITHHOLD_REASON); assert.equal(whAgent.request, null)
  const [, whMcp] = rowActions({ name: 'srv', kind: 'mcp_server', status: 'shadow' }, { isAdmin: true, registerNamespace: 'ns_default' })
  assert.equal(whMcp.request.body.kind, 'mcp_server')
  const [r2, w2] = rowActions(rows[0], { isAdmin: false, registerNamespace: 'ns_default' })
  assert.equal(r2.enabled, false); assert.match(r2.reason, /admin/)
  assert.equal(w2.enabled, false); assert.match(w2.reason, /admin/); assert.equal(w2.request, null)
  const [, w3] = rowActions(rows[0], { isAdmin: true, registerNamespace: null })
  assert.equal(w3.enabled, false); assert.match(w3.reason, /schema/)
  const [r3] = rowActions(rows[0], { isAdmin: true, registerNamespace: null })
  assert.equal(r3.enabled, false); assert.match(r3.reason, /schema/)
})

test('Retire unregisters a tool or server, removes a registered agent, and explains an agent that has no registration', () => {
  const [tool] = rowActions(rows[2], { isAdmin: true })
  assert.equal(tool.id, 'retire'); assert.deepEqual(tool.request, { method: 'DELETE', path: '/api/account/tools/asset_b', body: null })
  const [agent] = rowActions(rows[3], { isAdmin: true })
  assert.equal(agent.enabled, false); assert.equal(agent.reason, RETIRE_AGENT_REASON); assert.equal(agent.request, null)
  const [reg] = rowActions({ ...rows[3], asset_id: 'asset_c' }, { isAdmin: true })
  assert.equal(reg.enabled, true); assert.deepEqual(reg.request, { method: 'DELETE', path: '/api/admin/catalog/registry/agents/asset_c', body: null })
  assert.equal(rowActions({ ...rows[3], asset_id: 'asset_c' }, { isAdmin: false })[0].enabled, false)
  assert.equal(rowActions(rows[1], { isAdmin: true }).length, 0, 'a used registered row has no button')
  assert.equal(rowActions(rows[2], { isAdmin: false })[0].enabled, false)
  assert.deepEqual(rowActions(null), [])
})

test('health tiles carry Rust values, "n of m" and the filter they open; nothing measured is a dash', () => {
  const m = (num, den, filter) => ({ num, den, pct: den ? Math.round((num / den) * 1000) / 10 : null, filter })
  const tiles = healthTiles({ owned: m(2, 3, 'no_owner'), classified: m(0, 0, 'unclassified'), under_policy: m(3, 3, 'no_policy'), used_30d: m(1, 3, 'unused'), shadow_count: 2 })
  assert.deepEqual(tiles.map((t) => t.key), ['owned', 'classified', 'under_policy', 'used_30d', 'shadow'])
  assert.deepEqual([tiles[0].value, tiles[0].sub, tiles[0].filter, tiles[0].warn], ['66.7%', '2 of 3', 'no_owner', true])
  assert.deepEqual([tiles[1].value, tiles[1].sub, tiles[1].warn], ['—', 'not measured', false])
  assert.equal(tiles[2].warn, false)
  assert.deepEqual([tiles[4].value, tiles[4].filter, tiles[4].warn], ['2', 'shadow', true])
  assert.deepEqual(healthTiles(null), [])
})

test('the health strip words Rust tiles and shows "Not recorded", never 0 or a good tone, for a tile with no data', () => {
  const tile = (key, label, o) => ({ key, label, recorded: true, num: 0, den: 0, pct: null, failing: 0, filter: 'x', ...o })
  const s = stripTiles({ tiles: [
    tile('owned', 'Owned', { num: 22, den: 25, pct: 88, failing: 3, filter: 'no_owner' }),
    tile('classified', 'Classified', { recorded: false, num: null, den: null, pct: null, failing: null, filter: 'unclassified' }),
    tile('used_30d', 'Used in 30 days', { recorded: false, num: null, den: null, filter: 'unused' }),
    tile('shadow', 'Shadow tools', { num: 3, failing: 3, filter: 'shadow' }),
    tile('under_policy', 'Under a policy', { num: 4, den: 4, pct: 100, failing: 0, filter: 'no_policy' }),
  ] })
  assert.deepEqual([s[0].value, s[0].sub, s[0].warn, s[0].filter], ['88%', '22 of 25', true, 'no_owner'])
  assert.deepEqual([s[1].value, s[1].warn, s[1].recorded], ['Not recorded', false, false])
  assert.equal(s[2].value, 'Not recorded'); assert.ok(s[2].sub.length > 10)
  assert.deepEqual([s[3].value, s[3].warn], ['3', true])
  assert.deepEqual([s[4].value, s[4].warn], ['100%', false])
  assert.equal(stripSummary(s), 'Owned 88% · Classified Not recorded · Shadow tools 3')
  assert.deepEqual(stripTiles(null), []); assert.deepEqual(stripTiles({}), [])
})

test('a health tile links to the same list with the filter; the query restores it', () => {
  assert.equal(filterHref('/context-catalog', 'shadow'), '/context-catalog?tab=agents-use&filter=shadow')
  assert.equal(filterHref('/context-catalog', 'all'), '/context-catalog')
  assert.equal(filterFromSearch('?tab=agents-use&filter=unused'), 'unused')
  assert.equal(filterFromSearch('?filter=nope'), 'all'); assert.equal(filterFromSearch(''), 'all')
})

test('sort keys put unknown cost and never-seen last when descending', () => {
  assert.ok(SORT.cost({ cost_usd: null }) < SORT.cost({ cost_usd: 0 }))
  assert.ok(SORT.last_seen({}) < SORT.last_seen({ last_seen_s: 1 }))
  assert.equal(SORT.name({ name: 'ABC' }), 'abc')
})

test('the scoped-out note says why only registrations are listed', () => {
  assert.match(trafficNote({ traffic: 'scoped_out' }), /organization-wide/)
  assert.equal(trafficNote({ traffic: 'shown' }), '')
})

test('effective policy chips: where a value comes from, never a guess, and the lock Rust resolved', () => {
  assert.equal(setByChip({ kind: 'asset', actor: 'root', at_s: 1_700_000_000 }).text, 'This asset · root · 2023-11-14')
  assert.equal(setByChip({ kind: 'default' }).text, 'Default, never changed')
  assert.equal(setByChip({ kind: 'grant', node: 'org_default', capped: true }).text, 'Grant at org_default · capped by the binding')
  assert.equal(setByChip({ kind: 'unavailable' }).text, 'Not available on this install')
  assert.equal(setByChip(null).icon, '◌')
  assert.equal(lockChip({ state: 'none', mandatory: false, overridable_to: null, text: 'No lock: x' }).text, 'No lock')
  assert.equal(lockChip(null).text, 'No lock')
  assert.deepEqual(lockChip({ state: 'set', mandatory: true, node_name: 'Acme', text: 'Locked' }), { icon: '■', text: 'Mandatory by Acme', tone: 'bad', title: 'Locked' })
  assert.equal(lockChip({ state: 'set', mandatory: false, overridable_to: 'namespace' }).text, 'Overridable to namespace')
  assert.equal(lockChip({ state: 'not_applicable' }).text, 'Not lockable')
  assert.deepEqual([policyValueText(null), policyValueText(''), policyValueText('prod')], ['Not set', 'Not set', 'prod'])
})

test('the Context catalog page has the wireframe tabs in order and opens on Actions', () => {
  assert.deepEqual(browseTabs().map((t) => t.label).slice(0, 3), ['Actions', 'What my agents use', 'Policy'])
  assert.deepEqual(browseTabs().map((t) => t.id), ['actions', 'agents-use', 'policy', 'explorer'])
  for (const m of ['local', '', undefined, 'shared']) assert.equal(browseDefaultTab(m), 'actions')
})

test('a shadow chip is red and an unused one amber, as in the wireframe', () => {
  assert.equal(statusChip({ status: 'shadow' }).tone, 'bad'); assert.equal(statusChip({ status: 'unused' }).tone, 'warn'); assert.equal(statusChip({ status: 'registered' }).tone, 'ok')
})

test('filter pills follow the wireframe order and carry the counts', () => {
  const p = filterPills({ all: 9, shadow: 3, unused: 2, new: 1 }, ['all', 'shadow', 'unused', 'new'])
  assert.deepEqual(p.map((o) => o.value), ['all', 'shadow', 'unused', 'new'])
  assert.equal(p[1].label, 'Shadow (not registered) (3)')
})

test('policy assets are the registered rows, once each, by name', () => {
  const a = policyAssets([{ name: 'b', kind: 'tool', asset_id: 'x' }, { name: 'a', kind: 'agent', asset_id: 'y' }, { name: 'dup', asset_id: 'x' }, { name: 'shadow', kind: 'tool' }])
  assert.deepEqual(a.map((r) => r.id), ['y', 'x']); assert.deepEqual(policyAssets(null), [])
  assert.ok(REGISTRY_NOTE.includes('shadow row'))
})

test('tile mark: dash with no data, cross when failing, tick when fine', () => {
  assert.equal(tileMark({ recorded: false }), '–'); assert.equal(tileMark({ recorded: true, warn: true }), '✕')
  assert.equal(tileMark({ recorded: true, warn: false }), '✓'); assert.equal(tileMark(null), '–')
})

test('Request exception shows only where a lock covers the setting; the form becomes the endpoint body', () => {
  assert.equal(canRequestException({ lock: { state: 'set' } }), true)
  assert.equal(canRequestException({ lock: { state: 'none' } }), false)
  assert.equal(canRequestException(null), false)
  const now = 1_700_000_000_000
  assert.equal(expiresFromDays(7, now), 1_700_000_000 + 7 * 86400)
  for (const bad of [0, -1, 366, 1.5, '', 'x', null]) assert.equal(expiresFromDays(bad, now), null, String(bad))
  assert.deepEqual(exceptionBody('asset_a', 'owner', '  handover ', '14', now), { asset_id: 'asset_a', key: 'owner', reason: 'handover', expires_s: 1_700_000_000 + 14 * 86400 })
})

test('Edit sends one governance change; an empty owner or environment clears it; the status key is `status`', () => {
  assert.deepEqual(editRequest('asset_a', 'owner', 'ana', ' reviewed '), { method: 'PATCH', path: '/api/admin/catalog/assets/asset_a/governance', body: { owner: 'ana', reason: 'reviewed' } })
  assert.equal(editRequest('asset_a', 'owner', '', 'r').body.owner, null)
  assert.equal(editRequest('asset_a', 'environment', '', 'r').body.environment, null)
  assert.deepEqual(editRequest('asset_a', 'governance_status', 'quarantined', 'r').body, { status: 'quarantined', reason: 'r' })
  assert.equal(editRequest('asset_a', 'risk_class', '', 'r').body.risk_class, '')
})

test('exception chips carry an icon and words; an admin decides pending and revokes approved only', () => {
  for (const s of ['pending', 'approved', 'denied', 'revoked', 'expired']) { const c = exceptionChip({ state: s }); assert.ok(c.icon && c.text.length > 3, s) }
  assert.equal(exceptionChip(null).text, 'Unknown')
  assert.deepEqual(exceptionActions({ state: 'pending' }, true), ['approve', 'deny'])
  assert.deepEqual(exceptionActions({ state: 'approved' }, true), ['revoke'])
  assert.deepEqual(exceptionActions({ state: 'denied' }, true), [])
  assert.deepEqual(exceptionActions({ state: 'pending' }, false), [])
})

const LEVELS = { selected: 'cat_a', levels: [
  { level: 'org', label: 'Organization', nodes: [{ id: 'org_default', name: 'Acme', subtitle: '12 assets in 3 namespaces', readable: true }] },
  { level: 'catalog', label: 'Catalog', nodes: [{ id: 'cat_a', name: 'Finance', subtitle: '7 assets in 2 namespaces', readable: true }] },
  { level: 'namespace', label: 'Namespace', nodes: [{ id: 'ns_p', name: 'Payroll', subtitle: 'Browse only', readable: false }] }] }

test('the level picker groups the levels and words each node with its subtitle', () => {
  const g = levelGroups(LEVELS)
  assert.deepEqual(g.map((x) => x.label), ['Organization', 'Catalog', 'Namespace'])
  assert.equal(g[0].options[0].label, 'Acme — 12 assets in 3 namespaces')
  assert.equal(g[2].options[0].readable, false)
  assert.deepEqual(levelGroups(null), [])
  assert.deepEqual(selectedLevel(LEVELS), { id: 'cat_a', level: 'catalog', name: 'Finance', subtitle: '7 assets in 2 namespaces', line: 'Finance: 7 assets in 2 namespaces' })
  assert.equal(selectedLevel({ selected: 'zzz', levels: [] }), null)
  assert.equal(selectedLevel(null), null)
})

test('the node lives in the address: a well-formed id is read, the organization drops it, the rest of the query stays', () => {
  assert.equal(nodeFromSearch('?node=cat_a1&tab=policy'), 'cat_a1')
  assert.equal(nodeFromSearch('?node=bad id'), ''); assert.equal(nodeFromSearch('?node=asset_1'), ''); assert.equal(nodeFromSearch(''), '')
  assert.equal(withNode('?tab=policy', 'cat_a'), '?tab=policy&node=cat_a')
  assert.equal(withNode('?tab=policy&node=cat_a', 'org_default'), '?tab=policy')
  assert.equal(withNode('?node=cat_a', ''), '')
  assert.equal(withNode('?node=cat_a', 'ns_b'), '?node=ns_b')
})

test('the roll-up table words Rust rows: child level, tile percentages, severity with an icon, the impact sentence', () => {
  assert.equal(rollupView(null), null)
  const v = rollupView({ child_level: 'catalog', node: { id: 'org_default' }, unattributed: { shadow: 2 }, rows: [
    { id: 'cat_a', name: 'Finance', level: 'catalog', subtitle: '8 assets in 2 namespaces', severity: 'medium', impact: { summary: '5 of 8 assets need attention · 1,204 calls in 30 days' },
      tiles: [{ key: 'owned', label: 'Owned', recorded: true, pct: 50 }, { key: 'used_30d', label: 'Used in 30 days', recorded: false, pct: null }] }] })
  assert.equal(v.childLabel, 'Catalog')
  assert.deepEqual(v.rows[0].tiles.map((t) => t.text), ['50%', 'Not recorded'])
  assert.equal(v.rows[0].severity.text, 'Medium'); assert.ok(v.rows[0].severity.icon)
  assert.equal(v.rows[0].impact, '5 of 8 assets need attention · 1,204 calls in 30 days')
  assert.match(v.note, /2 unregistered names/)
  assert.equal(rollupView({ child_level: 'asset', rows: [], unattributed: { shadow: 1 } }).note.startsWith('1 unregistered name seen'), true)
  for (const s of ['high', 'medium', 'low', 'ok', 'unknown', 'none']) assert.ok(severityChip(s).icon && severityChip(s).text, s)
  assert.equal(severityChip('weird').text, 'Nothing registered')
})

test('a tile link keeps the chosen node', () => {
  assert.equal(filterHref('/context-catalog', 'shadow', 'cat_a'), '/context-catalog?tab=agents-use&filter=shadow&node=cat_a')
  assert.equal(filterHref('/context-catalog', 'all', 'cat_a'), '/context-catalog?node=cat_a')
  assert.equal(filterHref('/context-catalog', 'shadow'), '/context-catalog?tab=agents-use&filter=shadow')
})

test('a node-scoped health strip says why Shadow is not recorded', () => {
  const t = stripTiles({ attributed_only: true, tiles: [{ key: 'shadow', label: 'Shadow tools', recorded: false, filter: 'shadow' }] })
  assert.match(t[0].sub, /no catalog/)
  assert.equal(t[0].value, 'Not recorded')
})
