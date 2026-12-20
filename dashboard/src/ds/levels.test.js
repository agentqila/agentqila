import test from 'node:test'
import assert from 'node:assert/strict'
import { levelLabel, withLevelNames, LEVEL_NAMES, LEVEL_HINTS } from './levels.js'
import { fieldRows, FIELDS } from './clientsEditor.js'

test('a level reads as a word with the level as secondary text', () => {
  assert.deepEqual(['O0', 'O1', 'O2', 'O3'].map(levelLabel), ['None (O0)', 'Light (O1)', 'Standard (O2)', 'Aggressive (O3)'])
  assert.equal(levelLabel('custom'), 'custom'); assert.equal(levelLabel(null), '')
  assert.equal(withLevelNames('a level scores higher than O0'), 'a level scores higher than None (O0)')
  assert.equal(withLevelNames('compression levels O0 to O3'), 'compression levels None (O0) to Aggressive (O3)')
  assert.equal(Object.keys(LEVEL_NAMES).length, 4)
})

test('the client profile level select shows the words, keeping the O value', () => {
  const level = FIELDS.find((f) => f.key === 'level')
  const rows = fieldRows(level, { level: [{ value: 'O0', label: 'O0' }, { value: 'O2', label: 'O2' }] }, 'O2')
  const o2 = rows.find((r) => r.value === 'O2')
  assert.ok(o2 && /Standard/.test(o2.label) && /O2/.test(o2.label))
})

test('the level hints say what happens to large tool output (docs/compression.md)', () => {
  assert.match(LEVEL_HINTS.O0, /tool output kept whole/i)
  assert.match(LEVEL_HINTS.O1, /cut to 6,000 tokens/i)
  assert.match(LEVEL_HINTS.O2, /folds/i)
  assert.match(LEVEL_HINTS.O3, /half/i)
})
