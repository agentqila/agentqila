import test from 'node:test'
import assert from 'node:assert/strict'
import * as o from './evalOverview.js'
import { PAGE_NAMES } from '../shell.js'
import { PAGE_WHY } from './pageWhy.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const iso = (minAgo) => new Date(NOW - minAgo * 60000).toISOString()
const group = (over = {}) => ({ metric: 'faithfulness', rubric_version: 2, judge_model: 'claude-x', n: 12, status: 'too_few_labels', kappa: null, ...over })
const run = (over = {}) => ({ run_id: 'abcdef1234567890', dataset_name: 'faq', dataset_version: 'v3', target_label: 'prompt-v7', judge_model: 'claude-x', status: 'complete',
  spend_usd: 0.12, created_at: iso(120), rubrics: [], judged_cells: 50, pass_rate: 0.92, gate_pass: true, gate_default: true, ...over })
const data = (over = {}) => ({
  datasets: { count: 3, items: 120, latest: [{ name: 'faq', version: 'v3', items: 50 }, { name: 'tools', version: 'v1', items: 40 }] },
  runs: { count: 5 }, last_run: run(), compare: { verdict: 'within_noise', base_run_id: 'r0', cand_run_id: 'abcdef1234567890', metrics: 2 },
  calibration: { min_labels: 30, kappa_bar: 0.6, groups: [group()] },
  production: { state: 'not_running', runs_today: 0, judged_traces_today: 0, spend_usd_today: 0, cap_usd: 1 }, drift: { alerts_7d: 0 }, ...over,
})
const ok = (d) => ({ data: d, status: 200, error: '', loading: false })

test('story: the owner example, from real counts', () => {
  const s = o.storySentence(data(), NOW)
  assert.match(s, /^Outcome evaluation: 3 datasets; last run 2 h ago on faq passed 92% of 50 checks \(gate passed with default settings\);/)
  assert.match(s, /against the previous run: within noise;/)
  assert.match(s, /judge claude-x rubric faithfulness v2 is not yet calibrated \(12 of 30 labels\);/)
  assert.match(s, /production sampling has not run today \(UTC\)\.$/)
  assert.ok(!/drift/.test(s), 'no drift sentence while there are no alerts')
})

test('story: honest states (unknown is a dash, nothing invented)', () => {
  assert.equal(o.storySentence(data({ datasets: { count: 0, items: 0, latest: [] }, runs: { count: 0 }, last_run: null, compare: null }), NOW), 'Outcome evaluation is not set up yet: no datasets and no runs.')
  const noRun = o.storySentence(data({ last_run: null, compare: null, runs: { count: 0 } }), NOW)
  assert.match(noRun, /3 datasets; no runs yet;/)
  const unmeasured = o.storySentence(data({ last_run: run({ pass_rate: null, judged_cells: 0 }) }), NOW)
  assert.match(unmeasured, /scored no pass or fail checks \(not measurable\)/)
  assert.ok(!/NaN|undefined|null/.test(unmeasured))
  assert.match(o.storySentence(data({ last_run: run({ status: 'capped' }) }), NOW), /stopped at its spend cap: partial/)
  assert.match(o.storySentence(data({ last_run: run({ gate_pass: false }) }), NOW), /gate failed with default settings/)
  assert.match(o.storySentence(data({ drift: { alerts_7d: 2 } }), NOW), /2 drift alerts in the last 7 days\.$/)
  assert.ok(!/0 drift/.test(o.storySentence(data({ drift: { alerts_7d: null } }), NOW)), 'an unreadable alert count is not shown as zero')
  assert.match(o.storySentence(data({ production: { state: 'ran', judged_traces_today: 1, spend_usd_today: 0.02, cap_usd: 1 } }), NOW), /ran today \(UTC\): 1 trace judged, \$0\.0200 of \$1\.00 daily cap recorded/)
  const cal = (g) => o.storySentence(data({ calibration: { min_labels: 30, kappa_bar: 0.6, groups: g } }), NOW)
  assert.match(cal([group({ status: 'judge_ok', n: 40 })]), /claude-x rubric faithfulness v2 is calibrated;/)
  assert.match(cal([group({ status: 'judge_ok', n: 40 }), group({ metric: 'a', status: 'judge_ok', n: 31 })]), /all 2 judges are calibrated;/)
  assert.match(cal([group({ status: 'needs_human_review', n: 35 })]), /needs human review \(35 labels, kappa below 0\.6 or undefined\)/)
  assert.match(cal([group(), group({ metric: 'b' })]), /\(and 1 more\);/)
})

test('headline: tone and the states of the read', () => {
  assert.equal(o.overviewHeadline({ loading: true }).text, 'Reading outcome evaluation')
  assert.equal(o.overviewHeadline({ loading: false, status: 503, data: { error: 'evaluation needs the database' } }).text, o.NEEDS_DB)
  assert.match(o.overviewHeadline({ loading: false, status: 503, data: { error: 'evaluation read failed' } }).text, /could not be read/)
  assert.match(o.overviewHeadline({ loading: false, status: 0, data: null }).text, /could not be read/)
  assert.match(o.overviewHeadline(ok({ available: false, timed_out: true, reason: 'x' })).text, /took too long/)
  assert.ok(!/\d/.test(o.overviewHeadline({ loading: false, status: 500, data: {} }).text), 'a failed read states no figure')
  assert.equal(o.overviewHeadline(ok(data()), NOW).tone, 'info') // uncalibrated judge
  assert.equal(o.overviewHeadline(ok(data({ calibration: { groups: [group({ status: 'judge_ok', n: 40 })] } })), NOW).tone, 'ok')
  assert.equal(o.overviewHeadline(ok(data({ last_run: run({ gate_pass: false }) })), NOW).tone, 'warn')
  assert.equal(o.overviewHeadline(ok(data({ compare: { verdict: 'worse' } })), NOW).tone, 'warn')
  assert.equal(o.overviewHeadline(ok(data({ drift: { alerts_7d: 1 } })), NOW).tone, 'warn')
})

test('ago: minutes, hours, days, unknown', () => {
  assert.equal(o.ago(iso(0), NOW), 'just now')
  assert.equal(o.ago(iso(5), NOW), '5 min ago')
  assert.equal(o.ago(iso(120), NOW), '2 h ago')
  assert.equal(o.ago(iso(60 * 24 * 3), NOW), '3 d ago')
  assert.equal(o.ago('nope', NOW), '—')
  assert.equal(o.ago(undefined, NOW), '—')
})

test('the one next action follows what is missing', () => {
  const empty = data({ datasets: { count: 0, items: 0, latest: [] }, runs: { count: 0 }, last_run: null, compare: null })
  assert.deepEqual([o.nextAction(empty).kind, o.nextAction(empty).to], ['create_dataset', 'datasets#eval-datasets'])
  const noRun = o.nextAction(data({ last_run: null, compare: null }))
  assert.equal(noRun.kind, 'run')
  assert.equal(noRun.command, o.RUN_COMMAND)
  assert.match(o.RUN_COMMAND, /^agentqila eval run --dataset /)
  const drift = o.nextAction(data({ drift: { alerts_7d: 3 } }))
  assert.deepEqual([drift.kind, drift.to, drift.absolute], ['review_drift', '/guard/alerts', true])
  assert.equal(o.nextAction(data({ compare: { verdict: 'worse' } })).kind, 'review_compare')
  const label = o.nextAction(data())
  assert.equal(label.kind, 'label')
  assert.equal(label.label, 'Label 18 more answers to calibrate the judge')
  assert.equal(label.to, 'checks#eval-calibration')
  assert.equal(o.nextAction(data({ calibration: { min_labels: 30, groups: [group({ n: 29 })] } })).label, 'Label 1 more answer to calibrate the judge')
  const done = o.nextAction(data({ calibration: { min_labels: 30, groups: [group({ status: 'judge_ok', n: 40 })] } }))
  assert.deepEqual([done.kind, done.command], ['run_again', o.RUN_COMMAND])
})

test('cards: one per existing section, each with its question, state and a stable anchor', () => {
  const cs = o.cards(data())
  assert.deepEqual(cs.map((c) => c.id), ['datasets', 'setups', 'results', 'checks', 'production'])
  assert.deepEqual(cs.map((c) => c.to), ['datasets#eval-datasets', 'setups#eval-compare', 'results', 'checks#eval-calibration', 'results#eval-production'])
  for (const c of cs) assert.ok(c.question.endsWith('?') && c.state, c.id)
  assert.match(cs[0].state, /3 datasets, 120 items in the latest versions/)
  assert.match(cs[2].state, /faq v3: passed 92% of 50 checks/)
  assert.match(cs[3].state, /0 of 1 judge calibrated; the rest need labels or review/)
  const bare = o.cards(data({ datasets: { count: 0, items: 0, latest: [] }, last_run: null, compare: null, calibration: { groups: [] } }))
  assert.deepEqual(bare.map((c) => c.state), ['None yet', 'Needs two runs on the same dataset', 'No runs yet', 'No judge has scored anything yet', 'Sampling has not run today (UTC)'])
})

test('entity links: last run and dataset names go to their sections, a drift alert goes to Alerts', () => {
  const ls = o.entityLinks(data({ drift: { alerts_7d: 2 } }))
  const by = Object.fromEntries(ls.map((l) => [l.id, l]))
  assert.equal(by['last-run'].to, 'setups#eval-compare')
  assert.match(by['last-run'].label, /Last run abcdef12 on faq v3/)
  assert.equal(by['dataset-faq'].to, 'datasets#eval-datasets')
  assert.equal(by.drift.to, '/guard/alerts')
  assert.equal(by.drift.absolute, true)
  assert.ok(!o.entityLinks(data()).some((l) => l.id === 'drift'))
  assert.equal(o.hrefFor('/w/ws1/offline-eval', 'datasets#eval-datasets'), '/w/ws1/offline-eval/datasets#eval-datasets')
  // Results and Checks are Quality tabs: they join onto the sibling Quality base, not the Offline evaluation one
  assert.equal(o.hrefFor('/w/ws1/offline-eval', 'checks#eval-calibration'), '/w/ws1/quality/checks#eval-calibration')
  assert.equal(o.hrefFor('/offline-eval', 'results#eval-production'), '/quality/results#eval-production')
})

test('start steps: three, in order, the second is the command', () => {
  const st = o.startSteps()
  assert.deepEqual(st.map((s) => s.n), [1, 2, 3])
  assert.equal(st[1].command, o.RUN_COMMAND)
  assert.equal(st[0].to, 'datasets#eval-datasets')
  assert.equal(st[2].to, 'checks#eval-calibration')
})

test('readState: only a 200 with the expected shape is ready', () => {
  assert.equal(o.readState(null), 'loading')
  assert.equal(o.readState(ok(data())), 'ready')
  assert.equal(o.readState({ status: 200, data: {}, loading: false }), 'error')
  assert.equal(o.readState({ status: 500, data: data(), loading: false }), 'error')
})

test('page names and the (i) text know the new tab; the old landing keeps its own', () => {
  assert.equal(PAGE_NAMES['/offline-eval/overview'], 'Evaluation')
  assert.equal(PAGE_NAMES['/quality/results'], 'Results')
  assert.ok(PAGE_WHY['/offline-eval/overview'] && PAGE_WHY['/offline-eval/overview'].why && PAGE_WHY['/offline-eval/overview'].when)
  assert.ok(PAGE_WHY['/quality/results'])
})

test('review: a run with no gate verdict never reads "gate passed"; production says today (UTC); unknown drift says so', () => {
  const failed = o.storySentence(data({ last_run: run({ status: 'failed', gate_pass: null }) }), NOW)
  assert.ok(!/gate passed/.test(failed) && !/gate failed/.test(failed), failed)
  assert.match(failed, /failed to finish/)
  assert.match(o.storySentence(data({ last_run: run({ status: 'capped', gate_pass: null }) }), NOW), /stopped at its spend cap: partial\)?(;|\.)/)
  assert.ok(!/gate/.test(o.storySentence(data({ last_run: run({ status: 'capped', gate_pass: null }) }), NOW)))
  assert.equal(o.storyTone(data({ last_run: run({ gate_pass: null }) })), 'info')
  assert.match(o.storySentence(data(), NOW), /production sampling has not run today \(UTC\)/)
  assert.match(o.storySentence(data({ production: { state: 'ran', judged_traces_today: 2, spend_usd_today: 0.5, cap_usd: 1 } }), NOW), /ran today \(UTC\): 2 traces judged/)
  assert.match(o.cards(data())[4].state, /today \(UTC\)/)
  // an unreadable alert count is stated, not dropped and not zero
  const unknown = o.storySentence(data({ drift: { alerts_7d: null } }), NOW)
  assert.match(unknown, /drift alerts unknown/)
  assert.ok(!/drift alerts unknown/.test(o.storySentence(data({ drift: { alerts_7d: 0 } }), NOW)))
  assert.deepEqual(o.notes(data({ drift: { alerts_7d: null } })), ['Drift alerts are unknown: the alert list could not be read.'])
  assert.deepEqual(o.notes(data()), [])
})
