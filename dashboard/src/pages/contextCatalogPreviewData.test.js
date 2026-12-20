import test from 'node:test'
import assert from 'node:assert/strict'
import {
  ASSETS, KINDS, CLASSES, assetById, effectiveClass, filterByLevel, searchAssets, buildTree, classificationStats, visibleAt,
} from './contextCatalogPreviewData.js'

test('sample data is well formed: kinds, classes, dependencies resolve', () => {
  for (const x of ASSETS) {
    assert.ok(KINDS.includes(x.kind), x.id)
    assert.ok(x.class === null || CLASSES.includes(x.class), x.id)
    for (const d of x.deps) assert.ok(assetById(d), `${x.id} -> ${d}`)
  }
  assert.equal(new Set(ASSETS.map(x => x.id)).size, ASSETS.length)
})

test('an agent takes the strictest class of its dependencies', () => {
  const e = effectiveClass(assetById('support-triage'))
  assert.equal(e.cls, 'restricted')
  assert.equal(e.via.id, 'payments-ledger')
  assert.equal(effectiveClass(assetById('kb-search')).via, null)
})

test('level filter narrows the sample and hides assets the viewer cannot see', () => {
  const n = (l) => filterByLevel(ASSETS, l).length
  assert.equal(n('org'), ASSETS.length)
  assert.ok(n('department') < n('org'))
  assert.ok(n('workspace') < n('org'))
  assert.ok(n('me') < n('department'))
  assert.equal(visibleAt(assetById('bank-feed-mcp'), 'department'), false)
  assert.equal(visibleAt(assetById('bank-feed-mcp'), 'org'), true)
})

test('search, tree and stats agree', () => {
  assert.deepEqual(searchAssets(ASSETS, 'unowned').map(x => x.id).sort(), ['refund-faq', 'wire-approval-policy'])
  assert.equal(searchAssets(ASSETS, '  ').length, ASSETS.length)
  const tree = buildTree(filterByLevel(ASSETS, 'org'))
  assert.equal(tree.reduce((s, d) => s + d.count, 0), ASSETS.length)
  const s = classificationStats(ASSETS)
  assert.equal(s.unclassified, 2)
  assert.equal(s.unowned, 2)
  assert.ok(s.agentsOnRestricted.some(x => x.id === 'support-triage'))
})
