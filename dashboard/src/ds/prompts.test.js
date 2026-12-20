// The pure parts behind the Prompts page: label choices from the server schema, variable detection (the core's closed
// grammar), the line diff, request building (every write carries `base`), error words, and the header example.
import test from 'node:test'
import assert from 'node:assert/strict'
import { OTHER_LABEL, labelOptions, labelError, nameError, detectVariables, templateBytes, templateError, diffLines, promptRequest, baseFor,
  versionRows, labelRows, errorText, headerExample, rollbackWords, namespaceOptions, earlierVersions, MAX_DIFF_ROWS, previewOf, headerLabelOptions,
  writeAllowed, wordsError, friendlyError, guardWrite } from './prompts.js'

// What GET /api/prompts/schema answers (python/context_compiler/prompt_api.py prompt_schema).
const SCHEMA = { labels: ['production', 'staging', 'latest'], reserved_labels: ['production', 'staging', 'latest'], computed_labels: ['latest'],
  label_pattern: '^[a-z][a-z0-9_-]{0,31}$', name_pattern: '^[a-z][a-z0-9_-]{0,63}$', max_template_bytes: 65536, max_params_bytes: 16384, max_labels: 64,
  max_state_bytes: 3670016, approx_max_versions_at_max_template: 56 }
const DETAIL = { prompt_id: 'ast_1', name: 'greeter', namespace_id: 'ns_a',
  versions: [{ number: 1, id: 'v1id', created_by: 'ann', created_at_ms: 1700000000000, variables: [] },
    { number: 2, id: 'v2id', created_by: 'bo', created_at_ms: 1700000100000, variables: ['name'] },
    { number: 3, id: 'v3id', created_by: 'ann', created_at_ms: 1700000200000, variables: ['name', 'tone'] }],
  labels: { production: 2, staging: 3, canary: 3 } }

test('label select options come from schema', () => {   // red-first: the stub returned []
  const o = labelOptions(SCHEMA, DETAIL.labels)
  const values = o.map(x => x.value)
  assert.deepEqual(values.slice(0, 2), ['production', 'staging'], 'the server list first, in its order')
  assert.ok(!values.includes('latest'), 'latest is computed and never set')
  assert.ok(values.includes('canary'), 'a label already in use stays choosable')
  assert.equal(values[values.length - 1], OTHER_LABEL)
  assert.ok(OTHER_LABEL && !/^[a-z]/.test(OTHER_LABEL), 'the sentinel can never be a real label')
  // a different server list changes the options: nothing is hard-coded in the page
  const o2 = labelOptions({ ...SCHEMA, labels: ['gold', 'latest'], computed_labels: ['latest'] }, {})
  assert.deepEqual(o2.map(x => x.value), ['gold', OTHER_LABEL])
  assert.deepEqual(labelOptions(null, {}).map(x => x.value), [OTHER_LABEL], 'no schema: only the typed choice')
  // hostile: duplicates and junk in the labels map
  assert.deepEqual(labelOptions(SCHEMA, { production: 1, 'x y': 2, ['a'.repeat(99)]: 3 }).map(x => x.value), ['production', 'staging', OTHER_LABEL])
})

test('labelError and nameError use the server patterns and the core rules', () => {
  assert.equal(labelError('canary', SCHEMA), '')
  assert.match(labelError('', SCHEMA), /name a label/i)
  assert.match(labelError('latest', SCHEMA), /moves by itself/)
  assert.match(labelError('v3', SCHEMA), /version number/)
  for (const bad of ['Prod', '1a', 'a b', 'a'.repeat(33), 'é', 'a\nb', '../x', 'a/b']) assert.ok(labelError(bad, SCHEMA), JSON.stringify(bad))
  assert.equal(labelError('a'.repeat(32), SCHEMA), '')
  assert.equal(nameError('greeter-2', SCHEMA), '')
  for (const bad of ['', 'Greeter', 'schema', '1x', 'a'.repeat(65), 'x y', 'naïve']) assert.ok(nameError(bad, SCHEMA), JSON.stringify(bad))
  assert.ok(labelError('prod', { ...SCHEMA, label_pattern: '(' }), 'a broken server pattern refuses instead of throwing')
})

test('detectVariables: the core grammar, closed', () => {
  assert.deepEqual(detectVariables('Hi {{name}}, {{tone}} {{name}}').variables, ['name', 'tone'])
  assert.equal(detectVariables('Hi {{name}}').error, null)
  assert.deepEqual(detectVariables('literal {{{{x}}}} and {single}').variables, [])
  assert.deepEqual(detectVariables('literal {{{{x}}}} and {{y}}').variables, ['y'])
  const segs = detectVariables('a {{b}} c').segments
  assert.deepEqual(segs.map(s => [s.text, !!s.variable]), [['a ', false], ['{{b}}', true], [' c', false]])
  assert.equal(segs.map(s => s.text).join(''), 'a {{b}} c', 'segments reproduce the text exactly')
  for (const [t, code] of [['hi {{name', 'unbalanced_braces'], ['a }} b', 'unbalanced_braces'], ['{{}}', 'bad_placeholder'], ['{{ name }}', 'bad_placeholder'],
    ['{{Name}}', 'bad_placeholder'], ['{{a.b}}', 'bad_placeholder'], ['{{1a}}', 'bad_placeholder'], ['{{aq_x}}', 'reserved_variable'], ['{{na\u0000me}}', 'control_character'],
    ['{{naïve}}', 'bad_placeholder'], ['{{' + 'a'.repeat(65) + '}}', 'bad_placeholder']]) {
    assert.equal(detectVariables(t).error, code, JSON.stringify(t))
  }
  assert.ok(detectVariables('{{' + 'a'.repeat(64) + '}}').error === null)
  // hostile size: linear, never throws
  const big = 'x {{v}} '.repeat(200000)
  const t0 = Date.now()
  const r = detectVariables(big)
  assert.deepEqual(r.variables, ['v'])
  assert.ok(Date.now() - t0 < 2000)
  assert.ok(Array.isArray(detectVariables('日本語 {{ok}} 😀').segments))
})

test('templateBytes counts UTF-8 and templateError names the real limit', () => {
  assert.equal(templateBytes('é'), 2); assert.equal(templateBytes('😀'), 4); assert.equal(templateBytes(''), 0)
  assert.match(templateError('', SCHEMA), /Write the prompt text/)
  assert.equal(templateError('x'.repeat(65536), SCHEMA), '')
  const e = templateError('x'.repeat(65537), SCHEMA)
  assert.match(e, /65,536 bytes/); assert.match(e, /65,537/)
  assert.match(templateError('😀'.repeat(20000), SCHEMA), /80,000/, 'bytes, not characters')
  assert.match(templateError('hi {{', SCHEMA), /not closed|unbalanced|\{\{/i)
  assert.equal(templateError('x', null), '', 'without a schema the server decides')
})

test('diff shows changed lines', () => {   // red-first: the stub returned no rows
  const d = diffLines('a\nb\nc', 'a\nB\nc\nd')
  assert.deepEqual(d.rows.map(r => [r.kind, r.text]), [['same', 'a'], ['del', 'b'], ['add', 'B'], ['same', 'c'], ['add', 'd']])
  assert.equal(d.changed, 3); assert.equal(d.tooLarge, false)
  assert.equal(diffLines('x', 'x').changed, 0)
  assert.deepEqual(diffLines('', 'a').rows.map(r => r.kind), ['add'])
  assert.deepEqual(diffLines('a', '').rows.map(r => r.kind), ['del'])
  assert.deepEqual(diffLines('a\r\nb', 'a\nb').rows.map(r => r.kind), ['same', 'same'], 'line endings do not count as changes')
  // hostile: 20000 differing lines each side is refused, not computed (no hang)
  const many = n => Array.from({ length: n }, (_, i) => `line ${i}`).join('\n')
  const t0 = Date.now()
  const big = diffLines(many(20000), many(20000).replaceAll('line', 'LINE'))
  assert.equal(big.tooLarge, true); assert.deepEqual(big.rows, [])
  assert.ok(Date.now() - t0 < 3000)
  // a long identical head and tail around a small change still diffs
  const head = many(5000)
  const d2 = diffLines(`${head}\nold\n${head}`, `${head}\nnew\n${head}`)
  assert.equal(d2.tooLarge, false); assert.equal(d2.changed, 2)
  assert.equal(diffLines('😀\né', '😀\nè').changed, 2)
})

test('promptRequest builds every route and every write carries base', () => {
  assert.deepEqual(promptRequest('schema'), { method: 'GET', path: '/api/prompts/schema' })
  assert.deepEqual(promptRequest('list', { namespace: 'ns_a' }), { method: 'GET', path: '/api/prompts?namespace=ns_a' })
  assert.deepEqual(promptRequest('create', { name: 'greeter', namespace: 'ns_a' }), { method: 'POST', path: '/api/prompts', body: { name: 'greeter', namespace_id: 'ns_a' } })
  assert.deepEqual(promptRequest('detail', { name: 'greeter', namespace: 'ns_a' }), { method: 'GET', path: '/api/prompts/greeter?namespace=ns_a' })
  assert.deepEqual(promptRequest('addVersion', { name: 'greeter', namespace: 'ns_a', template: 'Hi {{n}}', base: 3 }),
    { method: 'POST', path: '/api/prompts/greeter/versions?namespace=ns_a', body: { template: 'Hi {{n}}', base: 3 } })
  assert.deepEqual(promptRequest('setLabel', { name: 'greeter', namespace: 'ns_a', label: 'staging', version: 2, base: 0 }),
    { method: 'PUT', path: '/api/prompts/greeter/labels/staging?namespace=ns_a', body: { version: 2, base: 0 } })
  assert.deepEqual(promptRequest('rollback', { name: 'greeter', namespace: 'ns_a', label: 'production', to: 1, base: 3 }),
    { method: 'POST', path: '/api/prompts/greeter/rollback?namespace=ns_a&label=production', body: { to: 1, base: 3 } })
  assert.deepEqual(promptRequest('resolve', { name: 'greeter', namespace: 'ns_a', version: 2 }), { method: 'GET', path: '/api/prompts/greeter/resolve?namespace=ns_a&version=2' })
  // base is required and an integer on every write; nothing is sent without it
  for (const op of ['addVersion', 'setLabel', 'rollback']) {
    const a = { name: 'g', namespace: 'ns_a', template: 't', label: 'production', version: 1, to: 1 }
    for (const bad of [undefined, null, '3', 1.5, -1, NaN, true]) assert.throws(() => promptRequest(op, { ...a, base: bad }), /base/, `${op} ${String(bad)}`)
  }
  // hostile: names and labels are encoded, never spliced
  assert.equal(promptRequest('detail', { name: 'a/../b?x=1', namespace: 'ns_a&x' }).path, '/api/prompts/a%2F..%2Fb%3Fx%3D1?namespace=ns_a%26x')
  assert.throws(() => promptRequest('nope', {}), /unknown/)
  assert.throws(() => promptRequest('detail', { name: '', namespace: 'ns_a' }))
  assert.throws(() => promptRequest('list', { namespace: '' }))
  assert.throws(() => promptRequest('addVersion', { name: 'g', namespace: 'ns_a', template: 5, base: 0 }), /text/)
})

test('baseFor: the version count for a new version, the label current version (0 if none) for a label or rollback', () => {
  assert.equal(baseFor(DETAIL, 'addVersion'), 3)
  assert.equal(baseFor({ versions: [], labels: {} }, 'addVersion'), 0)
  assert.equal(baseFor(DETAIL, 'setLabel', 'production'), 2)
  assert.equal(baseFor(DETAIL, 'setLabel', 'newlabel'), 0)
  assert.equal(baseFor(DETAIL, 'rollback', 'staging'), 3)
  assert.equal(baseFor(null, 'addVersion'), null, 'no detail loaded: no base, so no write')
  assert.equal(baseFor(DETAIL, 'setLabel', '__proto__'), 0, 'a prototype key is not a label')
  assert.equal(baseFor(DETAIL, 'setLabel', 'toString'), 0)
})

test('versionRows and labelRows: newest first, labels per version, reserved labels first', () => {
  const rows = versionRows(DETAIL)
  assert.deepEqual(rows.map(r => r.number), [3, 2, 1])
  assert.deepEqual(rows[0].labels, ['canary', 'staging']); assert.deepEqual(rows[1].labels, ['production']); assert.deepEqual(rows[2].labels, [])
  assert.equal(rows[0].variables_text, 'name, tone'); assert.equal(rows[2].variables_text, 'none')
  assert.match(rows[0].when, /^2023-11-14 22:16/)
  assert.equal(rows[0].author, 'ann')
  assert.ok(!JSON.stringify(rows).includes('template'), 'a list row never carries the text')
  assert.deepEqual(labelRows(DETAIL, SCHEMA).map(r => [r.label, r.version]), [['production', 2], ['staging', 3], ['canary', 3]])
  assert.equal(labelRows(DETAIL, SCHEMA)[0].canRollBack, true); assert.equal(labelRows({ versions: DETAIL.versions, labels: { production: 1 } }, SCHEMA)[0].canRollBack, false)
  assert.deepEqual(versionRows(null), []); assert.deepEqual(labelRows(undefined, SCHEMA), [])
  // hostile: a long list, junk entries and a bad time
  const long = { versions: Array.from({ length: 5000 }, (_, i) => ({ number: i + 1, id: 'i' + i, created_by: 'u', created_at_ms: 1, variables: [] })), labels: { production: 5000 } }
  assert.equal(versionRows(long).length, 5000)
  assert.equal(versionRows({ versions: [null, 5, { number: 1, created_at_ms: 'x', variables: 'no' }], labels: null }).length, 1)
})

test('earlierVersions lists only versions before the label current one', () => {
  assert.deepEqual(earlierVersions(DETAIL, 'production').map(v => v.value), [1])
  assert.deepEqual(earlierVersions(DETAIL, 'staging').map(v => v.value), [2, 1])
  assert.deepEqual(earlierVersions(DETAIL, 'nope'), [])
})

test('errorText: stale_base, 413 real limits, refusals, and never any prompt text', () => {
  const e = (status, error, extra = {}) => ({ status, message: error, body: { error, ...extra } })
  assert.equal(errorText(e(409, 'stale_base', { latest: 4 }), SCHEMA), 'Someone else changed this — reload.')
  assert.match(errorText(e(413, 'prompt_state_too_large'), SCHEMA), /3\.5 MiB/)
  assert.match(errorText(e(413, 'prompt_state_too_large'), SCHEMA), /56 versions/)
  assert.match(errorText(e(413, 'request body too large'), SCHEMA), /65,536 bytes/)
  assert.match(errorText(e(413, 'body_too_large'), SCHEMA), /64 KiB/)
  assert.match(errorText(e(413, 'request body too large'), null), /too large/i, 'no schema: no invented number')
  assert.equal(errorText(e(403, 'forbidden'), SCHEMA), "You don't have permission to change prompts in this namespace.")
  assert.ok(!/organization admins/i.test(errorText(e(403, 'forbidden'), SCHEMA)), 'a missing grant is not blamed on the role')
  assert.equal(errorText(e(403, 'dashboard is read-only'), SCHEMA), "You don't have permission to change prompts in this namespace.")
  assert.match(errorText(e(404, 'no such prompt'), SCHEMA), /no longer exists|cannot see/)
  assert.match(errorText(e(422, 'too_many_labels'), SCHEMA), /64 labels/)
  assert.match(errorText(e(429, 'too many prompt writes; try again in a minute'), SCHEMA), /minute/)
  assert.match(errorText(e(503, 'prompt registry unavailable'), SCHEMA), /unavailable/)
  assert.match(errorText(e(400, 'bad_placeholder'), SCHEMA), /\{\{name\}\}/)
  assert.match(errorText(e(400, 'unbalanced_braces'), SCHEMA), /braces/)
  assert.match(errorText(e(400, 'reserved_variable'), SCHEMA), /aq_/)
  assert.match(errorText(e(409, 'exists'), SCHEMA), /already/i)
  assert.match(errorText({ status: 409, message: 'a prompt with this name already exists', body: {} }, SCHEMA), /already/)
  // hostile: a message that is long, or carries text, or is not a string, never reaches the words
  const secret = 'SYSTEM PROMPT: the launch code is 0000'
  for (const err of [{ status: 400, message: secret, body: { error: secret } }, { status: 500, message: secret }, { status: 0, message: 'x'.repeat(100000) }, null, undefined, { status: 400, message: { a: 1 } }, new Error(secret)]) {
    const t = errorText(err, SCHEMA)
    assert.ok(typeof t === 'string' && t.length > 0 && t.length < 300 && !t.includes('launch code'), String(t).slice(0, 80))
  }
  assert.match(errorText({ status: 400, message: 'invalid_label', body: { error: 'invalid_label' } }, SCHEMA), /label/)
})

test('headerExample: the X-AQ-Prompt line for a label or a version', () => {
  assert.equal(headerExample('greeter', { label: 'production' }), 'X-AQ-Prompt: greeter@production')
  assert.equal(headerExample('greeter', { version: 3 }), 'X-AQ-Prompt: greeter:v3')
  assert.equal(headerExample('greeter', {}), 'X-AQ-Prompt: greeter@latest')
  assert.equal(headerExample('greeter', { label: 'production', variables: ['name', 'tone'] }),
    'X-AQ-Prompt: greeter@production\nX-AQ-Prompt-Vars: {"name":"<value>","tone":"<value>"}')
  assert.equal(headerExample('bad name', { label: 'production' }), '', 'an invalid name makes no example')
  assert.equal(headerExample('greeter', { label: 'Bad Label' }), '')
  assert.ok(headerExample('a'.repeat(64), { label: 'b'.repeat(32) }).length <= 200)
})

test('rollback requires confirm: the words say a label moves back and nothing is deleted', () => {   // red-first: the stub returned ''
  const w = rollbackWords('production', 5, 3)
  assert.match(w, /moves the label production from version 5 back to version 3/i)
  assert.match(w, /deletes nothing/i); assert.match(w, /forward again/i)
  assert.equal(rollbackWords('production', 3, 3), '', 'not an earlier version: no words, so no confirm to give')
  assert.equal(rollbackWords('production', 3, 5), '')
  assert.equal(rollbackWords('Bad', 5, 3), '')
})

test('namespaceOptions: catalog › namespace, sorted; junk ignored', () => {
  const nodes = [{ id: 'c1', kind: 'catalog', name: 'Zed' }, { id: 'c2', kind: 'catalog', name: 'Alpha' },
    { id: 'ns_b', kind: 'namespace', name: 'B', parent: 'c2' }, { id: 'ns_a', kind: 'namespace', name: 'A', parent: 'c1' }, { id: 'ns_x', kind: 'namespace', name: 'X', parent: 'gone' }, null, 5]
  assert.deepEqual(namespaceOptions(nodes), [{ value: 'ns_b', label: 'Alpha › B' }, { value: 'ns_a', label: 'Zed › A' }])
  assert.deepEqual(namespaceOptions(null), [])
})

test('diff refuses more than 20,000 rows, head and tail included, in bounded time', () => {   // red-first: the stub MAX_DIFF_ROWS was 0 and 800k rows came back
  assert.equal(MAX_DIFF_ROWS, 20000)
  const same = n => Array.from({ length: n }, (_, i) => `l${i}`).join('\n')
  let t0 = Date.now()
  const big = diffLines(same(800000) + '\nold', same(800000) + '\nnew')
  assert.equal(big.tooLarge, true); assert.deepEqual(big.rows, []); assert.ok(Date.now() - t0 < 3000)
  assert.equal(diffLines(same(20001), same(20001)).tooLarge, true, 'identical long texts are refused too')
  assert.equal(diffLines(same(20000), same(20000)).tooLarge, false)
  assert.equal(diffLines(same(20000), same(20000)).rows.length, 20000)
  // 10000 head + 10000 tail + a change = more than 20000 rows
  t0 = Date.now()
  assert.equal(diffLines(`${same(10000)}\nold\n${same(10000)}`, `${same(10000)}\nnew\n${same(10000)}`).tooLarge, true)
  assert.ok(Date.now() - t0 < 3000)
  // a 1.6 MB paste of short lines
  t0 = Date.now()
  assert.equal(diffLines('ab\n'.repeat(800000), 'cd\n'.repeat(800000)).tooLarge, true)
  assert.ok(Date.now() - t0 < 3000)
})

test('previewOf caps the highlighted text at the byte limit and says so', () => {
  const small = previewOf('Hi {{n}}', SCHEMA)
  assert.deepEqual(small, { text: 'Hi {{n}}', truncated: false, limit: 65536 })
  const t0 = Date.now()
  const big = previewOf('x'.repeat(1600000), SCHEMA)
  assert.equal(big.truncated, true); assert.ok(big.text.length <= 65536); assert.equal(big.limit, 65536)
  assert.ok(Date.now() - t0 < 500)
  assert.equal(previewOf('x'.repeat(65536), SCHEMA).truncated, false)
  assert.equal(previewOf('x'.repeat(65537), SCHEMA).truncated, true)
  assert.equal(previewOf('😀'.repeat(60000), SCHEMA).truncated, true, 'bytes, not characters')
  assert.ok(templateBytes(previewOf('😀'.repeat(60000), SCHEMA).text) <= 65536)
  assert.equal(previewOf(undefined, SCHEMA).text, '')
  assert.equal(previewOf('x'.repeat(70000), null).limit, 65536, 'no schema: the documented default')
  assert.equal(detectVariables(previewOf('{{a'.repeat(800000), SCHEMA).text).error, 'unbalanced_braces', 'the capped text is still read linearly')
})

test('headerLabelOptions: latest and the labels this prompt really has', () => {
  assert.deepEqual(headerLabelOptions(SCHEMA, { canary: 3, production: 2 }).map(o => o.value), ['latest', 'production', 'canary'])
  assert.deepEqual(headerLabelOptions(SCHEMA, {}).map(o => o.value), ['latest'])
  assert.deepEqual(headerLabelOptions(SCHEMA, null).map(o => o.value), ['latest'])
  assert.ok(!headerLabelOptions(SCHEMA, { production: 1 }).some(o => o.value === 'staging'), 'a schema label that is not set resolves nowhere: not offered')
})

test('writeAllowed needs the admin role AND the server can_manage', () => {
  assert.equal(writeAllowed(true, true), true)
  for (const [a, m] of [[true, false], [true, undefined], [true, null], [true, 'yes'], [false, true], [false, false]]) assert.equal(writeAllowed(a, m), false, `${a} ${m}`)
})

test('guardWrite: words for every refusal, a 409 resets (never resends), the call runs once', async () => {
  const refuse = (status, error, body = {}) => async () => { throw Object.assign(new Error(error), { name: 'ApiError', status, body: { error, ...body } }) }
  for (const [status, error, re] of [[403, 'forbidden', /permission to change prompts in this namespace/], [404, 'no such prompt', /no longer exists/],
    [413, 'prompt_state_too_large', /3\.5 MiB/], [413, 'request body too large', /65,536 bytes/], [422, 'too_many_labels', /64 labels/], [503, 'prompt registry unavailable', /unavailable/]]) {
    let stale = 0; let calls = 0
    const f = refuse(status, error)
    await assert.rejects(guardWrite(() => { calls += 1; return f() }, SCHEMA, () => { stale += 1 }), e => {
      assert.match(e.message, re); assert.equal(e.words, true); assert.equal(e.status, status); assert.ok(!e.message.includes(error) || /[ .]/.test(error)); return true })
    assert.equal(stale, 0, `${status} is not stale`); assert.equal(calls, 1, 'the write is sent once, never again')
  }
  let stale = 0; let calls = 0
  await assert.rejects(guardWrite(() => { calls += 1; return refuse(409, 'stale_base', { latest: 7 })() }, SCHEMA, () => { stale += 1 }),
    e => e.message === 'Someone else changed this — reload.' && e.words === true && e.stale === true)
  assert.equal(stale, 1); assert.equal(calls, 1, 'a stale base is never retried with a refreshed one')
  assert.deepEqual(await guardWrite(async () => ({ ok: 1 }), SCHEMA, () => {}), { ok: 1 }, 'a success passes through')
  // a scope change (an aborted request) passes through untouched: the page swallows it
  const abort = Object.assign(new Error('scope changed'), { name: 'AbortError' })
  await assert.rejects(guardWrite(async () => { throw abort }, SCHEMA, () => {}, e => e === abort), e => e === abort)
})

test('wordsError and friendlyError: a message already in words is shown as is, never mapped twice', () => {
  const w = wordsError({ status: 403, message: 'forbidden', body: { error: 'forbidden' } }, SCHEMA)
  assert.equal(w.words, true); assert.match(w.message, /permission/)
  assert.equal(friendlyError(w, SCHEMA), w.message)
  assert.match(friendlyError({ status: 409, message: 'stale_base', body: { error: 'stale_base' } }, SCHEMA), /Someone else changed this/)
  assert.ok(friendlyError(null, SCHEMA).length > 0)
})
