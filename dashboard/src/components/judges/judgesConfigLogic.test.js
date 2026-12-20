import test from 'node:test'
import assert from 'node:assert/strict'
import * as C from './judgesConfigLogic.js'

const SCHEMA = {
  config: {
    kinds: ['llm', 'builtin_clone', 'deterministic', 'webhook'], check_types: ['regex', 'contains'], check_targets: ['input', 'output'],
    actions: [{ id: 'flag', available: true, reason: '' }, { id: 'block_output', available: false, reason: 'no inline path' }],
    modes: [{ id: 'async', available: true }, { id: 'sync', available: false, reason: 'no inline path' }],
    models: [{ provider: 'anthropic', model: 'claude-haiku-4-5', price_in_per_mtok: 1, price_out_per_mtok: 5 }],
    defaults: { pass_threshold: 0.5, timeout_ms: 30000, retries: 2, run_mode: 'live', mode: 'async', failure_policy: 'fail_open', result_storage: 'score_only', redact: { secrets: true, pii: true } },
    result_storage: ['score_only', 'score_and_reason'], failure_policies: ['fail_open', 'fail_closed'], run_modes: ['live', 'test'],
  },
}

test('dropdown rows come only from the schema; unavailable actions stay listed with their reason', () => {
  const o = C.configOptions(SCHEMA)
  assert.deepEqual(o.kinds.map((k) => k.value), ['llm', 'builtin_clone', 'deterministic', 'webhook'])
  assert.equal(o.actions.find((a) => a.value === 'block_output').disabled, true)
  assert.equal(o.actions.find((a) => a.value === 'block_output').reason, 'no inline path')
  assert.equal(o.models[0].price_out, 5)
  assert.deepEqual(C.configOptions(null).kinds, [])
})

test('a new judge starts on the schema defaults; a judge saved before configuration keeps its reason storage', () => {
  const b = C.blankConfig(SCHEMA)
  assert.equal(b.result_storage, 'score_only')
  assert.equal(b.failure_policy, 'fail_open')
  const legacy = C.configFromBody({ prompt: 'x' }, SCHEMA)
  assert.equal(legacy.legacy, true)
  assert.equal(legacy.result_storage, 'score_and_reason')
})

test('configuration round-trips through the form and leaves out empty optionals', () => {
  const body = { config: { kind: 'deterministic', pass_threshold: 0.8, actions: { on_fail: ['flag'], tag: 'bad' }, spend: { daily_cap_usd: 0.5, timeout_ms: 2000 },
    check: { type: 'length', target: 'output', unit: 'words', max: 50 }, tags: ['safety'], breach: { min_pass_rate: 0.9, min_samples: 20 } } }
  const f = C.configFromBody(body, SCHEMA)
  assert.equal(f.check.max, '50')
  const out = C.configToBody(f)
  assert.equal(out.kind, 'deterministic')
  assert.deepEqual(out.check, { type: 'length', target: 'output', unit: 'words', max: 50 })
  assert.deepEqual(out.actions, { on_fail: ['flag'], on_pass: [], tag: 'bad' })
  assert.deepEqual(out.breach, { min_pass_rate: 0.9, min_samples: 20 })
  assert.equal(out.spend.daily_cap_usd, 0.5)
  assert.equal(out.redact.secrets, true)
  assert.equal('webhook' in out, false)
  assert.equal('applies_to' in out, false)
})

test('a model-free kind sends no prompt, provider or price; secrets can never be switched off', () => {
  const cfg = { ...C.blankConfig(SCHEMA), kind: 'deterministic', check: { ...C.blankConfig(SCHEMA).check, pattern: 'a+' } }
  const body = C.bodyWithConfig({ prompt: 'p', provider: 'anthropic', model: 'm', scale: 'ordinal_1_5', labels: [], evidence: ['response'] }, cfg)
  assert.equal(body.prompt, undefined)
  assert.equal(body.provider, undefined)
  assert.equal(body.scale, 'binary')
  assert.equal(body.config.redact.secrets, true)
  const llm = C.bodyWithConfig({ prompt: 'p', provider: 'default', scale: 'binary', evidence: ['input'], labels: [] }, { ...C.blankConfig(SCHEMA), kind: 'llm' })
  assert.equal(llm.prompt, 'p')
})

test('an invalid JSON schema text is passed on for Rust to refuse, not swallowed', () => {
  const cfg = { ...C.blankConfig(SCHEMA), kind: 'deterministic', check: { ...C.blankConfig(SCHEMA).check, type: 'json_schema', schema: '{oops' } }
  assert.equal(C.configToBody(cfg).check.schema, '__invalid__')
})

test('stage actions follow the stage and the permissions; an author sees why approval is blocked', () => {
  const v = { stage: 'in_review', created_by: 'alice', edited_by: 'alice' }
  assert.deepEqual(C.stageActions(v, { canAuthor: true, canApprove: false, you: 'alice' }).map((a) => a.id), ['withdraw'])
  const ap = C.stageActions(v, { canAuthor: true, canApprove: true, you: 'alice' }).find((a) => a.id === 'approve')
  assert.ok(ap.blocked)
  assert.equal(C.stageActions(v, { canAuthor: false, canApprove: true, you: 'bob' }).find((a) => a.id === 'approve').blocked, '')
  assert.deepEqual(C.stageActions({ stage: 'draft' }, { canAuthor: true }).map((a) => a.id), ['submit'])
  assert.deepEqual(C.stageActions({ stage: 'approved' }, { canAuthor: true, canApprove: true }).map((a) => a.id), ['activate', 'retire'])
  assert.deepEqual(C.stageActions({ stage: 'retired', approved_by: 'x' }, { canApprove: true }).map((a) => a.id), ['rollback'])
  assert.deepEqual(C.stageActions({ stage: 'retired', approved_by: '' }, { canApprove: true }), [])
  assert.deepEqual(C.stageActions({ stage: 'draft' }, { canAuthor: true, system: true }), [])
})

test('history, diff, dry run, forecast and quality are worded from the API numbers', () => {
  assert.equal(C.historyLine({ version: 2, stage: 'active', created_by: 'a', approved_by: 'b' }), 'v2 · active · by a · approved by b')
  assert.equal(C.changeLine({ path: 'config.pass_threshold', before: 0.5, after: 0.7 }), 'config.pass_threshold: 0.5 -> 0.7')
  assert.ok(C.changeLine({ path: 'prompt', before: 'x'.repeat(200), after: null }).includes('...'))
  const lines = C.dryRunLines({ value: 0.25, outcome: { threshold: 0.5, verdict: 'fail', actions: ['flag', 'tag'], tag: 't' }, estimate_usd: 0.0042 })
  assert.ok(lines[0].includes('fail') && lines[1].includes('flag, tag') && lines[2].includes('cost nothing'))
  assert.ok(C.dryRunLines({ value: 1, outcome: { threshold: 0.5, verdict: 'pass', actions: [], suppressed: true } })[1].includes('Test mode'))
  assert.ok(C.forecastLines({ forecast: { free: true, judged_per_day: 5 } })[0].includes('no cost'))
  assert.ok(C.forecastLines({ forecast: { known: false, judged_per_day: 5 } })[0].includes('unknown'))
  assert.equal(C.forecastLines({ forecast: { known: true, judged_per_day: 10, cost_per_call_usd: 0.01, cost_per_day_usd: 0.1, cost_per_month_usd: 3, would_hit_cap: true, binding_cap_usd: 0.05 } }).length, 2)
  assert.ok(C.qualityLines({ n: 30, agreement: 0.9, precision: 0.8, recall: 0.85, f1: 0.82, kappa: 0.7, status: 'calibrated' })[1].includes('Calibrated'))
  assert.ok(C.qualityLines({ n: 5, status: 'uncalibrated', min_labels: 20 })[1].includes('20'))
  assert.equal(C.qualityLines({ n: 0 })[0], 'No labelled examples were scored.')
})

test('scripted replies and test set items', () => {
  assert.deepEqual(C.scriptedBody('llm', '2'), { score: 2 })
  assert.deepEqual(C.scriptedBody('webhook', 'fail'), { verdict: false })
  const items = C.setItemsBody([{ input: 'q', response: 'a', label: 'fail', context: 'c' }, { input: '', response: 'a' }, { input: 'q', response: 'a', label: '' }])
  assert.equal(items.length, 2)
  assert.equal(items[0].human, false)
  assert.deepEqual(items[0].context, ['c'])
  assert.equal('human' in items[1], false)
})

test('policy form round-trips and drops empty caps; the summary reads the effective policy', () => {
  const f = C.policyForm({ require_approval: true, allowed_models: ['m'], per_judge_cap_max_usd: 5 })
  assert.equal(f.per_judge_cap_max_usd, '5')
  const b = C.policyBody(f)
  assert.deepEqual(b.allowed_models, ['m'])
  assert.equal(b.per_judge_cap_max_usd, 5)
  assert.equal('org_daily_cap_usd' in b, false)
  assert.ok(C.policySummary({ require_approval: true, allowed_models: ['m'], org_daily_cap_usd: 10 }).includes('needs a review'))
  assert.ok(C.trendBars([{ pass_rate: 0.5 }, { pass_rate: null }])[1].width === 0)
})
