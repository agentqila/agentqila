import test from 'node:test'
import assert from 'node:assert/strict'
import { stepStates, nextStep, checkMessage, testOutcome, STEP_IDS } from './firstAgent.js'

const fam = (o = {}) => ({ family: 'anthropic', label: 'Anthropic', set: false, hint: null, updated_at: null, updated_by: null, source_in_use: 'none', ...o })
const keys = (o = {}) => ({ families: [fam(), fam({ family: 'openai', label: 'OpenAI' })], can_store: true, why_not: null, proxy_can_read: null, ...o })
const byId = s => Object.fromEntries(s.map(x => [x.id, x]))

test('nothing done: four steps in order, all to do, next is the provider key', () => {
  const s = stepStates({ keys: keys(), tokens: [], lastSeen: null })
  assert.deepEqual(s.map(x => x.id), STEP_IDS)
  assert.deepEqual(s.map(x => x.id), ['provider', 'token', 'connect', 'test'])
  assert.ok(s.every(x => x.state === 'todo' && typeof x.why === 'string' && x.why))
  assert.equal(nextStep(s), 'provider')
})

test('key stored: provider done, next is the token', () => {
  const s = stepStates({ keys: keys({ families: [fam({ set: true, hint: '…ab12', source_in_use: 'stored' })] }), tokens: [], lastSeen: null })
  assert.equal(byId(s).provider.state, 'done')
  assert.equal(nextStep(s), 'token')
})

test('a key from the environment also counts as done', () => {
  const s = stepStates({ keys: keys({ families: [fam({ source_in_use: 'env' })] }), tokens: [], lastSeen: null })
  assert.equal(byId(s).provider.state, 'done')
})

test('no key and nothing can be stored: provider blocked with the reason', () => {
  const s = stepStates({ keys: keys({ can_store: false, why_not: 'x' }), tokens: [], lastSeen: null })
  assert.equal(byId(s).provider.state, 'blocked')
  assert.equal(nextStep(s), 'token')
})

test('token exists: token done', () => {
  const s = stepStates({ keys: keys(), tokens: [{ token_id: 't1', status: 'active' }], lastSeen: null })
  assert.equal(byId(s).token.state, 'done')
  assert.equal(nextStep(s), 'provider')
})

test('a revoked token does not count', () => {
  const s = stepStates({ keys: keys(), tokens: [{ token_id: 't1', revoked_at: 123 }], lastSeen: null })
  assert.equal(byId(s).token.state, 'todo')
})

test('request seen: connect done; test done only when it was answered', () => {
  const k = keys({ families: [fam({ set: true, source_in_use: 'stored' })] })
  const tk = [{ token_id: 't' }]
  const refused = stepStates({ keys: k, tokens: tk, lastSeen: { reachable: true, count: 1, latest: { status: 401 } } })
  assert.equal(byId(refused).connect.state, 'done')
  assert.equal(byId(refused).test.state, 'todo')
  assert.equal(nextStep(refused), 'test')
  const ok = stepStates({ keys: k, tokens: tk, lastSeen: { reachable: true, count: 2, latest: { status: 200 } } })
  assert.equal(byId(ok).test.state, 'done')
  assert.equal(nextStep(ok), null)
})

test('viewer / forbidden: every step blocked, no next step', () => {
  const s = stepStates({ keys: { forbidden: true }, tokens: [], lastSeen: null })
  assert.ok(s.every(x => x.state === 'blocked' && /configuration access/.test(x.why)))
  assert.equal(nextStep(s), null)
})

test('nextStep of nothing is null', () => {
  assert.equal(nextStep([]), null)
  assert.equal(nextStep(null), null)
})

test('check message names the host that was checked, when known', () => {
  assert.ok(checkMessage({ state: 'valid', host: 'api.openai.com' }).text.endsWith('Checked against api.openai.com.'))
  assert.ok(!checkMessage({ state: 'valid' }).text.includes('Checked against'))
})

test('check messages: each state its own words; the server message is used', () => {
  const states = ['valid', 'rejected', 'rate_limited', 'unreachable', 'unknown']
  const out = states.map(st => checkMessage({ state: st, message: '' }))
  assert.equal(new Set(out.map(o => o.text)).size, states.length)
  assert.equal(checkMessage({ state: 'valid' }).tone, 'ok')
  assert.equal(checkMessage({ state: 'rejected' }).tone, 'warn')
  assert.ok(checkMessage({ state: 'rejected', message: 'The provider said no.' }).text.includes('The provider said no.'))
})

test('test outcome: success and each failure maps to a next step', () => {
  assert.equal(testOutcome({ ok: true, status: 200 }).kind, 'ok')
  assert.equal(testOutcome({ ok: false, status: 0, code: 'unreachable' }).kind, 'proxy_unreachable')
  assert.equal(testOutcome({ ok: false, status: 404, code: '' }).kind, 'address_wrong')
  assert.equal(testOutcome({ ok: false, status: 401, code: 'authentication_error' }).kind, 'key_rejected')
  assert.equal(testOutcome({ ok: false, status: 401, code: 'invalid_token' }).kind, 'token_rejected')
  assert.equal(testOutcome({ ok: false, status: 500, code: 'x' }).kind, 'other')
  for (const k of ['proxy_unreachable', 'address_wrong', 'key_rejected', 'token_rejected']) {
    const r = testOutcome({ ok: false, status: { proxy_unreachable: 0, address_wrong: 404, key_rejected: 401, token_rejected: 403 }[k], code: k === 'key_rejected' ? 'authentication_error' : k === 'proxy_unreachable' ? 'unreachable' : '' })
    assert.ok(r.next && r.step, k)
  }
})

test('save failure words: mapped by the server reason, never developer wording', async () => {
  const { saveFailWords } = await import('./firstAgent.js')
  const nodb = saveFailWords(503, { error: 'no writable database: a key cannot be stored', reason: 'no_database' })
  assert.equal(nodb.text, 'This install has no database it can save to. Ask an administrator to finish setup.')
  for (const reason of ['audit_failed', 'store_failed']) {
    assert.equal(saveFailWords(503, { error: 'x', reason }).text, 'The key was not saved because the record of the change could not be written. Try again; if it keeps failing, ask an administrator.')
  }
  const enc = saveFailWords(409, { error: 'set CC_ENCRYPTION_KEY (64 hex characters)', reason: 'encryption_key_missing' })
  assert.ok(enc.text.includes('Ask an administrator to set up the unlock key') && !/CC_/.test(enc.text) && /CC_ENCRYPTION_KEY/.test(enc.tech))
  assert.equal(saveFailWords(422, { error: 'The key is empty.', reason: 'The key is empty.' }).text, 'The key is empty.')
  assert.ok(!/writable|audit/.test(saveFailWords(500, { error: 'boom internal' }).text))
})

test('changing the provider clears the typed key and the check', async () => {
  const { FAMILY_CHANGE_RESET } = await import('./firstAgent.js')
  assert.deepEqual(FAMILY_CHANGE_RESET, { keyText: '', check: null })
})

const px = (replica, mode, o = {}) => ({ replica, mode, live: true, readable: true, reason: null, families: { anthropic: 'set', openai: 'unset' }, ...o })

test('proxyLines: each proxy with its mode in plain words and whether it can use pasted keys', async () => {
  const { proxyLines, MODE_WORDS } = await import('./firstAgent.js')
  assert.equal(MODE_WORDS.auto, 'uses pasted keys only when it has no key of its own')
  assert.equal(MODE_WORDS.on, 'prefers pasted keys')
  assert.equal(MODE_WORDS.off, 'ignores pasted keys')
  const l = proxyLines([px('proxy-a', 'auto'), px('proxy-b', 'on', { families: { anthropic: 'unreadable' } }), px('proxy-c', 'off', { readable: false }), px('proxy-d', 'on', { readable: null })])
  assert.deepEqual(l.map(x => x.id), ['proxy-a', 'proxy-b', 'proxy-c', 'proxy-d'])
  assert.equal(l[0].text, 'uses pasted keys only when it has no key of its own; can use them: yes')
  assert.equal(l[0].tone, 'ok')
  assert.ok(l[1].text.endsWith('can use them: no') && l[1].tone === 'warn')
  assert.ok(l[2].text.startsWith('ignores pasted keys') && l[2].tone === 'info')
  assert.ok(l[3].text.endsWith('can use them: unknown'), 'readable null: not known')
  assert.deepEqual(proxyLines(null), [])
  assert.ok(proxyLines([{ replica: 'x', mode: 'weird' }])[0].text.endsWith('can use them: unknown'))
})

test('modeNote: conditional wording, variable name only in tech', async () => {
  const { modeNote } = await import('./firstAgent.js')
  const a = modeNote([px('local', 'auto')])
  assert.ok(a.text.includes('uses a pasted key only when it has no key of its own'))
  assert.equal(a.text.split(/[.!?](\s|$)/).filter(x => x && x.trim()).length, 1, 'one sentence')
  assert.ok(a.text.includes('ask whoever runs the proxy to switch it to prefer pasted keys'))
  assert.ok(!/CC_/.test(a.text) && a.tech.includes('CC_PROXY_STORED_KEYS=on'))
  assert.ok(!/CC_/.test(modeNote([px('local', 'on')]).text))
  assert.ok(modeNote([px('local', 'off')]).text.includes('ignores pasted keys'))
  assert.ok(modeNote([px('a', 'auto'), px('b', 'on')]).text.includes('keeps using its own key if it already has one'))
  assert.equal(modeNote([px('a', 'on'), px('b', 'on')]), null)
  assert.equal(modeNote([]), null)
})

test('inUseWords and modeNote follow each proxy\'s in_use (final review F1)', async () => {
  const { inUseWords, modeNote, proxyLines } = await import('./firstAgent.js')
  const cur = { family: 'anthropic', set: true, source_in_use: 'stored' }
  const own = (mode, w, o = {}) => px('local', mode, { own_keys: { anthropic: w === 'env' }, in_use: { anthropic: w, openai: 'none' }, ...o })
  // the owner's setup: one auto proxy with its own key, a pasted key saved
  assert.equal(inUseWords(cur, [own('auto', 'env')]), "the proxy's own key")
  const n = modeNote([own('auto', 'env')], 'anthropic')
  assert.ok(n.text.includes('keeps using its own key') && n.text.includes('switch it to prefer pasted keys') && n.tech.includes('CC_PROXY_STORED_KEYS=on'))
  assert.ok(!/CC_/.test(n.text) && n.text.split(/[.!?](\s|$)/).filter(x => x && x.trim()).length === 1)
  assert.equal(inUseWords(cur, [own('auto', 'stored')]), 'pasted key')
  assert.equal(inUseWords(cur, [own('on', 'stored')]), 'pasted key')
  assert.equal(inUseWords(cur, [own('off', 'none')]), 'no key yet')
  // an older proxy (no in_use): never "pasted key" unless it prefers pasted keys
  assert.equal(inUseWords(cur, [px('local', 'auto')]), 'pasted key, unless the proxy has its own key')
  assert.equal(inUseWords(cur, [px('local', 'on')]), 'pasted key')
  assert.equal(inUseWords(cur, []), 'pasted key, unless the proxy has its own key')
  // several proxies: agreement or "depends"
  const two = [own('auto', 'env', { replica: 'a' }), own('on', 'stored', { replica: 'b' })]
  assert.ok(inUseWords(cur, two).startsWith('depends on the proxy'))
  const l = proxyLines(two, 'anthropic')
  assert.ok(l[0].text.endsWith('keeps its own key') && l[1].text.endsWith('uses the pasted key'))
  assert.ok(proxyLines([px('local', 'on', { fallback: true })], 'anthropic')[0].text.includes('other proxies are not reporting'))
})

test('servedBy: names the proxy only when the answer carries one', async () => {
  const { servedBy } = await import('./firstAgent.js')
  assert.equal(servedBy({ replica: 'proxy-b' }, [px('a', 'on'), px('proxy-b', 'on')]), 'It went through proxy proxy-b.')
  assert.equal(servedBy({}, [px('a', 'on'), px('b', 'on')]), 'It went through a proxy; this page cannot tell which one.')
  assert.equal(servedBy({}, [px('local', 'on')]), null)
})
