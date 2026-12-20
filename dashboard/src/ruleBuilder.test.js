import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { pathToFileURL } from 'node:url'
import {
  ruleOnly, uniqueId, newRule, fromTemplate, normalizeWhen, kids, rawAt, updateAt, removeAt, toggleNot, addLeaf, addGroup,
  setGroupKind, condField, metricsFor, opsFor, actionsFor, actionDef, coerceValue, valueText, newAction, setParam,
  enforceConfirm, cacheWarnings, builtinThreshold, setBuiltinThreshold, errorsByField, errorsAt, sortRuleRows,
  REPEAT_MODES, repeatOf, setRepeat, stepAmount, repeatProbe, fitRepeat, repeatEditable, repeatSummary,
  ruleRowSummary, saveRule, exportRules, isModerationRule, actionsForRule, parseImport, importPlan, runImport, channelDraft, channelBody, firingRow, firingsUrl, importConfirm,
} from './ruleBuilder.js'
import { engineFrom, serverEngine, instantiateFresh, loadRulesEngine, resetRulesEngine } from './rulesWasm.js'

const require = createRequire(import.meta.url)
const wasm = require('../.wasm-node/cc_wasm.js')
const engine = engineFrom(wasm)
const cat = JSON.parse(wasm.rules_catalogue())
const OPUS = { id: 'opus', name: 'Opus', mode: 'shadow', on: 'before_request', scope: 'session',
  when: { all: [{ metric: 'session.cost_usd', op: '>', value: 50 }, { metric: 'request.model', op: 'starts_with', value: 'claude-opus' }] },
  then: [{ action: 'switch_model', to: 'claude-sonnet-5-5' }] }
const BUILTIN = { id: 'builtin.session_usd', name: 'Session spend (incl. subagents)', enabled: true, on: 'before_request', scope: 'session',
  when: { metric: 'session.cost_usd', op: '>=', value: 20 }, then: [{ action: 'warn' }] }
const fakeFetch = (status, body, seen = []) => async (path, init) => { seen.push({ path, init }); return { ok: status < 300, status, json: async () => body } }

test('new rules and templates validate in the WASM engine', async () => {
  const r = newRule(['my-rule'])
  assert.equal(r.id, 'my-rule-2')
  assert.equal(r.mode, 'shadow')
  assert.deepEqual(await engine.validate([r]), { ok: true, errors: [], count: 1 })
  assert.match((await engine.describe(r)).text, /warn/)
  const templates = await engine.templates()
  assert.equal(templates.length, 8)
  const ids = templates.map((t) => t.id)
  for (const t of templates) {
    const made = fromTemplate(t, ids)
    assert.equal(made.id, `${t.id}-2`)
    assert.equal((await engine.validate([made])).ok, true, t.id)
  }
})

test('uniqueId cleans and numbers ids', () => {
  assert.equal(uniqueId('My Rule!', []), 'my-rule')
  assert.equal(uniqueId('a', ['a', 'a-2']), 'a-3')
  assert.equal(uniqueId('', []), 'rule')
})

test('condition tree edits keep a valid rule and name the engine field paths', async () => {
  let when = normalizeWhen({ metric: 'session.cost_usd', op: '>', value: 1 })
  assert.deepEqual(when, { all: [{ metric: 'session.cost_usd', op: '>', value: 1 }] })
  when = addGroup(when, [])
  assert.equal(kids(when).length, 2)
  when = addLeaf(when, [1], { metric: 'request.model', op: 'starts_with', value: 'claude' })
  when = setGroupKind(when, [1], 'any')
  when = toggleNot(when, [1])
  assert.equal(rawAt(when, [1]).not.any.length, 2)
  assert.equal(condField(when, [1, 1]), 'when.all[1].not.any[1]')
  when = updateAt(when, [1, 1], (l) => ({ ...l, value: 'claude-opus' }))
  assert.equal(rawAt(when, [1, 1]).value, 'claude-opus')
  assert.equal((await engine.validate([{ ...OPUS, when }])).ok, true)
  when = removeAt(when, [1, 0])
  assert.equal(rawAt(when, [1]).not.any.length, 1)
  when = toggleNot(when, [1])
  assert.deepEqual(Object.keys(rawAt(when, [1])), ['any'])
})

test('a wrong value type is reported at its row', async () => {
  const bad = { ...OPUS, when: updateAt(OPUS.when, [0], (l) => ({ ...l, value: coerceValue('number', '>', 'fifty') })) }
  const v = await engine.validate([bad])
  assert.equal(v.ok, false)
  const byField = errorsByField(v.errors)
  assert.ok(byField['when.all[0].value'], JSON.stringify(v.errors))
  assert.equal(errorsAt(byField, condField(bad.when, [0])).length, 1)
  assert.equal(errorsAt(byField, condField(bad.when, [1])).length, 0)
})

test('catalogue lookups follow the trigger', () => {
  const tr = metricsFor(cat, 'tool_result').flatMap((g) => g.metrics.map((m) => m.name))
  assert.ok(tr.includes('tool.duration_s'))
  assert.ok(!tr.includes('request.model'))
  assert.deepEqual(metricsFor(cat, 'before_request').map((g) => g.group).slice(0, 2), ['request', 'session'])
  assert.ok(opsFor(cat, 'request.model').includes('starts_with'))
  assert.deepEqual(opsFor(cat, 'nope'), [])
  const tick = actionsFor(cat, 'tick').map((a) => a.name)
  assert.ok(tick.includes('warn') && tick.includes('notify'))
  assert.ok(!tick.includes('switch_model') && !tick.includes('delay'))
})

test('moderation metrics stay out of the condition builder; moderation rules are recognised', () => {
  const names = metricsFor(cat, 'before_request').flatMap((g) => g.metrics.map((m) => m.name))
  assert.ok(!names.some((n) => n.startsWith('moderation.')))
  assert.ok(cat.metrics.some((m) => m.name === 'moderation.hate' && m.builtin_only))
  assert.ok(isModerationRule({ id: 'builtin.moderation.hate' }))
  assert.ok(!isModerationRule({ id: 'builtin.session_usd' }) && !isModerationRule(null))
  assert.ok(actionsFor(cat, 'before_request').some((a) => a.name === 'redact'))
})

test('the action list follows the rule kind: redact only on moderation rules, each category its valid first action', () => {
  const names = (rule) => actionsForRule(cat, rule).map((a) => a.name)
  const user = { id: 'mine', on: 'before_request' }
  assert.ok(!names(user).includes('redact') && names(user).includes('warn'))
  const mod = (c) => ({ id: `builtin.moderation.${c}`, on: 'before_request' })
  assert.deepEqual(names(mod('hate')).filter((n) => ['warn', 'redact', 'block'].includes(n)).sort(), ['block', 'redact', 'warn'])
  assert.deepEqual(names(mod('sexual_minors')).filter((n) => ['warn', 'redact', 'block'].includes(n)), ['block'])
  assert.deepEqual(names(mod('self_harm')).filter((n) => ['warn', 'redact', 'block'].includes(n)), ['warn'])
  assert.ok(!names(mod('hate')).includes('delay') && !names(mod('hate')).includes('switch_model'))
  assert.ok(names(mod('hate')).includes('notify'))
})

test('value and parameter coercion', () => {
  assert.equal(coerceValue('number', '>', ' 12.5 '), 12.5)
  assert.equal(coerceValue('number', '>', 'x'), 'x')
  assert.equal(coerceValue('bool', '==', 'true'), true)
  assert.deepEqual(coerceValue('string', 'in', 'a, b,,c'), ['a', 'b', 'c'])
  assert.deepEqual(coerceValue('number', 'in', '1, 2'), [1, 2])
  assert.equal(valueText(['a', 'b']), 'a, b')
  assert.equal(valueText(null), '')
  const rl = newAction(actionDef(cat, 'rate_limit'))
  assert.deepEqual(rl, { action: 'rate_limit', per_min: 1 })
  assert.deepEqual(setParam(rl, { name: 'per_min', type: 'integer', required: true }, '20'), { action: 'rate_limit', per_min: 20 })
  assert.deepEqual(setParam({ action: 'warn', message: 'x' }, { name: 'message', type: 'string', required: false }, ' '), { action: 'warn' })
})

test('builtin rules only change threshold and enabled', async () => {
  assert.equal(builtinThreshold(BUILTIN), '20')
  const off = setBuiltinThreshold(BUILTIN, '')
  assert.equal(off.when.value, null)
  assert.deepEqual({ ...off, when: { ...off.when, value: 20 } }, BUILTIN)
  assert.equal((await engine.validate([off])).ok, true)
  const higher = setBuiltinThreshold(BUILTIN, '25')
  assert.equal(higher.when.value, 25)
  assert.equal((await engine.validate([higher])).ok, true)
  const blockRule = { ...BUILTIN, id: 'builtin.cache_loss_usd.block', when: { all: [{ metric: 'request.cache_loss_usd', op: '>=', value: null }, { metric: 'request.cache_loss_cause', op: 'starts_with', value: 'model changed' }] } }
  const set = setBuiltinThreshold(blockRule, '3')
  assert.equal(set.when.all[0].value, 3)
  assert.deepEqual(set.when.all[1], blockRule.when.all[1])
})

test('enforcing a request-changing rule asks first, naming the cache cost', () => {
  assert.equal(enforceConfirm(cat, OPUS), null, 'shadow rules do nothing, so no question')
  const ask = enforceConfirm(cat, { ...OPUS, mode: 'enforce' })
  assert.match(ask, /Switch model/)
  assert.match(ask, /re-cache/)
  assert.deepEqual(cacheWarnings(cat, OPUS), ['Switch model'])
  assert.equal(enforceConfirm(cat, { ...OPUS, mode: 'enforce', then: [{ action: 'warn' }] }), null)
  const throttled = { ...OPUS, mode: 'enforce', then: [{ action: 'delay', seconds: 2 }] }
  assert.ok(!/re-cache/.test(enforceConfirm(cat, throttled)), 'a throttle asks without the cache sentence')
  assert.equal(enforceConfirm(cat, { ...OPUS, mode: 'enforce' }, { ...OPUS, mode: 'enforce' }), null, 'already enforcing the same actions')
})

test('rule list: built-ins first, then newest custom rules; row summary', () => {
  const rows = sortRuleRows([
    { id: 'b', updated_at: '2026-10-10T00:00:00Z' }, { id: 'builtin.loop' }, { id: 'a', updated_at: '2026-10-12T00:00:00Z' }, { id: 'c', updated_at: null },
  ])
  assert.deepEqual(rows.map((r) => r.id), ['builtin.loop', 'a', 'b', 'c'])
  const s = ruleRowSummary({ id: 'x', enabled: true, mode: 'shadow', then: [{ action: 'switch_model' }, { action: 'notify' }], fired_7d: 2, would_fire_7d: 5, last_fired_at: null, errors: [], active: true })
  assert.deepEqual(s, { status: 'on', mode: 'shadow', kind: 'custom', actions: 'switch_model, notify', counts: '2 fired · 5 would fire (7 d)', last: 'never' })
  assert.equal(ruleRowSummary({ id: 'builtin.loop', enabled: false, then: [] }).status, 'off')
  assert.equal(ruleRowSummary({ id: 'y', errors: [{ message: 'bad' }], then: [] }).status, 'error')
})

test('saveRule posts only rule fields and returns the server errors', async () => {
  const seen = []
  const ok = await saveRule({ ...OPUS, fired_7d: 3, description: 'x' }, fakeFetch(200, { ok: true, id: 'opus', version: 2 }, seen))
  assert.deepEqual(ok, { ok: true, id: 'opus', version: 2 })
  assert.equal(seen[0].path, '/api/rules')
  assert.deepEqual(JSON.parse(seen[0].init.body), ruleOnly(OPUS))
  const bad = await saveRule(OPUS, fakeFetch(400, { error: 'invalid rule', errors: [{ rule_id: 'opus', field: 'id', message: 'm' }] }))
  assert.deepEqual(bad, { ok: false, error: 'invalid rule', errors: [{ rule_id: 'opus', field: 'id', message: 'm' }] })
})

test('the loader falls back to the server engine when WASM cannot load', async () => {
  resetRulesEngine()
  const seen = []
  const en = await loadRulesEngine({ load: async () => { throw new Error('blocked') }, fetcher: fakeFetch(200, { ok: true, errors: [], count: 1 }, seen) })
  assert.equal(en.source, 'server')
  assert.equal(en.fallbackReason, 'blocked')
  assert.deepEqual(await en.validate([OPUS]), { ok: true, errors: [], count: 1 })
  assert.equal(seen[0].path, '/api/rules/validate')
  const tplSeen = []
  const tpls = await serverEngine(fakeFetch(200, [{ id: 't1', rule: OPUS }], tplSeen)).templates()
  assert.deepEqual(tpls, [{ id: 't1', rule: OPUS }])
  assert.equal(tplSeen[0].path, '/api/rules/templates')
  resetRulesEngine()
  const en2 = await loadRulesEngine({ load: async () => wasm })
  assert.equal(en2.source, 'browser')
  resetRulesEngine()
})

test('a WASM trap discards the instance: that call uses the server, the next call a fresh instance', async () => {
  resetRulesEngine()
  const seen = []
  let loads = 0
  const load = async () => {
    loads += 1
    if (loads > 1) return wasm
    return { ...wasm, rules_validate: () => { throw new WebAssembly.RuntimeError('unreachable') } }
  }
  const en = await loadRulesEngine({ load, fetcher: fakeFetch(200, { ok: true, errors: [], count: 7 }, seen) })
  assert.equal(en.source, 'browser')
  assert.equal((await en.validate([OPUS])).count, 7, 'the trapped call is answered by the server engine')
  assert.equal(seen[0].path, '/api/rules/validate')
  assert.equal(loads, 1)
  assert.deepEqual(await en.validate([OPUS]), { ok: true, errors: [], count: 1 }, 'next call runs on a fresh instance')
  assert.equal(loads, 2)
  assert.equal(seen.length, 1)
  // an ordinary error from the module is not a trap and is not swallowed
  resetRulesEngine()
  const bad = await loadRulesEngine({ load: async () => ({ ...wasm, rules_catalogue: () => { throw new Error('plain') } }), fetcher: fakeFetch(200, {}) })
  await assert.rejects(bad.catalogue(), /plain/)
  assert.equal(seen.length, 1)
  resetRulesEngine()
})

test('a trap inside describe is not turned into a rule error: server answers, next call is fresh', async () => {
  resetRulesEngine()
  let loads = 0
  const load = async () => {
    loads += 1
    return loads === 1 ? { ...wasm, rules_describe: () => { throw new WebAssembly.RuntimeError('unreachable') } } : wasm
  }
  const seen = []
  const en = await loadRulesEngine({ load, fetcher: fakeFetch(200, { description: 'from server' }, seen) })
  assert.deepEqual(await en.describe(OPUS), { text: 'from server', errors: [] })
  assert.equal(seen[0].path, '/api/rules/describe')
  assert.equal(en.source, 'server', 'source names the engine that answered')
  assert.match((await en.describe(OPUS)).text, /switch/i)
  assert.equal(loads, 2)
  assert.equal(en.source, 'browser')
  // an ordinary invalid-rule error from describe is still a rule error
  assert.equal((await engineFrom(wasm).describe({ id: 'x' })).errors.length > 0, true)
  resetRulesEngine()
})

test('a failed reload after a trap serves the call from the server without throwing', async () => {
  resetRulesEngine()
  let loads = 0
  const load = async () => {
    loads += 1
    if (loads === 1) return { ...wasm, rules_validate: () => { throw new WebAssembly.RuntimeError('unreachable') } }
    throw new Error('offline')
  }
  const seen = []
  const en = await loadRulesEngine({ load, fetcher: fakeFetch(200, { ok: true, errors: [], count: 3 }, seen) })
  assert.equal((await en.validate([OPUS])).count, 3)
  assert.equal((await en.validate([OPUS])).count, 3, 'reload fails -> server, no exception')
  assert.equal(en.source, 'server')
  resetRulesEngine()
})

test('the real web-target loader yields a distinct instance with its own memory on each reload', async () => {
  const bytes = readFileSync(new URL('./wasm/cc_wasm_bg.wasm', import.meta.url))
  const source = await WebAssembly.compile(bytes)
  const importGlue = (n) => import(`${pathToFileURL(new URL('./wasm/cc_wasm.js', import.meta.url).pathname.replace(/^\/(\w:)/, '$1')).href}?copy=${n}`)
  const a = await instantiateFresh(importGlue, source)
  const b = await instantiateFresh(importGlue, source)
  assert.notEqual(a, b, 'a new glue copy, not the cached one')
  assert.notEqual(await a.default(), await b.default(), 'each copy owns its own exports')
  assert.notEqual((await a.default()).memory, (await b.default()).memory, 'and its own linear memory')
  assert.equal(JSON.parse(b.rules_validate(JSON.stringify([OPUS]))).ok, true)
  assert.equal(JSON.parse(a.rules_validate(JSON.stringify([OPUS]))).ok, true)
})

test('export writes rule fields only, built-ins first; import reads both shapes', () => {
  const text = exportRules([{ ...OPUS, fired_7d: 1, updated_at: '2026-10-10T00:00:00Z' }, { ...BUILTIN, description: 'x' }])
  const v = JSON.parse(text)
  assert.deepEqual(v.rules.map((r) => r.id), ['builtin.session_usd', 'opus'])
  assert.equal(v.rules[1].fired_7d, undefined)
  assert.deepEqual(parseImport(text).rules.map((r) => r.id), ['builtin.session_usd', 'opus'])
  assert.deepEqual(parseImport(JSON.stringify([OPUS])).rules, [ruleOnly(OPUS)])
  assert.match(parseImport('nope').error, /not JSON/)
  assert.match(parseImport('{"x": 1}').error, /expected/)
})

test('import saves nothing when any rule is invalid', async () => {
  const seen = []
  const bad = { ...OPUS, id: 'bad', when: { all: [{ metric: 'nope', op: '>', value: 1 }] } }
  const res = await runImport(engine, JSON.stringify([OPUS, bad]), [], fakeFetch(200, { ok: true, id: 'x', version: 1 }, seen))
  assert.equal(res.ok, false)
  assert.match(res.error, /nothing imported/)
  assert.equal(res.errors[0].rule_id, 'bad')
  assert.deepEqual(res.saved, [])
  assert.equal(seen.length, 0, 'no POST /api/rules')
  const notJson = await runImport(engine, '{', [], fakeFetch(200, {}, seen))
  assert.equal(notJson.ok, false)
  assert.equal(seen.length, 0)
})

test('import checks against the rules already there and reports a part-way failure', async () => {
  const dupInFile = await importPlan(engine, [OPUS, OPUS], [])
  assert.equal(dupInFile.ok, false)
  const existingBroken = { id: 'old', on: 'tick', when: { all: [{ metric: 'gone', op: '>', value: 1 }] }, then: [{ action: 'warn' }] }
  assert.equal((await importPlan(engine, [OPUS], [existingBroken])).ok, true, 'an existing broken rule does not block an import')
  let n = 0
  const flaky = async () => { n += 1; return n === 1 ? { ok: true, status: 200, json: async () => ({ ok: true, id: 'opus', version: 1 }) } : { ok: false, status: 400, json: async () => ({ error: 'invalid rule', errors: [] }) } }
  const res = await runImport(engine, JSON.stringify([OPUS, { ...OPUS, id: 'opus-b' }]), [], flaky)
  assert.deepEqual({ ok: res.ok, saved: res.saved, failed: res.failed }, { ok: false, saved: ['opus'], failed: 'opus-b' })
})

test('channel drafts never carry the masked URL back', () => {
  const d = channelDraft({ id: 'slack-ops', kind: 'webhook', config: { url: 'https://hooks.example.com/…', format: 'slack' } })
  assert.deepEqual(d, { id: 'slack-ops', kind: 'webhook', url: '', maskedUrl: 'https://hooks.example.com/…', format: 'slack', isNew: false })
  assert.deepEqual(channelBody(d), { id: 'slack-ops', kind: 'webhook', config: { format: 'slack' } })
  assert.deepEqual(channelBody({ ...d, url: ' https://example.com/x ' }), { id: 'slack-ops', kind: 'webhook', config: { format: 'slack', url: 'https://example.com/x' } })
  assert.deepEqual(channelBody({ ...channelDraft(null), id: 'desk', kind: 'desktop' }), { id: 'desk', kind: 'desktop', config: {} })
})

test('firing rows link to the root run', () => {
  const f = { id: 7, created_at: '2026-10-13T10:05:00Z', rule_id: 'r', rule_name: 'R', run_id: 'child', root_run_id: 'root', trigger: 'before_request', mode: 'enforce', outcome: 'done', matched: { 'session.cost_usd': 5.4321 }, actions: [{ action: 'warn', outcome: 'done' }] }
  const row = firingRow(f)
  assert.equal(row.runUrl, '/runs/root')
  assert.equal(row.matched, 'session.cost_usd=5.43')
  assert.equal(row.actions, 'warn (done)')
  assert.equal(firingsUrl({ rule: 'a b', limit: 50 }), '/api/rules/firings?rule=a+b&limit=50')
})

test('import turns every kind of failure into a report instead of a throw', async () => {
  const seen = []
  const ok = fakeFetch(200, { ok: true, id: 'x', version: 1 }, seen)
  const nonObj = await runImport(engine, JSON.stringify([OPUS, null]), [], ok)
  assert.equal(nonObj.ok, false)
  assert.match(nonObj.error, /rule 2 .* not an object/)
  assert.equal(seen.length, 0)
  const boom = { validate: async () => { throw new Error('engine down') } }
  const v = await runImport(boom, JSON.stringify([OPUS]), [], ok)
  assert.deepEqual({ ok: v.ok, saved: v.saved }, { ok: false, saved: [] })
  assert.match(v.error, /engine down/)
  let n = 0
  const drops = async () => { n += 1; if (n === 2) throw new Error('network down'); return { ok: true, status: 200, json: async () => ({ ok: true, id: 'x', version: 1 }) } }
  const res = await runImport(engine, JSON.stringify([OPUS, { ...OPUS, id: 'b' }, { ...OPUS, id: 'c' }]), [], drops)
  assert.deepEqual({ ok: res.ok, saved: res.saved, failed: res.failed, notSaved: res.notSaved }, { ok: false, saved: ['opus'], failed: 'b', notSaved: ['c'] })
  assert.match(res.error, /network down/)
})

test('import errors are labelled by the imported rule once, not by the combined list', async () => {
  const existing = [{ ...OPUS, id: 'e1' }, { ...OPUS, id: 'e2' }]
  const noId = { on: 'tick', when: { all: [{ metric: 'session.cost_usd', op: '>', value: 1 }] }, then: [{ action: 'warn' }] }
  const plan = await importPlan(engine, [OPUS, noId], existing)
  assert.equal(plan.ok, false)
  assert.ok(plan.errors.every((e) => e.rule_id === '#1'), JSON.stringify(plan.errors))
  const keys = plan.errors.map((e) => `${e.rule_id}|${e.field}|${e.message}`)
  assert.equal(new Set(keys).size, keys.length, 'each error once')
})

test('import asks once about enforcing rules and overwritten ids', () => {
  const shadow = { ...OPUS, mode: 'shadow' }
  assert.equal(importConfirm(cat, [shadow], []), null)
  const live = { ...OPUS, id: 'live', mode: 'enforce' }
  const q = importConfirm(cat, [live, { ...BUILTIN, mode: 'shadow' }], [BUILTIN])
  assert.match(q, /1 imported rule is in enforce mode/)
  assert.match(q, /overwritten: builtin\.session_usd/)
  assert.match(q, /re-cache/)
})

test('the Repeat control: modes, steps, defaults, and the engine checks what it builds', async () => {
  assert.deepEqual(REPEAT_MODES.map((m) => m.mode), ['crossing', 'per_turn', 'every_request'])
  assert.deepEqual(cat.repeat.modes.map((m) => m.mode), ['crossing', 'per_turn', 'every_request'])
  // absent repeat: the built-in spend and turn warnings read as crossing / double, everything else every request
  assert.deepEqual(repeatOf(BUILTIN, cat), { mode: 'crossing', step: 'double' })
  assert.deepEqual(repeatOf({ ...BUILTIN, id: 'builtin.session_turns' }, cat), { mode: 'crossing', step: 'double' })
  assert.deepEqual(repeatOf({ ...BUILTIN, id: 'builtin.loop' }, cat), { mode: 'every_request', step: '' })
  assert.deepEqual(repeatOf({ id: 'mine' }, cat), { mode: 'every_request', step: '' })
  assert.deepEqual(repeatOf({ id: 'mine', repeat: 'per_turn' }), { mode: 'per_turn', step: '' })
  assert.deepEqual(repeatOf({ id: 'mine', repeat: { mode: 'crossing', step: '+20' } }), { mode: 'crossing', step: '+20' })
  // the form builds the JSON, ruleOnly keeps it, the WASM engine validates and describes it
  const warn = { id: 'spend', on: 'before_request', scope: 'session', when: { all: [{ metric: 'session.cost_usd', op: '>', value: 20 }] }, then: [{ action: 'warn' }] }
  const plus = setRepeat(warn, 'crossing', '+20')
  assert.deepEqual(ruleOnly(plus).repeat, { mode: 'crossing', step: '+20' })
  assert.equal(stepAmount(plus.repeat.step), '20')
  assert.equal((await engine.validate([plus])).ok, true)
  assert.match((await engine.describe(plus)).text, /again at \$40\.00, \$60\.00 and so on \(every \$20\.00\)/)
  const dbl = setRepeat(warn, 'crossing', 'double')
  assert.match((await engine.describe(dbl)).text, /first reaches \$20\.00, again at \$40\.00, \$80\.00, \$160\.00/)
  assert.deepEqual(setRepeat(dbl, 'per_turn').repeat, { mode: 'per_turn' })
  assert.match((await engine.describe(setRepeat(warn, 'per_turn'))).text, /at most once per turn/)
  // a bad amount is the engine's error on the repeat field
  const bad = await engine.validate([setRepeat(warn, 'crossing', '+0')])
  assert.equal(bad.ok, false)
  assert.ok(errorsByField(bad.errors).repeat.some((m) => /above 0/.test(m)))
  const none = await engine.validate([setRepeat({ ...warn, when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude' }] } }, 'crossing')])
  assert.ok(errorsByField(none.errors).repeat.some((m) => /watches a number metric/.test(m)))
  // blocks, stops, edits and throttles are never held back: the control says so; built-in blocks have no control
  const applies = async (r) => (await engine.repeatView(repeatProbe(r), 0)).applies
  assert.equal(await applies(warn), true)
  assert.equal(await applies({ ...warn, then: [{ action: 'warn' }, { action: 'block' }] }), false)
  assert.equal(await applies(OPUS), false)
  assert.equal(await applies({ ...warn, then: [{ action: 'rate_limit', per_min: 5 }] }), false)
  assert.equal(await applies({ ...warn, then: [{ action: 'warn' }, { action: 'audit' }] }), true)
  assert.equal(await engine.repeatView({ id: 1 }, 0), null)
  assert.equal(repeatEditable(BUILTIN), true)
  assert.equal(repeatEditable({ id: 'builtin.session_usd.block' }), false)
  assert.equal(repeatEditable({ id: 'builtin.stopped' }), false)
  assert.equal(repeatEditable({ id: 'builtin.moderation.hate' }), false)  // moderation rules have no repeat
  assert.equal(repeatEditable(warn), true)
  // a built-in spend warning with repeat stays canonical; a built-in block with one is refused
  assert.equal((await engine.validate([setRepeat(BUILTIN, 'every_request')])).ok, true)
  const blk = await engine.validate([{ id: 'builtin.session_usd.block', on: 'before_request', scope: 'session',
    when: { metric: 'session.cost_usd', op: '>=', value: null }, then: [{ action: 'block' }], repeat: 'per_turn' }])
  assert.equal(blk.ok, false)
  assert.match(repeatSummary({ mode: 'crossing', step: 'double' }), /each doubling, at most once per turn/)
  assert.match(repeatSummary({ mode: 'crossing', step: '+5' }), /every 5 above it/)
  // the new-rule default and the spend template use crossing / double
  assert.deepEqual(newRule([]).repeat, { mode: 'crossing', step: 'double' })
  const t = (await engine.templates()).find((x) => x.id === 'session-spend-warn')
  assert.deepEqual(t.rule.repeat, { mode: 'crossing', step: 'double' })
  assert.deepEqual(fromTemplate(t, []).repeat, { mode: 'crossing', step: 'double' })
})

test('a crossing nobody chose falls back to every_request when the metric stops being a number', async () => {
  const r = newRule([])
  assert.deepEqual(r.repeat, { mode: 'crossing', step: 'double' })
  const v = await engine.repeatView(repeatProbe(r), 0)
  assert.equal(v.metric, 'session.cost_usd')
  assert.equal(fitRepeat(r, v, false), r)
  const text = { ...r, when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude' }] } }
  assert.equal((await engine.validate([text])).ok, false)  // crossing has nothing to watch
  const tv = await engine.repeatView(repeatProbe(text), 0)
  assert.equal(tv.metric, null)
  const fitted = fitRepeat(text, tv, false)
  assert.deepEqual(fitted.repeat, { mode: 'every_request' })
  assert.equal((await engine.validate([fitted])).ok, true)
  // chosen by the user: left alone (the engine's error explains it)
  assert.equal(fitRepeat(text, tv, true), text)
  // the server engine asks the same question over HTTP
  const seen = []
  const srv = serverEngine(fakeFetch(200, { applies: true, metric: null }, seen))
  assert.deepEqual(await srv.repeatView(text, 3), { applies: true, metric: null })
  assert.equal(seen[0].path, '/api/rules/repeat-view')
  assert.deepEqual(JSON.parse(seen[0].init.body), { rule: text, value: 3 })
})
