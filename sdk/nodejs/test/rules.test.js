'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { RuleEngine, RulesError, RulesUnavailable } = require('../rules')

const T0 = 1791779400
const PANIC_TOKEN = 'cc-rules: panic on the next engine call (tests only)'
const WARN = { id: 'always', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude' }] }, then: [{ action: 'warn' }] }
const BODY = { model: 'claude-opus-5-5', max_tokens: 1024, messages: [{ role: 'user', content: 'hello' }] }

test('the engine takes rules and returns outcomes as objects', () => {
  const e = new RuleEngine([WARN])
  const out = e.beforeRequest({ run_id: 'r1', now: T0 }, BODY)
  assert.equal(out.block, null)
  assert.equal(out.request, null)
  assert.equal(out.turn_seq, 1)
  assert.equal(out.starts_turn, true)
  assert.ok(out.firings.some((f) => f.rule_id === 'always' && f.outcome === 'done'))
  assert.ok(e.rules().some((r) => r.id === 'builtin.session_usd'), 'built-ins are always present')
  const usage = e.afterResponse({ run_id: 'r1', request_id: out.request_id, usage: { input_tokens: 10, output_tokens: 1 }, now: T0 + 1 })
  assert.deepEqual(usage.edits, [])
  assert.equal(e.slotWait('r1', 'r1', out.request_id, T0 + 2).state, 'go')
  e.requestDone('r1', 'r1', out.request_id)
})

test('an invalid rule set throws RulesError and the previous rules keep running', () => {
  const e = new RuleEngine(JSON.stringify([WARN]))
  assert.throws(() => e.loadRules([{ id: 'bad', on: 'before_request', when: { all: [{ metric: 'nope', op: '>', value: 1 }] }, then: [{ action: 'warn' }] }]),
    (err) => err instanceof RulesError && err.errors[0].field === 'when.all[0].metric')
  assert.ok(e.beforeRequest({ run_id: 'r2', now: T0 }, BODY).firings.some((f) => f.rule_id === 'always'))
})

test('stateless helpers', () => {
  assert.deepEqual(RuleEngine.validate([WARN]), { ok: true, errors: [], count: 1 })
  assert.equal(RuleEngine.validate(WARN).ok, true)
  assert.match(RuleEngine.describe(WARN), /^Before each request, if the model starts with claude, warn\.$/)
  assert.throws(() => RuleEngine.describe({ ...WARN, then: [] }), (err) => err instanceof RulesError && err.errors[0].field === 'then')
  assert.equal(RuleEngine.catalogue().actions.length, 17)
  assert.equal(RuleEngine.templates().length, 8)
})

test('an engine panic is an Error, and the engine keeps working', () => {
  const e = new RuleEngine([WARN])
  assert.throws(() => e._n.armTestPanic('wrong'), /not a test/)
  e._n.armTestPanic(PANIC_TOKEN)
  assert.throws(() => e.beforeRequest({ run_id: 'r3', now: T0 }, BODY), /cc-rules engine panic/)
  assert.equal(e.beforeRequest({ run_id: 'r3', now: T0 + 1 }, BODY).block, null)
})

test('a missing addon is RulesUnavailable', () => {
  assert.throws(() => new RuleEngine([], { loadNative: () => { throw new Error('no addon here') } }),
    (err) => err instanceof RulesUnavailable && /no addon here/.test(err.message))
})

test('notifyMessage formats a notify action in the engine, secrets redacted', () => {
  const firing = { rule_id: 'r1', rule_name: 'Rule one', matched: { 'session.cost_usd': 5.5, 'session.turns': 3 }, run_id: 'c', root_run_id: 'root', message: 'over budget', format: 'slack', at: 1 }
  const slack = RuleEngine.notifyMessage(firing)
  assert.equal(slack.text, 'AgentQila: Rule one — over budget (session root, $5.50)')
  assert.deepEqual(slack.payload, { text: slack.text })
  const j = RuleEngine.notifyMessage({ ...firing, format: 'json', template: '{turns} turns', message: 'key sk-ant-api03-' + 'B'.repeat(30) })
  assert.deepEqual([j.payload.turns, j.payload.text, j.payload.run_url], [3, '3 turns', 'http://localhost:8741/runs/root'])
  assert.ok(j.payload.message.includes('[REDACTED:anthropic]') && !j.payload.message.includes('B'.repeat(30)))
  assert.throws(() => RuleEngine.notifyMessage([]))
})
