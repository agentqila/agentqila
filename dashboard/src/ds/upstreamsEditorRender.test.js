// Render test of the upstreams editor (docs/handoff/upstreams-editor): viewer locked, list, form, validation, diff,
// restart banner, test result, honest notes; nothing secret is rendered. (Adapted from clientsEditorRender.test.js.)
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Upstreams editor: viewer, list, invalid, valid, env file, single mode', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-upstreams-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import UpstreamsEditor from ${P('components', 'ds', 'UpstreamsEditor.jsx')}
import { useStore } from ${P('store.js')}
import { formFromRow } from ${P('ds', 'upstreamsEditor.js')}
const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic', default_for: ['anthropic'] }
const O = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses', key: { env: 'OPENAI_API_KEY' } }
const C = { id: 'chatgpt', base: 'https://chatgpt.com/backend-api/codex', family: 'openai_responses' }
const config = { exists: true, version: 'sha256:ab', file_name: 'upstreams.json', env_file_in_use: false, file_issues: [], sandbox: false,
  content: { upstreams: [A, O] }, rows: [{ id: 'anthropic', host: 'api.anthropic.com', refusal: null }, { id: 'openai', host: 'api.openai.com', refusal: null }],
  proxy: { mode: 'routed', applied: false, version: 'sha256:cd', source: 'managed' },
  options: { family: ['anthropic', 'openai_responses', 'openai_chat'], default_for: ['anthropic', 'openai_responses', 'openai_chat'],
    wire: { anthropic: 'anthropic', openai_responses: 'openai', openai_chat: 'openai' }, timeouts: ['connect', 'header', 'idle', 'overall'],
    timeout_max: 86400, key_env: { anthropic: 'ANTHROPIC_API_KEY', openai_responses: 'OPENAI_API_KEY', openai_chat: 'OPENAI_API_KEY' },
    bases: [{ base: 'https://api.openai.com/v1', family: 'openai_responses', provider: 'openai' }] } }
const running = { mode: 'routed', upstreams: [{ id: 'anthropic', family: 'anthropic', host: 'api.anthropic.com', enabled: true, circuit: 'closed' }] }
const clients = [{ id: 'claude_code', upstream: 'anthropic' }, { id: 'codex', upstream: 'openai' }]
const r = (role, perms, init, routing = running) => { Object.assign(useStore.getState(), { user: { role }, permissions: perms })
  return renderToString(<MemoryRouter><UpstreamsEditor initial={{ open: true, ...init }} routing={routing} clients={clients} /></MemoryRouter>) }
const editing = { id: 'openai', isNew: false, form: { ...formFromRow(O), base: 'https://10.0.0.5' } }
console.log('@@' + JSON.stringify({
  account: r('admin', ['read', 'config'], { config, editing: { id: 'chatgpt', isNew: true, form: formFromRow(C) } }),
  viewer: r('viewer', ['read'], { config }),
  closed: r('admin', ['read', 'config'], { config, open: false }),
  synced: r('admin', ['read', 'config'], { config: { ...config, content: { upstreams: [A] }, rows: [config.rows[0]], proxy: { mode: 'routed', applied: true } } }),
  list: r('admin', ['read', 'config'], { config,
    tests: { anthropic: { result: { reachable: true, tls: 'ok', http_status_class: '4xx', latency_ms: 80, error_class: null } } } }),
  invalid: r('admin', ['read', 'config'], { config, editing, validation: { ok: false, issues: [{ code: 'private_host', index: 1 }] } }),
  valid: r('admin', ['read', 'config'], { config, editing: { ...editing, form: formFromRow({ ...O, enabled: false }) }, validation: { ok: true, issues: [], rows: [] } }),
  env: r('admin', ['read', 'config'], { config: { ...config, env_file_in_use: true, file_name: 'u.yaml' } }),
  single: r('admin', ['read', 'config'], { config: { ...config, exists: false, content: null, rows: [], proxy: { mode: 'single' } } }, { mode: 'single', single: { host: 'api.anthropic.com' } }),
  unknown: r('admin', ['read', 'config'], { config, validation: { ok: false, issues: [] },
    editing: { id: 'odd', isNew: true, form: formFromRow({ id: 'odd', base: 'https://x.example', family: 'gemini_x', default_for: ['gemini_x'], timeouts: { warmup: 2 } }) } }),
}))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // viewer: the running rows, read-only (no Edit, no Test, no Add)
    assert.ok(h.viewer.includes('needs the config privilege') && h.viewer.includes('data-testid="upstreams-row-anthropic"'))
    assert.ok(!h.viewer.includes('>Edit<') && !h.viewer.includes('Test connection') && !h.viewer.includes('upstreams-add'))
    // one merged table: Provider, Host, Status, Used by, row actions; the saved-only row waits for the restart
    assert.ok(h.list.includes('data-testid="upstreams-row-anthropic"') && h.list.includes('Test connection') && h.list.includes('>Edit<'))
    assert.ok(!h.list.includes('scope="col"') && h.list.includes('Used by:'))  // a list, not a table (a test result keeps its own small table)
    // closed by default: the button only, no list
    assert.ok(h.closed.includes('>Manage providers<') && !h.closed.includes('upstreams-row-') && h.closed.includes('aria-expanded="false"'))
    assert.ok(h.list.includes('data-testid="upstreams-usedby-anthropic">claude_code, default for anthropic<') && h.list.includes('data-testid="upstreams-usedby-openai">codex<'))
    assert.ok(h.list.includes('data-testid="upstreams-state-anthropic">Running<') && h.list.includes('data-testid="upstreams-state-openai">Saved, applies at next restart<'))
    assert.ok(h.list.includes('On · healthy'))
    assert.equal((h.list.match(/data-testid="upstreams-pending"/g) || []).length, 1)
    assert.ok(!h.synced.includes('data-testid="upstreams-pending"') && h.synced.includes('data-testid="upstreams-state-anthropic">Running<'))
    assert.ok(!h.list.includes('Edit upstreams') && !h.list.includes('upstreams-new-id') && h.list.includes('data-testid="upstreams-add"'))
    assert.ok(h.list.includes('no credentials are sent') && h.list.includes('4xx is normal without credentials'))
    assert.equal((h.list.match(/Codex ChatGPT sign-in/g) || []).length, 1)
    assert.equal((h.list.match(/apply when the proxy restarts/g) || []).length, 2)  // the info line and the pending line, once each
    assert.ok(h.closed.includes('data-testid="upstreams-pending-hint"'))
    assert.ok(h.invalid.includes('data-testid="upstreams-delete"') && h.account.includes('id="up-f-id"'))
    assert.equal((h.account.match(/<fieldset disabled="">/g) || []).length, 2)
    assert.ok(h.account.includes('Uses Codex client sign-in'))
    assert.ok(h.invalid.includes('Not valid: Row openai points at a private') && h.invalid.includes('Save is off: The table is not valid'))
    assert.ok(h.invalid.includes('aria-describedby="up-f-base-help upstreams-validation"') && h.invalid.includes('for="up-f-base"'))
    assert.ok(h.invalid.includes('data-testid="upstreams-diff"') && h.invalid.includes('10.0.0.5') && h.invalid.includes('docs/providers.md'))
    assert.ok(h.valid.includes('Ready to save. Providers apply at the next proxy restart.') && h.valid.includes('&quot;enabled&quot;: false'))
    assert.ok(h.valid.includes('data-testid="upstreams-uncovered"'))
    assert.ok(h.env.includes('CC_UPSTREAMS_FILE (u.yaml) is set') && /disabled=""[^>]*>Edit</.test(h.env))
    assert.ok(h.single.includes('Every request goes to one provider') && h.single.includes('turns routed mode on') && !h.single.includes('upstreams-pending'))
    // enumerated inputs (plan 2026-11-12)
    const sel = (html, id) => html.slice(html.indexOf(`<select id="${id}"`), html.indexOf('</select>', html.indexOf(`<select id="${id}"`)))
    for (const v of ['anthropic', 'openai_responses', 'openai_chat']) assert.ok(sel(h.valid, 'up-f-family').includes(`value="${v}"`), v)
    assert.ok(h.valid.includes('data-testid="up-f-default_for-group"') && h.valid.includes('another wire API than openai_responses'))
    assert.ok(h.valid.includes('type="number"') && h.valid.includes('max="86400"'))
    assert.ok(h.valid.includes('<datalist id="up-f-base-suggest"><option value="https://api.openai.com/v1">') && h.valid.includes('value="OPENAI_API_KEY"'))
    assert.match(sel(h.unknown, 'up-f-family'), /<option value="gemini_x" selected="">gemini_x \(not a known option\)</)
    assert.ok(h.unknown.includes('data-testid="up-f-default_for-unknown"') && h.unknown.includes('(not a known option)'))
    assert.ok(h.unknown.includes('&quot;gemini_x&quot;') && h.unknown.includes('&quot;warmup&quot;: 2'))
    for (const k of Object.keys(h)) { assert.ok(!/text-\[\d+px\]/.test(h[k]), k + ': tiny text'); assert.ok(!h[k].includes('sk-'), k) }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
