import test from 'node:test'
import assert from 'node:assert/strict'
import { etaModel, etaByRun, liveSummary, fmtClock, fmtApprox, fmtRange, fmtAt, recordText, unavailableReason, ETA_TIP, RUN_POLL_MS, LIST_POLL_MS } from './eta.js'

const EST = {
  run_id: 'r1', state: 'estimate', activity: 'computing', elapsed_active_s: 250, idle_s: 8, last_activity: 1e9,
  p10_s: 240, p50_s: 660, p90_s: 1020, interval_shown: true, group: 'subagent / claude_code / general-purpose', n: 399, survivors: 200,
  min_n: 30, confidence: 'high', track_record: { right: 31, of: 40 }, coverage: 0.775,
}

test('eta: formats elapsed time exactly and remaining time roughly', () => {
  assert.equal(fmtClock(250), '4m 10s')
  assert.equal(fmtClock(3900), '1h 05m')
  assert.equal(fmtClock(-1), '-')
  assert.equal(fmtClock(NaN), '-')
  assert.equal(fmtApprox(30), '<1 min')
  assert.equal(fmtApprox(660), '11 min')
  assert.equal(fmtApprox(9000), '2.5 h')
  assert.equal(fmtApprox(400000), '4.6 d')
  assert.equal(fmtRange(240, 1020), '4-17 min')
  assert.equal(fmtRange(30, 1020), '<1 min-17 min')
  assert.equal(fmtRange(240, 20000), '4 min-5.6 h')
  assert.equal(fmtRange(null, 5), '')
  assert.match(fmtAt(1e9), /^\d\d:\d\d$/)
  assert.equal(fmtAt(0), '-')
})

test('eta: an estimate with a held range shows the range, the basis and the track record', () => {
  const m = etaModel(EST)
  assert.equal(m.state, 'estimate')
  assert.equal(m.tone, 'ok')
  assert.equal(m.label, '~11 min left (4-17 min)')
  assert.match(m.detail, /Running 4m 10s active\. Likely about 11 min more \(80% range 4-17 min\)/)
  assert.match(m.basis, /Based on 399 similar runs \(subagent \/ claude_code \/ general-purpose\)/)
  assert.equal(m.record, 'Right 31 of 40 past checks on recent runs.')
  assert.equal(m.confidence, 'High confidence')
  assert.equal(m.noData, null)
})

test('eta: a group outside the band shows no range and says why', () => {
  const m = etaModel({ ...EST, interval_shown: false, p10_s: null, p90_s: null, confidence: 'low', track_record: { right: 141, of: 215 } })
  assert.equal(m.label, 'Rough: ~11 min left?')   // running-now-v3: no calibrated range = spread unknown = rough
  assert.match(m.detail, /no calibrated range/)
  assert.match(m.record, /Right 141 of 215 past checks: outside the 75-85% we require, so no range is shown/)
  assert.equal(m.confidence, 'Low confidence')
  assert.match(recordText({ state: 'estimate', track_record: null }), /Not enough past checks/)
})

test('eta: maybe waiting freezes the countdown', () => {
  const m = etaModel({ ...EST, state: 'maybe_waiting', activity: 'maybe_waiting', idle_s: 200 })
  assert.equal(m.tone, 'warn')
  assert.equal(m.label, 'Maybe waiting · ~11 min left, paused')
  assert.match(m.detail, /Silent for 3m 20s/)
  assert.match(m.detail, /frozen/)
})

test('eta: waiting shows since when and never a countdown', () => {
  const w = etaModel({ run_id: 'r', state: 'waiting', activity: 'waiting', elapsed_active_s: 250, idle_s: 700, last_activity: 1e9, p50_s: null })
  assert.match(w.label, /^No activity since \d\d:\d\d$/)
  assert.match(w.detail, /No countdown/)
  assert.doesNotMatch(w.label + w.detail, /left|more/)
  const s = etaModel({ run_id: 'r', state: 'waiting_on_subagent', activity: 'waiting', elapsed_active_s: 250, idle_s: 700, longest_child_s: 600 })
  assert.equal(s.label, 'Waiting on sub-agent')
  assert.match(s.detail, /Longest sub-agent: about 10 min left/)
})

test('eta: not enough history names the count; a run past all history says so; both point at the register', () => {
  const m = etaModel({ run_id: 'r', state: 'not_enough_history', activity: 'computing', reason: 'few_runs', n: 6, min_n: 30, elapsed_active_s: 60 })
  assert.equal(m.label, 'Not enough history (6 of 30)')
  assert.equal(m.noData, 'eta-history')
  assert.match(m.detail, /Only 6 finished runs of this kind are on record; an estimate needs 30/)
  assert.match(etaModel({ run_id: 'r', state: 'not_enough_history', reason: 'few_runs', n: 1, min_n: 30 }).detail, /Only 1 finished run of this kind is on record/)
  assert.match(m.detail, /Main sessions have no natural end/)
  const p = etaModel({ run_id: 'r', state: 'not_enough_history', reason: 'past_history', n: 399, elapsed_active_s: 99999 })
  assert.equal(p.label, 'Longer than any similar run')
  assert.match(p.detail, /all 399 similar runs/)
})

test('eta: unavailable keeps the page working and gives the reason', () => {
  const m = etaModel({ run_id: 'r', state: 'unavailable', reason: 'disabled' })
  assert.equal(m.label, 'Estimate unavailable')
  assert.equal(m.noData, 'eta-unavailable')
  assert.match(m.detail, /switched off/)
  assert.match(unavailableReason('whatever'), /could not be computed/)
  assert.doesNotMatch(unavailableReason('error'), /something went wrong/i)
})

test('eta: nothing shows for no estimate, an inactive run or an odd state', () => {
  assert.equal(etaModel(null), null)
  assert.equal(etaModel(undefined), null)
  assert.equal(etaModel({ state: 'inactive' }), null)
  assert.equal(etaModel({ state: 'estimate', activity: 'inactive' }), null)
  assert.equal(etaModel({ state: 'mystery' }), null)
})

test('eta: the live list maps by run and summarises computing against waiting', () => {
  const live = { runs: [{ run_id: 'a', activity: 'computing' }, { run_id: 'b', activity: 'computing' }, { run_id: 'c', activity: 'waiting' }, { run_id: 'd', activity: 'maybe_waiting' }] }
  assert.deepEqual(Object.keys(etaByRun(live)).sort(), ['a', 'b', 'c', 'd'])
  assert.equal(liveSummary(live), '4 runs active: 2 computing, 1 maybe waiting, 1 waiting')
  assert.equal(liveSummary({ runs: [{ run_id: 'a', activity: 'computing' }] }), '1 run active: 1 computing')
  assert.equal(liveSummary({ runs: [] }), '')
  assert.equal(liveSummary(null), '')
  assert.deepEqual(etaByRun(null), {})
})

test('eta: the tip explains estimate, range and track record; polling is 15 s and 30 s', () => {
  assert.match(ETA_TIP, /how much longer/)
  assert.match(ETA_TIP, /range is meant to contain/)
  assert.match(ETA_TIP, /right N of M/)
  assert.doesNotMatch(ETA_TIP, /something went wrong/i)
  assert.equal(RUN_POLL_MS, 15000)
  assert.equal(LIST_POLL_MS, 30000)
})

// running-now-v3: an estimate from a comparison group with a wide spread (or mixed kinds) is not shown as a figure.
import { spreadOf, WIDE_SPREAD } from './eta.js'

test('eta spread: the threshold is p90/p10 > 5', () => {
  assert.equal(WIDE_SPREAD, 5)
  assert.deepEqual(spreadOf({ ...EST, p10_s: 240, p90_s: 1020 }).verdict, 'ok')
  const w = spreadOf({ ...EST, p10_s: 60, p90_s: 3600 })
  assert.equal(w.verdict, 'suppress'); assert.equal(w.wide, true); assert.equal(w.ratio, 60)
  assert.equal(spreadOf({ ...EST, p10_s: 0, p90_s: 100 }).verdict, 'suppress')
})

test('eta spread: a group that mixes kinds (coarser than the run\'s agent type) is suppressed', () => {
  const m = spreadOf({ ...EST, agent_type: 'general-purpose', group_level: 2 })
  assert.equal(m.mixed, true); assert.equal(m.verdict, 'suppress')
  assert.equal(spreadOf({ ...EST, agent_type: 'general-purpose', group_level: 3 }).verdict, 'ok')
})

test('eta spread: unknown spread (no calibrated range) is rough; the server field wins when sent', () => {
  assert.equal(spreadOf({ ...EST, interval_shown: false, p10_s: null, p90_s: null, confidence: 'low' }).verdict, 'rough')
  assert.equal(spreadOf({ ...EST, spread: { ratio: 9, wide: true, mixed: false, verdict: 'suppress' } }).verdict, 'suppress')
})

test('eta spread: the chip says no reliable estimate for a wide spread and rough for an unknown one', () => {
  const s = etaModel({ ...EST, p10_s: 60, p90_s: 3600 })
  assert.equal(s.label, 'No reliable estimate (wide spread)'); assert.equal(s.tone, 'muted')
  assert.doesNotMatch(s.label, /left/)
  const k = etaModel({ ...EST, agent_type: 'general-purpose', group_level: 2 })
  assert.equal(k.label, 'No reliable estimate (mixed kinds)')
  const r = etaModel({ ...EST, interval_shown: false, p10_s: null, p90_s: null, p50_s: 840, confidence: 'low' })
  assert.equal(r.label, 'Rough: ~14 min left?'); assert.equal(r.tone, 'muted'); assert.match(r.detail, /spread/)
})

test('eta: a silent run with no observed wait is "no activity since", muted, never a guess about a person', () => {
  const w = etaModel({ run_id: 'r', state: 'waiting', activity: 'waiting', elapsed_active_s: 250, idle_s: 700, last_activity: 1e9 })
  assert.match(w.label, /^No activity since \d\d:\d\d$/)
  assert.equal(w.tone, 'muted')
  assert.doesNotMatch(w.detail, /waiting for a person/)
})
