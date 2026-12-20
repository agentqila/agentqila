import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './evaluationJudging.js'

test('panelGroups lists the figures under the group the server gave and carries tone, bar and the banner', () => {
  const body = {
    panel: { banner: { reason: 'Judging is in metadata mode, so no session content is scored.', to: '/settings/evaluation', link_label: 'Settings > Evaluation' }, empty_line: 'e' },
    metrics: [
      { metric: 'tool_success', label: 'Tool success', value: 0.95, n: 10, basis: 'mechanical', group: 'measured', tone: 'green', bar_pct: 95, drill_to: '/runs', definition: 'd' },
      { metric: 'plan_adherence', label: 'Plan adherence', value: null, n: 0, basis: 'judged', group: 'needs_content', reason: 'long sentence' },
      { metric: 'no_rework', label: 'No rework loops', value: null, n: 0, basis: 'heuristic', group: 'not_recorded', reason: 'none', produced_by: 'the monitor' },
    ],
  }
  const g = v.panelGroups(body, ['tool_success', 'plan_adherence', 'no_rework'])
  assert.deepEqual(g.measured.map(r => r.key), ['tool_success'])
  assert.deepEqual(g.needsContent.map(r => r.key), ['plan_adherence'])
  assert.deepEqual(g.notRecorded.map(r => r.key), ['no_rework'])
  assert.equal(g.measured[0].tone, 'green')
  assert.equal(g.measured[0].to, '/runs')
  assert.equal(g.banner.to, '/settings/evaluation')
  assert.equal(g.empty, false)
})

test('nothing measured gives the one friendly line, and a figure with no data never has a tone', () => {
  const g = v.panelGroups({ panel: { empty_line: 'Nothing is measured yet.' }, metrics: [{ metric: 'tool_success', value: null, n: 0, basis: 'mechanical', group: 'not_recorded', tone: 'green' }] }, ['tool_success'])
  assert.equal(g.empty, true)
  assert.equal(g.emptyLine, 'Nothing is measured yet.')
  assert.equal(g.notRecorded[0].tone, null)
})

test('an older server without groups still sorts figures by whether they have data', () => {
  const g = v.panelGroups({ metrics: [{ metric: 'a', value: 0.5, n: 3, basis: 'mechanical' }, { metric: 'b', value: null, n: 0, basis: 'mechanical' }] }, ['a', 'b'])
  assert.equal(g.measured.length, 1)
  assert.equal(g.notRecorded.length, 1)
})

test('tone class and the hover text', () => {
  assert.equal(v.toneClass('red'), 'bg-rose-400')
  assert.equal(v.toneClass(null), 'bg-gray-600')
  const r = v.agenticRow({ metric: 'tool_success', value: 0.9, n: 4, basis: 'mechanical', definition: 'Share that did not fail.', drill_note: 'Per run there.' })
  const h = v.rowHover(r)
  assert.ok(h.includes('Share that did not fail.') && h.includes('Basis: mechanical') && h.includes('Per run there.'))
})
