import test from 'node:test'
import assert from 'node:assert/strict'
import * as L from './judgesLogic.js'
import { JUDGE_TABS } from './judgesTabs.js'

import { SCHEMA } from './judgesFixture.js'

test('dropdown options come only from the schema; system scope is never offered to create', () => {
  const o = L.optionsFrom(SCHEMA)
  assert.deepEqual(o.scales.map((x) => x.value), ['binary', 'ordinal_1_5'])
  assert.equal(o.scales[1].label, 'ordinal 1 5')
  assert.deepEqual(o.scopes.map((x) => x.value), ['workspace', 'application', 'agent'])
  assert.deepEqual(o.freeMetrics.map((x) => x.value), SCHEMA.free_metrics)
  assert.deepEqual(o.filterFields.map((x) => x.value), SCHEMA.filter_fields)
  assert.deepEqual(L.optionsFrom({ scales: ['zz'] }).scales, [{ value: 'zz', label: 'zz' }])
  assert.deepEqual(L.optionsFrom(null).providers, [])
  assert.deepEqual(L.optionsFrom({ scope_kinds: ['workspace'] }).scopes.map((x) => x.value), ['workspace'])
})

test('banners: judging off, kill switch, read-only', () => {
  assert.deepEqual(L.bannersFor(SCHEMA), [])
  const off = L.bannersFor({ ...SCHEMA, judging_mode: 'metadata' })
  assert.equal(off[0].text, 'Judging is off here')
  assert.equal(off[0].link.to, '/settings/evaluation')
  assert.ok(L.bannersFor({ ...SCHEMA, kill_switch: true }).some((b) => b.id === 'kill-switch'))
  assert.ok(L.bannersFor({ ...SCHEMA, can_write: false }).some((b) => b.id === 'read-only'))
})

test('model-calling buttons: disabled for viewers and with the kill switch; the note states the cost', () => {
  assert.equal(L.modelCallGate({ schema: SCHEMA, items: 2 }).ok, true)
  assert.equal(L.modelCallGate({ schema: { ...SCHEMA, can_write: false }, items: 2 }).ok, false)
  assert.equal(L.modelCallGate({ schema: { ...SCHEMA, kill_switch: true }, items: 2 }).ok, false)
  assert.equal(L.modelCallGate({ schema: SCHEMA, items: 0 }).ok, false)
  assert.match(L.costNote(0.0123, 3), /calls the judge model on 3 items and costs about \$0\.01 per call, capped/)
  assert.match(L.costNote(null, 1), /price is unknown/)
})

test('unsaved guard predicate', () => {
  assert.equal(L.isDirty({ a: 1, b: ['x'] }, { a: 1, b: ['x'] }), false)
  assert.equal(L.isDirty({ a: 1, b: ['x'] }, { a: 1, b: ['x', 'y'] }), true)
})

test('judge form <-> body: providers without a model carry no price; labels and evidence kept', () => {
  const form = { ...L.formFromBody({ prompt: 'Rate {output}', evidence: ['input', 'response'], provider: 'anthropic', model: 'm', scale: 'binary', labels: ['ok'], price_in_per_mtok: 1, price_out_per_mtok: 5 }) }
  assert.deepEqual(L.bodyFromForm(form), { prompt: 'Rate {output}', evidence: ['input', 'response'], provider: 'anthropic', model: 'm', scale: 'binary', labels: ['ok'], price_in_per_mtok: 1, price_out_per_mtok: 5 })
  const stub = L.bodyFromForm({ ...form, provider: 'stub', model: 'whatever' })
  assert.equal(stub.model, 'stub')
  assert.ok(!('price_in_per_mtok' in stub))
  const def = L.bodyFromForm({ ...form, provider: 'default' })
  assert.equal(def.model, '')
  const blank = L.bodyFromForm({ ...form, price_in: '', price_out: '' })
  assert.ok(!('price_in_per_mtok' in blank))
  assert.equal(L.needsModel('stub'), false)
  assert.equal(L.needsModel('openai'), true)
})

test('create judge body: application scope carries its id, workspace scope does not', () => {
  const f = { ...L.blankJudge(SCHEMA), name: ' Helpful ', slug: 'helpful', prompt: 'p', evidence: ['input'], provider: 'stub' }
  assert.equal(L.blankJudge(SCHEMA).scale, 'binary')
  const b = L.createJudgeBody(f)
  assert.equal(b.name, 'Helpful')
  assert.equal(b.scope_kind, 'workspace')
  assert.ok(!('scope_id' in b))
  assert.equal(L.createJudgeBody({ ...f, scope_kind: 'agent', scope_id: ' bot ' }).scope_id, 'bot')
  assert.equal(L.slugOf('My Helpful Judge!'), 'my-helpful-judge')
})

test('version actions: built-in is read-only with a Fork; a draft is editable; a published version gets New draft; viewers get nothing', () => {
  const j = { scope_kind: 'workspace', status: 'active' }
  assert.deepEqual(L.versionActions(j, { state: 'draft' }, SCHEMA), { edit: true, publish: true, newDraft: false, archive: true, fork: false })
  assert.equal(L.versionActions(j, { state: 'published' }, SCHEMA).newDraft, true)
  const sys = L.versionActions({ scope_kind: 'system', status: 'active' }, { state: 'published' }, SCHEMA)
  assert.deepEqual([sys.edit, sys.newDraft, sys.archive, sys.fork], [false, false, false, true])
  const v = L.versionActions(j, { state: 'draft' }, { ...SCHEMA, can_write: false })
  assert.deepEqual(Object.values(v), [false, false, false, false, false])
})

test('error lines name the rules that block an archive', () => {
  const lines = L.errorLines({ error: 'in_use', message: 'an enabled rule uses this judge', errors: [{ rule_id: 'r1', name: 'Nightly' }, { field: 'prompt', message: 'required' }] })
  assert.deepEqual(lines, ['an enabled rule uses this judge', 'Used by rule: Nightly', 'prompt: required'])
  assert.deepEqual(L.errorLines(null), ['The request failed.'])
})

test('rule form -> request body; empty filters dropped; cap required', () => {
  const f = { ...L.blankRule(SCHEMA), name: ' Support ', target_id: 'j1', target_version: '2', sample_pct: '5', daily_cap_usd: '3', filters: { agents: ['bot'], tags: [], models: ['m'] } }
  assert.equal(f.trigger, 'run_completed')
  assert.deepEqual(L.ruleBody(f), { name: 'Support', scope_kind: 'workspace', trigger: 'run_completed', target_kind: 'judge', target_id: 'j1', filters: { agents: ['bot'], models: ['m'] }, priority: 0, target_version: 2, sample_pct: 5, daily_cap_usd: 3 })
  assert.equal(L.capMissing(f), false)
  assert.equal(L.capMissing({ ...f, daily_cap_usd: '' }), true)
  assert.equal(L.capMissing({ ...f, daily_cap_usd: '0' }), true)
  assert.ok(L.previewBody(f))
  assert.equal(L.previewBody({ ...f, sample_pct: '' }), null)
  assert.equal(L.previewBody({ ...f, target_id: '' }), null)
  assert.equal(L.defaultCap(SCHEMA), 2)
  assert.deepEqual(L.formFromRule({ name: 'n', sample_pct: 5, daily_cap_usd: 2, target_version: 1, filters: { agents: ['a'] } }).filters, { agents: ['a'] })
})

test('filter summary follows the schema field order', () => {
  assert.equal(L.filterSummary({}, SCHEMA), 'all runs')
  assert.equal(L.filterSummary({ tags: ['x'], agents: ['a', 'b'] }, SCHEMA), 'agents: a, b · tags: x')
  assert.equal(L.filterSummary(null, null), 'all runs')
})

test('rule status label and actions', () => {
  assert.deepEqual(L.ruleState({ status: 'on' }), { kind: 'on', label: 'on' })
  assert.deepEqual(L.ruleState({ status: 'off' }), { kind: 'off', label: 'off' })
  assert.deepEqual(L.ruleState({ status: 'paused: cap' }), { kind: 'paused', label: 'paused: cap' })
  assert.deepEqual(L.ruleState({ status: 'paused: breaker' }), { kind: 'paused', label: 'paused: breaker' })
  assert.deepEqual(L.ruleActions({ status: 'off' }, SCHEMA), { enable: true, disable: false, resume: false })
  assert.deepEqual(L.ruleActions({ status: 'on' }, SCHEMA), { enable: false, disable: true, resume: false })
  assert.deepEqual(L.ruleActions({ status: 'paused: cap' }, SCHEMA), { enable: false, disable: false, resume: true })
  assert.deepEqual(L.ruleActions({ status: 'off' }, { ...SCHEMA, can_write: false }), { enable: false, disable: false, resume: false })
  assert.equal(L.targetLabel({ target_kind: 'judge', target_id: 'j1', target_version: 3 }), 'j1@v3')
})

test('preview wording comes from the API numbers', () => {
  const lines = L.previewLines({ known_price: true, eligible_per_day: 140, judged_per_day: 7, cost_per_day_usd: 0.6, would_hit_cap: false })
  assert.equal(lines[0], 'About 140.0 runs a day are eligible, 7.0 judged, about $0.60 a day.')
  assert.ok(L.previewLines({ known_price: true, eligible_per_day: 1, judged_per_day: 1, cost_per_day_usd: 5, would_hit_cap: true, capped_cost_per_day_usd: 2 })[1].includes('over the daily cap'))
  assert.match(L.previewLines({ known_price: false, eligible_per_day: 3 })[0], /price is unknown/)
  assert.deepEqual(L.previewErrors({ errors: [{ field: 'name', message: 'x' }] }), ['name: x'])
  assert.deepEqual(L.previewLines(null), [])
})

test('collection members: ordering, request body, pinned versions only for judges', () => {
  const rows = [
    { kind: 'judge', id: 'j1', version: '2', pass_bar: '0.7', weight: '1' },
    { kind: 'metric', id: 'json_correctness', version: '', pass_bar: '1', weight: '2' },
  ]
  assert.deepEqual(L.membersBody(rows), [{ kind: 'judge', id: 'j1', pass_bar: 0.7, weight: 1, version: 2 }, { kind: 'metric', id: 'json_correctness', pass_bar: 1, weight: 2 }])
  assert.deepEqual(L.moveMember(rows, 0, 1).map((m) => m.id), ['json_correctness', 'j1'])
  assert.equal(L.moveMember(rows, 0, -1), rows)
  assert.equal(L.moveMember(rows, 1, 1), rows)
  assert.deepEqual(L.membersToForm([{ kind: 'judge', id: 'j', version: 1, pass_bar: 0.5, weight: 1 }]), [{ kind: 'judge', id: 'j', version: '1', pass_bar: '0.5', weight: '1' }])
  assert.equal(L.blankMember(SCHEMA).kind, 'judge')
  const body = L.createCollectionBody({ name: ' C ', slug: 'c', description: '', scope_kind: 'workspace' }, rows)
  assert.equal(body.name, 'C')
  assert.equal(body.members.length, 2)
})

test('items for a test or apply need a question and an answer; the verdict is worded from Rust rows', () => {
  const items = L.itemsBody([{ input: 'q', response: 'a', context: '' }, { input: '', response: 'a' }, { input: 'q2', response: 'a2', context: 'c' }])
  assert.deepEqual(items, [{ item_id: 'item-1', input: 'q', response: 'a' }, { item_id: 'item-2', input: 'q2', response: 'a2', context: 'c' }])
  const lines = L.verdictLines({ pass: false, members: [{ name: 'helpful', score: 0.5, pass_bar: 0.7, pass: false }, { name: 'faithful', score: null, pass_bar: 0.5, pass: null }] })
  assert.deepEqual(lines, ['The collection does not pass.', 'helpful: 0.50 against 0.70 fails', 'faithful: no score against 0.50'])
})

test('execution log: URL, paging, retry, spend strip', () => {
  assert.equal(L.executionsUrl({ state: 'failed', agent: 'a b', limit: 50, offset: 100 }), '/api/judge-executions?state=failed&agent=a%20b&limit=50&offset=100')
  assert.ok(L.executionsUrl({ format: 'csv' }).endsWith('&format=csv'))
  assert.deepEqual(L.pageInfo(120, 50, 50), { from: 51, to: 100, total: 120, prev: 0, next: 100 })
  assert.deepEqual(L.pageInfo(0, 50, 0), { from: 0, to: 0, total: 0, prev: null, next: null })
  assert.equal(L.canRetry({ state: 'failed', trigger: 'rule' }, SCHEMA), true)
  assert.equal(L.canRetry({ state: 'dead', trigger: 'rule' }, SCHEMA), true)
  assert.equal(L.canRetry({ state: 'done', trigger: 'rule' }, SCHEMA), false)
  assert.equal(L.canRetry({ state: 'failed', trigger: 'test' }, SCHEMA), false)
  assert.equal(L.canRetry({ state: 'failed', trigger: 'rule' }, { ...SCHEMA, can_write: false }), false)
  assert.equal(L.canRetry({ state: 'failed', trigger: 'rule' }, { ...SCHEMA, kill_switch: true }), false)
  assert.equal(L.stateText({ state: 'skipped', skip_code: 'rule_cap' }), 'skipped: rule_cap')
  const strip = L.spendStrip({ workspace: { spent_usd: 1, cap_usd: 5 }, kill_switch: false, queue_depth: 4, error_rate: 0.125 })
  assert.deepEqual(strip.map((t) => t.value), ['$1.00 of $5.00', 'off', '4', '12.5%'])
  assert.equal(L.spendStrip({ workspace: {}, error_rate: null }).find((t) => t.id === 'errors').value, 'n/a')
  assert.equal(L.ruleSpendLine({ name: 'R', spent_usd: 2, cap_usd: 2, paused_reason: 'cap' }), 'R: $2.00 of $2.00 (paused: cap)')
})

test('the flag gate reads exactly true from the catalog context', () => {
  assert.equal(L.flagOn({ judges_rules: true }), true)
  assert.equal(L.flagOn({ judges_rules: 'true' }), false)
  assert.equal(L.flagOn(null), false)
  assert.equal(L.flagOn({ widget_dashboards: true }), false)
})

test('the four tabs', () => {
  assert.deepEqual(JUDGE_TABS.map((t) => t.id), ['judges', 'rules', 'collections', 'judge-log'])
  assert.deepEqual(JUDGE_TABS.map((t) => t.label), ['Judges', 'Rules', 'Collections', 'Judge log'])
})
