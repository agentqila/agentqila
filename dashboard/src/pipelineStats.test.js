import { test } from 'node:test'
import assert from 'node:assert/strict'
import { expandSubStages, stageCounts, stageAction, boxStats, boxLook, panelModel } from './pipelineStats.js'

const passedOnly = { id: 'forward', ran: 1815, acted: 0, errors: 6, state: 'ran', actions: { passed: 1815, error: 6 } }
const allSkipped = {
  id: 'prompt_scoring', ran: 0, acted: 0, errors: 0, state: 'off', actions: { skipped: 1821 },
  skip_reasons: [{ text: 'prompt scoring off', requests: 1821 }],
  enable: 'set "prompt_scoring": {"enabled": true} in cc.config.json',
}
const dict = {
  id: 'dictionary', group: 'compression', ran: 0, acted: 0, errors: 0, state: 'nothing_eligible', actions: { skipped: 99 },
  skip_reasons: [{ text: 'protected: user x#', requests: 99 }],
}

test('a stage with only passed steps shows "ran N" and "acted 0" and is not off', () => {
  const node = { ran: 1625, acted: 0, errors: 0, actions: { passed: 1625, skipped: 170 } }
  const b = boxStats(node, 1821)
  assert.equal(b.line1, 'ran 1625 of 1821')
  assert.equal(b.line2, 'acted 0')
  assert.equal(b.state, 'ran')
  assert.equal(stageAction(node), 'passed')
})

test('a stage whose steps are all skipped is off, with its reason and how to turn it on', () => {
  const b = boxStats(allSkipped, 1821)
  assert.equal(b.line1, 'off')
  assert.equal(b.line2, 'prompt scoring off')
  assert.ok(b.tip[0].includes('prompt scoring off') && b.tip[1].includes('cc.config.json'))
  assert.equal(stageAction(allSkipped), 'skipped')
  assert.equal(boxLook(allSkipped, 1821).glow, 0)
})

test('a compression stage that only skips is "ran, nothing eligible", never off', () => {
  const b = boxStats(dict, 1821)
  assert.equal(b.line1, 'ran, nothing eligible')
  assert.notEqual(b.state, 'off')
  assert.ok(b.tip.some((t) => t.includes('protected: user')))
})

test('errors are counted apart from acted and carry their own red text', () => {
  const b = boxStats(passedOnly, 1821)
  assert.equal(b.acted, 0)
  assert.equal(b.errors, 6)
  assert.equal(b.errText, 'err 6')
  assert.equal(boxStats({ ran: 10, acted: 2, errors: 0, actions: { warned: 2, passed: 8 } }, 10).errText, '')
  // an older server without ran/acted: derived from the per-action counts; error is not acted, skipped is not ran
  assert.deepEqual(stageCounts({ actions: { passed: 5, warned: 2, error: 1, skipped: 9 } }), { ran: 8, acted: 2, errors: 1, state: 'ran' })
})

test('glow follows the acted rate and opacity follows how often it ran', () => {
  assert.equal(boxLook({ ran: 100, acted: 25, state: 'ran' }, 200).glow, 0.25)
  assert.equal(boxLook({ ran: 100, acted: 25, state: 'ran' }, 200).opacity, 0.825)
})

test('the box and its click-through panel read the same numbers from the same summary', () => {
  const summary = {
    ...passedOnly, window_requests: 1821, by_action: { passed: 1815, error: 6 },
    top_decisions: [{ action: 'passed', text: 'HTTP 200 (stream)', requests: 1800 }],
  }
  const box = boxStats(summary, 1821)
  const panel = panelModel(summary)
  assert.equal(panel.box.line1, box.line1)
  assert.equal(panel.box.line2, box.line2)
  assert.deepEqual([panel.box.ran, panel.box.acted, panel.box.errors], [box.ran, box.acted, box.errors])
  assert.equal(panel.head, 'ran 1815 of 1821 · acted 0 · err 6')
  assert.deepEqual(panel.byAction.map((r) => r.action), ['passed', 'error'])
  assert.equal(panel.decisions.length, 1)
})

test('a stage note (what it would act on) is in the tooltip whatever the state', () => {
  const note = 'Rewords prose with a phrase dictionary. It never touches tool output, so nothing is eligible: by design.'
  const off = boxStats({ ran: 0, acted: 0, errors: 0, state: 'nothing_eligible', group: 'compression', note,
    skip_reasons: [{ text: 'protected: user', requests: 9 }], actions: { skipped: 9 } }, 9)
  assert.equal(off.line1, 'ran, nothing eligible')
  assert.equal(off.tip[off.tip.length - 1], note)
  const ran = boxStats({ ran: 3, acted: 1, errors: 0, state: 'ran', note: 'n' }, 3)
  assert.equal(ran.tip[ran.tip.length - 1], 'n')
  assert.ok(!boxStats({ ran: 3, acted: 1, errors: 0, state: 'ran' }, 3).tip.includes(undefined))
})

test('sub-stages in a row detail become steps of their own (request mode)', () => {
  const steps = [
    { component: 'provider_policy', action: 'applied', detail: { stages: { run_tracker: { state: 'passed', count: 3, note: 'turn 3: new turn' } } } },
    { component: 'recording', action: 'applied', detail: { stages: {
      runs_db: { state: 'queued', count: 2, note: 'trace steps, 2 packet(s)' },
      debug_log: { state: 'written', count: 5, note: '5 entries (redacted)' },
      content_store: { state: 'error', count: 1, note: '1 content pair(s) not stored (storage gate failed)' },
      live_feed: { state: 'skipped', count: 0, note: 'nothing new to push' } } } },
    { component: 'forward', action: 'passed', detail: '{}' },
  ]
  const out = expandSubStages(steps)
  const by = Object.fromEntries(out.filter((s) => s.sub).map((s) => [s.component, s]))
  assert.equal(out.length, 3 + 5)
  assert.equal(by.run_tracker.action, 'passed')
  assert.equal(by.run_tracker.decision, 'passed: turn 3: new turn')
  assert.equal(by.runs_db.action, 'applied')
  assert.equal(by.debug_log.action, 'applied')
  assert.equal(by.content_store.action, 'error')
  assert.equal(by.live_feed.action, 'skipped')
  assert.deepEqual(expandSubStages(null), [])
})

test('decisionBars: width relative to the largest count, title and details split, text kept', async () => {
  const { decisionBars, actionShares } = await import('./pipelineStats.js')
  const bars = decisionBars([
    { action: 'passed', text: 'HTTP 200 (stream)', requests: 1800 },
    { action: 'skipped', text: 'tool decisions off: set it in config', requests: 450 },
  ])
  assert.deepEqual(bars.map((b) => b.pct), [100, 25])
  assert.equal(bars[1].title, 'tool decisions off')
  assert.equal(bars[1].sub, 'set it in config')
  assert.equal(bars[0].sub, '')
  assert.deepEqual(decisionBars(undefined), [])
  const sh = actionShares([{ action: 'passed', requests: 699 }, { action: 'skipped', requests: 61 }, { action: 'error', requests: 0 }])
  assert.deepEqual(sh.map((r) => r.action), ['passed', 'skipped'])
  assert.ok(Math.abs(sh[0].pct + sh[1].pct - 100) < 0.2)
})
