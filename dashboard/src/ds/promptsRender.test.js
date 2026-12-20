// Render and client tests of the Prompts page: the parts server-rendered (read-only vs admin, text never in lists, the diff, the header
// example, the rollback words) and the API client run against a stubbed fetch (no network): URLs, methods, bodies, `base`, refusals.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

async function bundleRun(entrySource, prelude = '') {
  const dir = mkdtempSync(join(tmpdir(), 'cc-prompts-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), entrySource)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
${prelude}
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    return JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2).split('<!-- -->').join(''))
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

const SCHEMA = { labels: ['production', 'staging', 'latest'], computed_labels: ['latest'], label_pattern: '^[a-z][a-z0-9_-]{0,31}$', name_pattern: '^[a-z][a-z0-9_-]{0,63}$',
  max_template_bytes: 65536, max_state_bytes: 3670016, approx_max_versions_at_max_template: 56, max_labels: 64 }

test('Prompts page parts: read-only has no write control, admin has; lists carry no text; diff, header, rollback words', async () => {
  const h = await bundleRun(`import React from 'react'
import { renderToString } from 'react-dom/server'
import { PromptList, LabelsTable, VersionsTable, VariablePreview, DiffView, HeaderExample, RollbackBody } from ${P('pages', 'Prompts.jsx')}
import { versionRows, labelRows } from ${P('ds', 'prompts.js')}
const SCHEMA = ${JSON.stringify(SCHEMA)}
const detail = { name: 'greeter', versions: [{ number: 1, id: 'a', created_by: 'ann', created_at_ms: 1700000000000, variables: [] }, { number: 2, id: 'b', created_by: '<img src=x onerror=alert(1)>', created_at_ms: 1700000100000, variables: ['name'] }], labels: { production: 2, staging: 1 } }
const rows = labelRows(detail, SCHEMA), vrows = versionRows(detail)
const noop = () => {}
console.log('@@' + JSON.stringify({
  list: renderToString(<PromptList prompts={[{ prompt_id: 'a1', name: 'greeter', versions: [1, 2], labels: { production: 2 } }, { prompt_id: 'a2', name: 'hidden' }]} selected="greeter" onSelect={noop} />),
  listEmpty: renderToString(<PromptList prompts={[]} />),
  labelsRo: renderToString(<LabelsTable rows={rows} canWrite={false} />),
  labelsAdmin: renderToString(<LabelsTable rows={rows} canWrite onRollback={noop} onMove={noop} />),
  labelsEmpty: renderToString(<LabelsTable rows={[]} canWrite />),
  versionsRo: renderToString(<VersionsTable rows={vrows} canWrite={false} />),
  versionsAdmin: renderToString(<VersionsTable rows={vrows} canWrite />),
  preview: renderToString(<VariablePreview template={'Hi {{name}}, <b>x</b> {{{{literal}}}}'} />),
  previewBad: renderToString(<VariablePreview template={'Hi {{ name }}'} />),
  diff: renderToString(<DiffView from={1} to={2} fromText={'a\\nb'} toText={'a\\nB'} />),
  diffSame: renderToString(<DiffView from={1} to={2} fromText="x" toText="x" />),
  header: renderToString(<HeaderExample name="greeter" labels={{ production: 2 }} variables={['name']} schema={SCHEMA} label="production" onLabel={noop} />),
  truncated: renderToString(<VariablePreview template={'x'.repeat(1600000)} schema={SCHEMA} />),
  notTruncated: renderToString(<VariablePreview template={'Hi {{name}}'} schema={SCHEMA} />),
  rollback: renderToString(<RollbackBody label="production" from={5} to={3} options={[{ value: 3, label: 'Version 3' }, { value: 1, label: 'Version 1' }]} onTo={noop} />),
}))
`)
  // lists: names, counts and labels; a browse-only row says so; no template text anywhere in a list
  assert.ok(h.list.includes('greeter') && h.list.includes('2 versions') && h.list.includes('production → v2'))
  assert.ok(h.list.includes('You may see the name only') && h.list.includes('aria-current="true"'))
  assert.ok(h.listEmpty.includes('No prompts in this namespace yet'))
  // read-only: no write control at all; admin: Move, Roll back (only where an earlier version exists), Set label
  assert.ok(!h.labelsRo.includes('Roll back') && !h.labelsRo.includes('Move label') && h.labelsRo.includes('Version 2'))
  assert.ok(h.labelsAdmin.includes('data-testid="rollback-production"') && !h.labelsAdmin.includes('data-testid="rollback-staging"') && h.labelsAdmin.includes('Move label staging'))
  assert.ok(h.labelsEmpty.includes('No label points at a version yet'))
  assert.ok(!h.versionsRo.includes('Set label') && h.versionsRo.includes('View text of version 2') && h.versionsRo.includes('Compare version 2'))
  assert.ok(!h.versionsRo.includes('Compare version 1') && h.versionsAdmin.includes('Point a label at version 1'))
  assert.ok(h.versionsRo.indexOf('v2') < h.versionsRo.indexOf('v1'), 'newest first')
  assert.ok(h.versionsRo.includes('immutable') && !h.versionsRo.includes('<img src=x'), 'an author name is text, never markup')
  // variable highlight: {{name}} is marked, the literal {{{{ is not, markup in the text is escaped, a bad placeholder marks nothing
  assert.ok(h.preview.includes('data-testid="variable-mark"') && h.preview.includes('Variables: name') && h.preview.includes('&lt;b&gt;x&lt;/b&gt;'))
  assert.ok(!h.previewBad.includes('variable-mark'))
  // diff shows changed lines
  assert.ok(h.diff.includes('1 changed line') === false && h.diff.includes('2 changed lines') && h.diff.includes('data-kind="del"') && h.diff.includes('data-kind="add"'))
  assert.ok(h.diffSame.includes('same text'))
  // header example: label dropdown from the server schema (no latest in the settable list; latest is its own first choice), copy button
  assert.ok(h.header.includes('X-AQ-Prompt: greeter@production') && h.header.includes('X-AQ-Prompt-Vars') && h.header.includes('>Copy<'))
  assert.ok(h.header.includes('<option value="latest"') && h.header.includes('<option value="production"'))
  assert.ok(!h.header.includes('<option value="staging"'), 'a label this prompt does not have is not offered')
  // a 1.6 MB paste: the preview is capped and says so (the page stays responsive)
  assert.ok(h.truncated.includes('data-testid="preview-truncated"') && h.truncated.includes('65,536 bytes') && h.truncated.length < 200000)
  assert.ok(!h.notTruncated.includes('preview-truncated'))
  // rollback: says a label moves back and nothing is deleted; the target is a dropdown
  assert.ok(h.rollback.includes('deletes nothing') && h.rollback.includes('from version 5 back to version 3') && /<select[^>]*data-testid="rollback-to"/.test(h.rollback))
})

test('promptsApi against a stubbed fetch: requests, base, refusals; no network', async () => {
  const h = await bundleRun(`import { promptsApi, ApiError } from ${P('workspaceApi.js')}
import { errorText } from ${P('ds', 'prompts.js')}
const calls = []
let reply = { status: 200, body: {} }
globalThis.fetch = async (url, opts = {}) => { calls.push({ url: String(url), method: opts.method || 'GET', body: opts.body || null, ct: (opts.headers || {})['Content-Type'] || null })
  return { ok: reply.status < 400, status: reply.status, headers: { get: () => null }, json: async () => reply.body } }
const SCHEMA = ${JSON.stringify(SCHEMA)}
;(async () => {
  const out = {}
  reply = { status: 200, body: { prompts: [{ prompt_id: 'a', name: 'g', can_manage: true }], can_manage: true } }
  out.list = await promptsApi.list('ns_a')
  reply = { status: 200, body: { ok: true, version: 4 } }
  await promptsApi.addVersion('ns_a', 'g', 'Hi {{n}}', 3)
  await promptsApi.setLabel('ns_a', 'g', 'production', 2, 0)
  await promptsApi.rollback('ns_a', 'g', 'production', 1, 2)
  await promptsApi.create('ns_a', 'g')
  out.sentNoBase = []
  for (const f of [() => promptsApi.addVersion('ns_a', 'g', 't', undefined), () => promptsApi.setLabel('ns_a', 'g', 'p', 1, null), () => promptsApi.rollback('ns_a', 'g', 'p', 1, '2')]) {
    const before = calls.length
    try { await f(); out.sentNoBase.push('sent') } catch (e) { out.sentNoBase.push(calls.length === before ? 'refused' : 'sent') }
  }
  reply = { status: 409, body: { error: 'stale_base', latest: 5 } }
  try { await promptsApi.addVersion('ns_a', 'g', 'SECRET TEXT', 3) } catch (e) { out.stale = { name: e.name, status: e.status, words: errorText(e, SCHEMA) } }
  reply = { status: 413, body: { error: 'prompt_state_too_large' } }
  try { await promptsApi.addVersion('ns_a', 'g', 'x', 3) } catch (e) { out.big = errorText(e, SCHEMA) }
  reply = { status: 403, body: { error: 'forbidden' } }
  try { await promptsApi.setLabel('ns_a', 'g', 'production', 1, 0) } catch (e) { out.forbidden = errorText(e, SCHEMA) }
  out.calls = calls.map(c => ({ ...c, body: c.body && JSON.parse(c.body) }))
  console.log('@@' + JSON.stringify(out))
})()
`)
  const c = h.calls
  assert.equal(h.list.prompts.length, 1); assert.equal(h.list.can_manage, true, 'the server\'s manage answer reaches the page')
  assert.deepEqual(c.slice(0, 5).map(x => [x.method, x.url]), [['GET', '/api/prompts?namespace=ns_a'], ['POST', '/api/prompts/g/versions?namespace=ns_a'],
    ['PUT', '/api/prompts/g/labels/production?namespace=ns_a'], ['POST', '/api/prompts/g/rollback?namespace=ns_a&label=production'], ['POST', '/api/prompts']])
  assert.deepEqual(c[1].body, { template: 'Hi {{n}}', base: 3 }); assert.deepEqual(c[2].body, { version: 2, base: 0 })
  assert.deepEqual(c[3].body, { to: 1, base: 2 }); assert.deepEqual(c[4].body, { name: 'g', namespace_id: 'ns_a' })
  assert.equal(c[1].ct, 'application/json')
  assert.deepEqual(h.sentNoBase, ['refused', 'refused', 'refused'], 'a write without a base never leaves the browser')
  assert.deepEqual([h.stale.name, h.stale.status], ['ApiError', 409]); assert.equal(h.stale.words, 'Someone else changed this — reload.')
  assert.ok(!h.stale.words.includes('SECRET'))
  assert.match(h.big, /3\.5 MiB/); assert.match(h.forbidden, /permission to change prompts in this namespace/)
})

// The page shell (namespace pick, list, detail, dialogs) runs in effects and portals, which a server render does not run and this repo has no
// DOM library for. What matters most there is checked on the source: every write goes through guardWrite (words for a refusal, a stale base
// closes the dialog and is never resent), the create dialog words its errors, and a dialog never prints a raw server message.
test('Prompts.jsx: every write goes through guard, nothing shows a raw server message', () => {
  const src = readFileSync(join(DASH, 'src', 'pages', 'Prompts.jsx'), 'utf8')
  for (const call of ['promptsApi.addVersion(', 'promptsApi.setLabel(', 'promptsApi.rollback(']) {
    const i = src.indexOf(call)
    assert.ok(i > 0 && /guard\(\(\) => $/.test(src.slice(Math.max(0, i - 16), i)), `${call} is called inside guard(() => ...)`)
  }
  assert.ok(/const guard = fn => guardWrite\(fn, schema, w => \{ setDialog\(null\)/.test(src), 'a stale base closes the dialog')
  assert.ok(src.includes('promptsApi.create(namespace') && src.includes('wordsError(e, schema)'))
  assert.ok(!/setErr\(x\.message|setErr\(e\.message|\.message\b.*Alert/.test(src), 'no dialog prints e.message directly')
  assert.equal((src.match(/pending\.current = true/g) || []).length, 3, 'editor, report form and label dialog use the ref double-submit guard')
  assert.ok(src.includes('writeAllowed(isAdmin, detail.can_manage)') && src.includes('writeAllowed(isAdmin, listed && listed.can_manage)'))
  assert.ok(!src.includes('canWrite = useIsAdmin()'))
})
