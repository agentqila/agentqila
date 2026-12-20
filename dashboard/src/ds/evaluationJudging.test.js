import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './evaluationJudging.js'

const item = (name, value, extra = {}) => ({ name, value, locked: false, options: [], min: null, max: null, ...extra })
const view = {
  wanted: 'metadata', effective: 'metadata', downgraded_because: [], content_blockers: [], ceiling: 'content',
  price: { known: true, in_per_mtok: 0.1, out_per_mtok: 0.5 }, key: { env: 'ANTHROPIC_API_KEY', state: 'set' },
  items: [item('evaluation_judging', 'metadata'), item('judge_provider', 'anthropic'), item('judge_model', 'claude-haiku-5-5'),
    item('judge_base_url', ''), item('judge_key_env', 'ANTHROPIC_API_KEY'), item('sample_rate', '2', { min: 0, max: 10 }),
    item('daily_cap_usd', '1.00', { min: 0, max: 25 }), item('metrics', 'plan_adherence,task_completion', { locked: false })],
}

test('the default draft changes nothing; only differing, unlocked values are sent', () => {
  assert.deepEqual(v.draftChanges(view, {}), {})
  assert.deepEqual(v.draftChanges(view, { sample_rate: '2' }), {})
  assert.deepEqual(v.draftChanges(view, { sample_rate: '3', evaluation_judging: 'content' }), { sample_rate: '3', evaluation_judging: 'content' })
  const locked = { ...view, items: view.items.map(i => (i.name === 'evaluation_judging' ? { ...i, locked: true } : i)) }
  assert.deepEqual(v.draftChanges(locked, { evaluation_judging: 'content' }), {})
})

test('the confirmation names what is stored, what is sent, to which provider, and the daily cap', () => {
  const lines = v.confirmLines(view, { evaluation_judging: 'content', sample_rate: '3', daily_cap_usd: '2.5' })
  const text = lines.map(l => `${l.k}: ${l.t}`).join('\n')
  assert.deepEqual(lines.map(l => l.k), ['Stored', 'Sent', 'Never sent', 'Cost'])
  assert.match(text, /3% of sessions/); assert.match(text, /Anthropic \(api\.anthropic\.com\)/); assert.match(text, /claude-haiku-5-5/)
  assert.match(text, /\$2\.50 a day/); assert.match(text, /0\.1 in \/ 0\.5 out/); assert.match(text, /ANTHROPIC_API_KEY/)
  assert.match(text, /Sealed/); assert.match(text, /secrets and personal data/)
  const local = v.confirmLines(view, { judge_provider: 'local_ollama' }).find(l => l.k === 'Sent').t
  assert.match(local, /stays on this machine/)
})

test('draftProblem keeps obviously bad values from being sent; a key pasted as a name is caught', () => {
  assert.equal(v.draftProblem(view, {}), '')
  assert.match(v.draftProblem(view, { sample_rate: '11' }), /between 0 and 10/)
  assert.match(v.draftProblem(view, { daily_cap_usd: '26' }), /between 0 and 25/)
  assert.match(v.draftProblem(view, { metrics: '' }), /at least one metric/)
  assert.match(v.draftProblem(view, { judge_key_env: 'sk-ant-api03-xyz' }), /NAME/)
})

test('running, last run and test lines are honest', () => {
  assert.match(v.runningLine({ wanted: 'content', effective: 'metadata', downgraded_because: ['Sealed privacy mode never sends content to a judge, so content judging is not allowed.'] }), /Set to content but running in metadata mode, because:/)
  assert.equal(v.lastRunLine(null), 'No judging pass has run yet.')
  assert.match(v.lastRunLine({ at: '2026-11-18T10:00:00Z', status: 'skipped', reason: 'Content storage is off' }), /skipped\. Content storage is off/)
  assert.match(v.lastRunLine({ at: '2026-11-18T10:00:00Z', status: 'complete', judged: 2, selected: 3, spend_usd: 0.012 }), /2 sessions judged of 3 picked, \$0\.0120/)
  assert.equal(v.testLine({ ok: false, error: 'http_401' }), 'Test failed: http_401')
  assert.match(v.testLine({ ok: true, latency_ms: 800, tokens_in: 30, tokens_out: 9, cost_usd: 0.0000075 }), /800 ms, 30 tokens in, 9 out, \$0\.000008/)
})

test('clarity judge line says paused until HH:MM with the reason, and never reads healthy when unknown', () => {
  const fmt = () => '14:30'
  assert.equal(v.clarityLine({ state: 'stale', configured: true, paused: true, paused_until: 1, reason: 'timeouts' }, fmt), 'Clarity judge paused until 14:30 (timeouts).')
  assert.match(v.clarityLine({ state: 'measured', configured: true, paused: false, failures: 0 }, fmt), /running/)
  assert.match(v.clarityLine({ state: 'unavailable' }, fmt), /unknown/)
  assert.match(v.clarityLine({ state: 'measured', configured: false }, fmt), /not running/)
})

const body = { metrics: [
  { metric: 'tool_success', label: 'Tool success', value: 0.9, n: 40, basis: 'mechanical', judged: false, source: 'cc_spans', reason: '' },
  { metric: 'plan_adherence', label: 'Plan adherence', value: null, n: 0, basis: 'judged', judged: true, source: 's', reason: 'judging is in metadata mode' },
  { metric: 'task_completion', label: 'Task completion', value: 0.8, n: 4, basis: 'judged', judged: true, source: 's', reason: '' },
] }

test('a figure with no observations is No data with its reason, never a number', () => {
  const [ts, pa] = v.cardRows(body, ['tool_success', 'plan_adherence'])
  assert.deepEqual([ts.value, ts.nText, ts.badge, ts.has], ['90%', 'n=40', 'mechanical', true])
  assert.deepEqual([pa.value, pa.nText, pa.has, pa.bar], ['No data', 'n=0', false, 0])
  assert.match(pa.reason, /metadata mode/)
  assert.equal(v.agenticRow({ metric: 'x', value: 0.5, n: 0, basis: 'mechanical' }).value, 'No data')
  assert.equal(v.agenticRow({ metric: 'x', value: null, n: 5, basis: 'mechanical' }).value, 'No data')
})

test('each row links to its evidence page; the headline prefers judged data and falls back to a reason', () => {
  const [ts, pa] = v.cardRows(body, ['tool_success', 'plan_adherence'])
  assert.equal(ts.to, '/runs'); assert.equal(pa.to, '/quality/results#eval-production')
  assert.equal(v.headline(body).label, 'Task completion')
  assert.deepEqual(v.headline({ metrics: [body.metrics[1]] }).has, false)
  assert.match(v.headline({ metrics: [body.metrics[1]] }).reason, /metadata mode/)
})

test('period change needs data on both sides and says the word', () => {
  const m = (value, n) => ({ value, n })
  assert.equal(v.periodChange(m(0.9, 10), m(0.8, 10)).word, 'Improving')
  assert.equal(v.periodChange(m(0.7, 10), m(0.8, 10)).word, 'Worsening')
  assert.equal(v.periodChange(m(0.81, 10), m(0.8, 10)).word, 'Steady')
  assert.equal(v.periodChange(m(0.9, 10), m(null, 0)).word, 'no comparison')
})

test('the agentic url carries window, namespace, agent and offset', () => {
  assert.equal(v.agenticUrl({}), '/api/eval/agentic-summary?window=7d')
  assert.equal(v.agenticUrl({ namespace: 'ns_a', agent: 'x', offset: '7d' }), '/api/eval/agentic-summary?window=7d&namespace=ns_a&agent=x&offset=7d')
})
