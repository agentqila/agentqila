// Collapsed by default on the Govern landing (Cost > Savings): the lists and charts are folded sections with a headline count and a
// remembered open state, like the Overview and the Runs charts. The Savings headline tiles and the stage table stay open.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const src = readFileSync(fileURLToPath(new URL('../pages/Compression.jsx', import.meta.url)), 'utf8')

test('the Savings charts and lists are folded with a count and a remembered state', () => {
  for (const id of ['comp-trend', 'comp-agents', 'comp-runs-behind']) {
    const m = new RegExp(`<Collapsible[^>]*testid="${id}"[^>]*>`).exec(src)
    assert.ok(m, `${id} is a Collapsible`)
    assert.match(m[0], /defaultOpen=\{false\}/, `${id} folded by default`)
    assert.match(m[0], /\bremember\b/, `${id} remembers its state`)
  }
  assert.equal((src.match(/<Collapsible /g) || []).length, (src.match(/<\/Collapsible>/g) || []).length, 'every fold is closed')
  assert.match(src, /testid="comp-agents"[^>]*count=/, 'the by-agent fold shows its count while closed')
})

test('what answers the question first stays open: headline tiles and the stage table are not folded', () => {
  assert.doesNotMatch(src, /<Collapsible[^>]*testid="comp-tokens"/)
  assert.match(src, /<StageTable rows=\{rows\}/)
})
