import test from 'node:test'
import assert from 'node:assert/strict'
import { buildTree, mergeTree, displayName } from './scopeTree.js'

test('a folder with no name, or only its generated id, reads as Unnamed <kind>; the id is kept', () => {
  assert.deepEqual(displayName('department', 'dep_2b99350e0db1', ''), { name: 'Unnamed department', unnamed: true })
  assert.deepEqual(displayName('department', 'dep_2b99350e0db1', 'dep_2b99350e0db1'), { name: 'Unnamed department', unnamed: true })
  assert.deepEqual(displayName('workspace', 'ws_ab12cd34ef', null), { name: 'Unnamed workspace', unnamed: true })
  assert.deepEqual(displayName('department', 'dep_x1', 'General'), { name: 'General', unnamed: false })
  // a real name that happens to equal a short slug id is a name
  assert.deepEqual(displayName('workspace', 'eng-prod', 'eng-prod'), { name: 'eng-prod', unnamed: false })
})

test('buildTree and mergeTree keep the display name stable, and the raw name round-trips', () => {
  const nodes = [
    { id: 'org', kind: 'org', name: 'Acme', parent_id: null },
    { id: 'dep_2b99350e0db1', kind: 'department', name: 'dep_2b99350e0db1', parent_id: 'org', selectable: false },
    { id: 'dep_general', kind: 'department', name: 'General', parent_id: 'org' },
  ]
  const t = buildTree(nodes)
  assert.equal(t.byId.dep_2b99350e0db1.name, 'Unnamed department')
  assert.equal(t.byId.dep_2b99350e0db1.unnamed, true)
  assert.equal(t.byId.dep_2b99350e0db1.canOpen, false)   // locked is the server's selectable:false, not the name
  assert.equal(t.byId.dep_general.name, 'General')
  const m = mergeTree(t, [{ id: 'ws_1', kind: 'workspace', name: 'W', parent_id: 'dep_general' }])
  assert.equal(m.byId.dep_2b99350e0db1.name, 'Unnamed department')
  assert.equal(m.byId.dep_2b99350e0db1.rawName, 'dep_2b99350e0db1')
})
