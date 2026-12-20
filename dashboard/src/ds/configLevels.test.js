import test from 'node:test'
import assert from 'node:assert/strict'
import { CONFIG_LEVELS, sourceLabel, levelItems, matrixRows, fileItems, levelCounts, LEVEL_ORDER_TEXT, LEVEL_REASON } from './configLevels.js'

const items = [
  { label: 'Debug mode', level: 'Instance', source: 'env var' }, { label: 'Budgets', level: 'Namespace', source: 'UI (stored in the database)' },
  { label: 'Guard rules in the file', level: 'Instance', source: 'cc.config.json' }, { label: 'Guard settings', level: 'Org', source: 'default' },
]

test('config levels: the real hierarchy in order, counts only where the backend reports settings', () => {
  assert.deepEqual(CONFIG_LEVELS.map((l) => l.label), ['Instance', 'Organization', 'Account', 'Department', 'Workspace', 'Catalog', 'Namespace', 'Agent'])
  assert.ok(LEVEL_REASON.Department && LEVEL_REASON.Workspace && LEVEL_REASON.Catalog && LEVEL_REASON.Agent)
  assert.match(LEVEL_ORDER_TEXT, /Organization .*> Department > Workspace > Catalog > Namespace/)
  assert.deepEqual(levelCounts(items), { Instance: 2, Org: 1, Account: 0, Department: 0, Workspace: 0, Catalog: 0, Namespace: 1, Agent: 0 })
  assert.equal(levelItems(items, 'Catalog').length, 0)
  assert.match(LEVEL_ORDER_TEXT, /ceiling/)
})

test('config levels: source labels, file-locked items and an honest matrix', () => {
  assert.equal(sourceLabel('cc.config.json'), 'Locked by cc.config.json')
  assert.equal(sourceLabel('env var'), 'Set by environment variable')
  assert.equal(sourceLabel('default'), 'Default (not set)')
  assert.equal(fileItems(items).length, 1)
  const m = matrixRows(items)
  assert.equal(m.length, 4)
  assert.deepEqual(m[1].cells, ['not declared', 'not declared', 'not declared', 'not declared', 'not declared', 'not declared', 'Sets here', 'not declared'])
  assert.deepEqual(matrixRows(null), [])
})
