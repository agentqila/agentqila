// Task 8b on the Prompts page: the mode (inline or reference) as a dropdown, the 'report a version' request (hash + variables, never text),
// its client checks, the X-AQ-Prompt-Used example, and the secret-scan refusal in words (kinds and lines only, never a value).
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { promptRequest, errorText, modeOptions, referenceError, parseVariables, usedHeaderExample, secretWords, OVERRIDE_WARNING } from './prompts.js'

const SCHEMA = { modes: ['inline', 'reference'], max_template_bytes: 65536 }
const H = 'ab'.repeat(32)

test('mode choices come from the server schema, inline first', () => {
  assert.deepEqual(modeOptions(SCHEMA).map(o => o.value), ['inline', 'reference'])
  assert.deepEqual(modeOptions(null).map(o => o.value), ['inline'])
  assert.deepEqual(modeOptions({ modes: ['reference', 'evil'] }).map(o => o.value), ['inline', 'reference'])
})

test('create carries the mode; a reference version carries a hash and variables, never text', () => {
  assert.deepEqual(promptRequest('create', { namespace: 'ns_a', name: 'x', mode: 'reference' }).body, { name: 'x', namespace_id: 'ns_a', mode: 'reference' })
  assert.deepEqual(promptRequest('create', { namespace: 'ns_a', name: 'x' }).body, { name: 'x', namespace_id: 'ns_a' })
  assert.throws(() => promptRequest('create', { namespace: 'ns_a', name: 'x', mode: 'hosted' }))
  const r = promptRequest('reportVersion', { namespace: 'ns_a', name: 'x', content_hash: H, variables: ['b', 'a'], ref_label: 'git:v1', base: 0 })
  assert.equal(r.method, 'POST')
  assert.deepEqual(r.body, { content_hash: H, variables: ['b', 'a'], ref_label: 'git:v1', base: 0 })
  assert.ok(!('template' in r.body))
  assert.deepEqual(promptRequest('reportVersion', { namespace: 'ns_a', name: 'x', content_hash: H, variables: [], base: 1 }).body, { content_hash: H, variables: [], base: 1 })
  assert.throws(() => promptRequest('reportVersion', { namespace: 'ns_a', name: 'x', content_hash: 'AB'.repeat(32), variables: [], base: 0 }))
  assert.throws(() => promptRequest('reportVersion', { namespace: 'ns_a', name: 'x', content_hash: H, variables: [] }))
})

test('report form checks: hash shape, variable grammar, ref label', () => {
  assert.equal(referenceError(H, 'a, b', ''), '')
  assert.match(referenceError('xyz', '', ''), /64/)
  assert.match(referenceError(H, 'Bad', ''), /variable/i)
  assert.match(referenceError(H, 'a, a', ''), /twice/)
  assert.match(referenceError(H, '', 'has space'), /source/i)
  assert.deepEqual(parseVariables(' b , a ,, '), ['b', 'a'])
})

test('the X-AQ-Prompt-Used example names an exact version', () => {
  assert.equal(usedHeaderExample('ref', 3), 'X-AQ-Prompt-Used: ref:v3')
  assert.equal(usedHeaderExample('Bad', 3), '')
  assert.equal(usedHeaderExample('ref', 0), '')
})

test('secret_in_prompt is worded with kinds and lines, never a value', () => {
  const body = { error: 'secret_in_prompt', count: 2, findings: [{ kind: 'aws_key', line: 2, via: 'plain', where: 'template' },
    { kind: 'github_token', line: 5, via: 'base64', where: 'params' }, { kind: 'AKIA<script>', line: 1, via: 'x', where: 'template' }] }
  const words = errorText({ status: 422, body, message: 'secret_in_prompt' }, SCHEMA)
  assert.match(words, /AWS key on line 2/)
  assert.match(words, /GitHub token .*line 5 of the params.*base64/)
  assert.match(words, /Nothing was saved/)
  assert.ok(!words.includes('<script>') && !words.includes('AKIA<'))
  assert.equal(secretWords({ findings: 'nope' }), 'The text looks like it holds a key or password. Remove it (keep keys in a secrets store). Nothing was saved.')
  assert.match(errorText({ status: 400, body: { error: 'text_in_reference_mode' } }, SCHEMA), /reference mode/)
  assert.match(errorText({ status: 400, body: { error: 'hash_conflict' } }, SCHEMA), /already a version with this hash/)
  assert.match(errorText({ status: 400, body: { error: 'invalid_hash' } }, SCHEMA), /64/)
})

test('Prompts.jsx: reference mode hides the text editor and the viewer, shows the report form and the mode', () => {
  const src = readFileSync(new URL('../pages/Prompts.jsx', import.meta.url), 'utf8')
  assert.ok(!src.includes('\r\n'), 'LF endings')
  assert.match(src, /testid="report-version"/)
  assert.match(src, /data-testid="prompt-mode"/)
  assert.match(src, /reference \? null : <button.*?View text/s)
  assert.match(src, /modeOptions\(schema\)/)
})

test('the override warning says the key is stored, resolvable and sent upstream; the editor shows it when the override is on', () => {
  assert.match(OVERRIDE_WARNING, /STORED/)
  assert.match(OVERRIDE_WARNING, /resolve/)
  assert.match(OVERRIDE_WARNING, /X-AQ-Prompt/)
  assert.match(OVERRIDE_WARNING, /never hold it/)
  const src = readFileSync(new URL('../pages/Prompts.jsx', import.meta.url), 'utf8')
  assert.match(src, /secret_scan\.override_on === true \? <Alert tone="warn" testid="override-warning">\{OVERRIDE_WARNING\}/)
})
