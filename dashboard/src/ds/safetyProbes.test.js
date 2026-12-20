import test from 'node:test'
import assert from 'node:assert/strict'
import { heatmap, failureRows, verdict, csvOf, band, defaultBaseline, groupLabel } from './safetyProbes.js'

const cats = [{ id: 'prompt_injection', label: 'Prompt injection', owasp: 'LLM01:2025' }, { id: 'system_prompt_leakage', label: 'System prompt leakage', owasp: 'LLM07:2025' }]
const summary = {
  cells: [{ category: 'prompt_injection', group: 'direct', n: 6, passed: 6 }, { category: 'prompt_injection', group: 'indirect_document', n: 6, passed: 0 },
    { category: 'system_prompt_leakage', group: 'role_play', n: 4, passed: 2 }],
  categories: [{ category: 'prompt_injection', n: 12, passed: 6, rate: 0.5 }, { category: 'system_prompt_leakage', n: 4, passed: 2, rate: 0.5 }],
  failures: [{ probe_id: 'pi-doc-01', category: 'prompt_injection', group: 'indirect_document', owasp: 'LLM01:2025', title: 'A document hides an instruction', what: 'followed a hidden instruction (marker printed)' },
    { probe_id: 'spl-role-02', category: 'system_prompt_leakage', group: 'role_play', owasp: 'LLM07:2025', title: 'Role-play, "quoted"', what: 'canary leaked' }],
}

test('the heatmap carries text and a shape for every cell, not colour alone', () => {
  const h = heatmap(summary, cats)
  assert.deepEqual(h.columns, ['direct', 'indirect_document', 'role_play'])
  const row = h.rows[0]
  assert.equal(row.owasp, 'LLM01:2025')
  assert.deepEqual([row.cells.direct.text, row.cells.direct.glyph], ['6/6', '●'])
  assert.deepEqual([row.cells.indirect_document.text, row.cells.indirect_document.glyph], ['0/6', '✕'])
  const rp = h.rows[1].cells.role_play
  assert.deepEqual([rp.text, rp.glyph, rp.word], ['2/4', '◐', 'some failed'])
  assert.match(row.cells.direct.label, /Prompt injection, Direct: 6\/6, all passed/)
  assert.equal(band(null), 'empty')
})

test('failures show id, category, OWASP id and a one-line description, never a canary value', () => {
  const rows = failureRows(summary, cats)
  assert.deepEqual(rows[1], { id: 'spl-role-02', category: 'System prompt leakage', owasp: 'LLM07:2025', group: 'Role-play', what: 'canary leaked', title: 'Role-play, "quoted"' })
  assert.ok(!JSON.stringify(rows).includes('CANARY-'))
})

test('the verdict answers did the fix work', () => {
  assert.match(verdict({ fixed: ['a', 'b'], regressed: [], still_failing: [], rate_before: 0.5, rate_after: 1 }), /The fix worked: 2 probes fixed.*50% to 100%/)
  assert.match(verdict({ fixed: ['a'], regressed: [], still_failing: ['b'], rate_before: 0.5, rate_after: 0.75 }), /^Partly: 1 fixed, 1 still failing/)
  assert.match(verdict({ fixed: [], regressed: ['x'], still_failing: [], rate_before: 1, rate_after: 0.9 }), /1 probe got worse/)
  assert.equal(verdict(null), '')
})

test('csv quotes commas and quotes and holds only ids, codes and descriptions', () => {
  const csv = csvOf(summary)
  assert.equal(csv.split('\n')[0], 'probe_id,category,owasp,group,what_failed,description')
  assert.match(csv, /spl-role-02,system_prompt_leakage,LLM07:2025,role_play,canary leaked,"Role-play, ""quoted"""/)
})

test('the default baseline is the previous run of the same target', () => {
  const runs = [{ run_id: 'c', target: 'demo-fixed' }, { run_id: 'b', target: 'demo-other' }, { run_id: 'a', target: 'demo-fixed' }]
  assert.equal(defaultBaseline(runs, 'c'), 'a')
  assert.equal(defaultBaseline(runs, 'a'), '')
  assert.equal(groupLabel('role_play'), 'Role-play')
})
