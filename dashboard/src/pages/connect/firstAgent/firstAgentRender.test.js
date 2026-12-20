// Server render of "Connect your first agent": the step bar, each step's controlled view, the 403 view. Same esbuild render as
// setupStoryRender.test.js. A key and a token are distinctive strings whose absence (or single presence) is asserted.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

const KEY = 'sk-ant-api03-ZEBRAQUOKKA9876543210xyzab12'
const TOKEN = 'ccwt_0123456789abcdef_PELICANpelicanPELICANpelicanPELICANpelica12'

test('first agent: fresh opens step 1, saved key hint only, alerts, check states, busy, 403, token once, placeholder back', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-first-agent-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { FirstAgentView, FirstAgentForbidden } from ${P('pages', 'connect', 'firstAgent', 'FirstAgent.jsx')}
import ProviderStep from ${P('pages', 'connect', 'firstAgent', 'ProviderStep.jsx')}
import TokenStep from ${P('pages', 'connect', 'firstAgent', 'TokenStep.jsx')}
import ConnectStep from ${P('pages', 'connect', 'firstAgent', 'ConnectStep.jsx')}
import TestStep from ${P('pages', 'connect', 'firstAgent', 'TestStep.jsx')}
const fam = (o = {}) => ({ family: 'anthropic', label: 'Anthropic', set: false, hint: null, updated_at: null, updated_by: null, source_in_use: 'none', ...o })
const fresh = { families: [fam(), fam({ family: 'openai', label: 'OpenAI' })], can_store: true, why_not: null, proxy_can_read: null }
const saved = { ...fresh, families: [fam({ set: true, hint: '…ab12', source_in_use: 'stored', updated_at: 1765500000 }), fam({ family: 'openai', label: 'OpenAI' })], proxy_can_read: false }
const cat = { placeholders: { PROXY_URL: 'http://127.0.0.1:8760', WORKSPACE_TOKEN: '<your-workspace-token>' }, paths: [{ id: 'base_url', title: 'Base URL', line: 'x' }],
  snippets: [{ id: 'env_anthropic', path: 'base_url', group: 'Environment', title: 'Anthropic clients (environment)', language: 'sh', template: 'export ANTHROPIC_BASE_URL="{{PROXY_URL}}"\\nexport ANTHROPIC_API_KEY="{{WORKSPACE_TOKEN}}"' },
    { id: 'openai_py', path: 'base_url', group: 'Python', title: 'OpenAI Python client', language: 'python', template: 'openai.OpenAI(base_url="{{PROXY_URL}}/v1", api_key="{{WORKSPACE_TOKEN}}")' },
    { id: 'sdk_env', path: 'sdk', group: 'Setup', title: 'SDK env', language: 'sh', template: 'x' }] }
const noop = () => {}
const W = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const pp = (o = {}) => ({ keys: fresh, family: 'anthropic', onFamily: noop, keyText: '', onKeyText: noop, check: null, checking: false, saving: false, onCheck: noop, onSave: noop, onRemove: noop, error: '', ...o })
const freshPage = W(<FirstAgentView keys={fresh} tokens={[]} lastSeen={null} view={null} onOpen={noop} stepProps={{ provider: pp() }} />)
const savedStep = W(<ProviderStep {...pp({ keys: saved })} />)
const typed = W(<ProviderStep {...pp({ keyText: '${KEY}' })} />)
const checks = Object.fromEntries(['valid', 'rejected', 'rate_limited', 'unreachable', 'unknown'].map(st => [st, W(<ProviderStep {...pp({ keyText: 'k', check: { state: st, message: 'SERVER-' + st, host: 'api.anthropic.com' } })} />)]))
const savingStep = W(<ProviderStep {...pp({ keyText: 'k', saving: true })} />)
const cannot = W(<ProviderStep {...pp({ keys: { ...fresh, can_store: false, why_not: 'No CC_ENCRYPTION_KEY is set on this install, so a key cannot be stored safely.' } })} />)
const forbidden = W(<FirstAgentForbidden />)
const tokenShown = W(<TokenStep name="my-first-agent" onName={noop} busy={false} onCreate={noop} created={{ name: 'my-first-agent', token: '${TOKEN}', prefix: 'ccwt_0123' }} onDismiss={noop} tokens={[]} error="" />)
const tokenBusy = W(<TokenStep name="my-first-agent" onName={noop} busy onCreate={noop} created={null} onDismiss={noop} tokens={[]} error="" />)
const tokenAgain = W(<TokenStep name="my-first-agent" onName={noop} busy={false} onCreate={noop} created={null} onDismiss={noop} tokens={[{ token_id: 't', name: 'old', prefix: 'ccwt_aa' }]} error="" />)
const snipWith = W(<ConnectStep cat={cat} proxyUrl="http://127.0.0.1:18760" token="${TOKEN}" tool="env_anthropic" onTool={noop} />)
const snipAfter = W(<ConnectStep cat={cat} proxyUrl="http://127.0.0.1:18760" token={null} tool="env_anthropic" onTool={noop} />)
const testOk = W(<TestStep waitState="received" answer={{ seen: true, first_after: { ts: 1765500000, route: '/v1/messages', status: 200, model: 'claude-haiku-4-5', client: 'curl' } }} onWait={noop} testing={false} testResult={null} onTest={noop} />)
const testFail = W(<TestStep waitState="idle" answer={null} onWait={noop} testing={false} testResult={{ ok: false, status: 401, code: 'authentication_error', ms: 30 }} onTest={noop} />)
const testBusy = W(<TestStep waitState="idle" answer={null} onWait={noop} testing testResult={null} onTest={noop} />)
console.log('@@' + JSON.stringify({ freshPage, savedStep, typed, checks, savingStep, cannot, forbidden, tokenShown, tokenBusy, tokenAgain, snipWith, snipAfter, testOk, testFail, testBusy }))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x', origin: 'http://x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const count = (s, sub) => s.split(sub).length - 1

    // fresh install: the step bar with four steps, step 1 open with family dropdown and a password key box
    assert.ok(h.freshPage.includes('data-testid="first-agent-stepbar"'))
    for (const n of ['Provider key', 'Workspace token', 'Connect your agent', 'Test it']) assert.ok(h.freshPage.includes(n), n)
    assert.ok(h.freshPage.includes('Step 1 of 4'))
    assert.ok(h.freshPage.includes('data-testid="first-agent-provider"'))
    assert.match(h.freshPage, /<select[^>]*data-testid="first-agent-family"/)
    assert.ok(h.freshPage.includes('>Anthropic</option>') && h.freshPage.includes('>OpenAI</option>'))
    assert.match(h.freshPage, /<input[^>]*type="password"[^>]*autoComplete="off"|<input[^>]*autoComplete="off"[^>]*type="password"/)
    // plain text: no env var names outside the disclosure
    assert.ok(!/CC_[A-Z_]+/.test(h.freshPage.replace(/<details[\s\S]*?<\/details>/g, '')))
    // saved key: only the hint, never the key text; the proxy-cannot-read alert with what to set inside the disclosure
    assert.ok(h.savedStep.includes('…ab12') && h.savedStep.includes('pasted key'))
    assert.ok(!h.savedStep.includes('ZEBRAQUOKKA'))
    assert.ok(h.savedStep.includes('data-testid="first-agent-proxy-cannot-read"'))
    assert.ok(h.savedStep.includes('CC_PROXY_DSN') && h.savedStep.includes('CC_ENCRYPTION_KEY'))
    assert.ok(h.savedStep.includes('must use the same unlock key'))
    assert.ok(!/CC_[A-Z_]+/.test(h.savedStep.replace(/<details[\s\S]*?<\/details>/g, '')), 'env names only inside Technical details')
    // the typed key is in the password box only (React sets value), and nowhere as text
    assert.equal(count(h.typed, 'ZEBRAQUOKKA'), 1)
    assert.match(h.typed, /type="password"[^>]*value="sk-ant-api03-ZEBRAQUOKKA/)
    // check states: each its own message, the server's message shown; Save never disabled by a failed check
    const msgs = Object.entries(h.checks).map(([st, v]) => { assert.ok(v.includes('SERVER-' + st), st); const m = v.match(/data-testid="first-agent-check-result"[^>]*>([\s\S]*?)<\/div>/); return m && m[1] })
    assert.equal(new Set(msgs).size, 5)
    for (const m of msgs) assert.ok(m.includes('Checked against api.anthropic.com.'), 'the host that was checked is shown')
    for (const st of ['rejected', 'unreachable', 'unknown', 'rate_limited']) assert.doesNotMatch(h.checks[st], /<button[^>]*disabled=""[^>]*data-testid="first-agent-save"/, st)
    // double-click safety: Save disabled while saving
    assert.match(h.savingStep, /<button[^>]*disabled=""[^>]*data-testid="first-agent-save"/)
    // cannot store: a plain sentence; the env-named reason only inside the disclosure
    assert.ok(h.cannot.includes('data-testid="first-agent-cannot-store"'))
    assert.ok(!/CC_[A-Z_]+/.test(h.cannot.replace(/<details[\s\S]*?<\/details>/g, '')))
    // 403: the plain message, the four step names, no controls, no status text
    assert.ok(h.forbidden.includes('Setting up a connection needs configuration access'))
    for (const n of ['Provider key', 'Workspace token', 'Connect your agent', 'Test it']) assert.ok(h.forbidden.includes(n))
    assert.ok(!/<input|<select|<button|<textarea/.test(h.forbidden))
    assert.ok(!/403|Forbidden|HTTP/.test(h.forbidden))
    // token step: value appears once; Create disabled while busy; Create another when tokens exist
    assert.equal(count(h.tokenShown, TOKEN), 1)
    assert.match(h.tokenBusy, /<button[^>]*disabled=""[^>]*data-testid="first-agent-create-token"/)
    assert.ok(h.tokenAgain.includes('Create another'))
    assert.match(h.tokenAgain, /value="my-first-agent"/)
    // snippet: tool dropdown from the catalogue; the token substituted (masked on screen) while shown, the placeholder after dismissal
    assert.match(h.snipWith, /<select[^>]*data-testid="first-agent-tool"/)
    assert.ok(h.snipWith.includes('>Anthropic clients (environment)</option>') && !h.snipWith.includes('SDK env'))
    assert.ok(h.snipWith.includes('http://127.0.0.1:18760') && h.snipWith.includes('ccwt_0123456789abcdef_'))
    assert.equal(count(h.snipWith, 'PELICAN'), 0, 'the snippet masks the token on screen')
    assert.ok(h.snipAfter.includes('&lt;your-workspace-token&gt;') && !h.snipAfter.includes('ccwt_0123456789abcdef_'))
    // test step: success shows model and time; failure maps to a next step; buttons disabled while busy
    assert.ok(h.testOk.includes('claude-haiku-4-5') && h.testOk.includes('data-testid="first-agent-success"'))
    assert.ok(h.testFail.includes('data-testid="first-agent-test-failed"') && h.testFail.includes('provider key'))
    assert.match(h.testBusy, /<button[^>]*disabled=""[^>]*data-testid="first-agent-send-test"/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('first agent fixes: load error retry, save error tech details, no route jargon', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-first-agent2-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { FirstAgentLoadError } from ${P('pages', 'connect', 'firstAgent', 'FirstAgent.jsx')}
import ProviderStep from ${P('pages', 'connect', 'firstAgent', 'ProviderStep.jsx')}
import TestStep from ${P('pages', 'connect', 'firstAgent', 'TestStep.jsx')}
const fam = { family: 'anthropic', label: 'Anthropic', set: false, hint: null, source_in_use: 'none' }
const keys = { families: [fam], can_store: true, why_not: null, proxy_can_read: null }
const noop = () => {}
const W = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const loadErr = W(<FirstAgentLoadError onRetry={noop} />)
const saveErr = W(<ProviderStep keys={keys} family="anthropic" onFamily={noop} keyText="" onKeyText={noop} check={null} checking={false} saving={false} onCheck={noop} onSave={noop} onRemove={noop} error={{ text: 'Ask an administrator to set up the unlock key.', tech: 'Set CC_ENCRYPTION_KEY.' }} />)
const okTest = W(<TestStep waitState="idle" answer={null} onWait={noop} testing={false} testResult={{ ok: true, status: 200, ms: 40, route: '/v1/messages', at: 1765500000 }} onTest={noop} />)
console.log('@@' + JSON.stringify({ loadErr, saveErr, okTest }))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x', origin: 'http://x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {}, body: { style: {} } }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    assert.ok(h.loadErr.includes('The page could not be loaded. Check your connection and try again.'))
    assert.match(h.loadErr, /<button[^>]*data-testid="first-agent-retry"/)
    assert.ok(!/HTTP|>[^<]*500/.test(h.loadErr))
    assert.ok(h.saveErr.includes('Ask an administrator to set up the unlock key.'))
    assert.ok(!/CC_[A-Z_]+/.test(h.saveErr.replace(/<details[\s\S]*?<\/details>/g, '')) && h.saveErr.includes('CC_ENCRYPTION_KEY'))
    assert.ok(!h.okTest.includes('/v1/messages') && !h.okTest.includes('Route'))
    // the confirmation dialog renders through a portal (no server render): checked in the browser look
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('first agent, more than one proxy: list with modes, mode-aware in-use note, step 4 names the proxy when known', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-first-agent3-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ProviderStep from ${P('pages', 'connect', 'firstAgent', 'ProviderStep.jsx')}
import TestStep from ${P('pages', 'connect', 'firstAgent', 'TestStep.jsx')}
const px = (replica, mode, o = {}) => ({ replica, mode, live: true, readable: true, reason: null, families: { anthropic: 'set', openai: 'unset' }, ...o })
const fam = (o = {}) => ({ family: 'anthropic', label: 'Anthropic', set: true, hint: '…ab12', updated_at: null, updated_by: null, source_in_use: 'stored', ...o })
const base = { families: [fam()], can_store: true, why_not: null, proxy_can_read: true }
const noop = () => {}
const W = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const pp = keys => ({ keys, family: 'anthropic', onFamily: noop, keyText: '', onKeyText: noop, check: null, checking: false, saving: false, onCheck: noop, onSave: noop, onRemove: noop, error: '' })
const two = W(<ProviderStep {...pp({ ...base, proxies: [px('proxy-east', 'auto'), px('proxy-west', 'off', { readable: false, families: { anthropic: 'unset' } })] })} />)
const one = W(<ProviderStep {...pp({ ...base, proxies: [px('local', 'auto')] })} />)
const twoBad = W(<ProviderStep {...pp({ ...base, proxy_can_read: false, proxies: [px('a', 'on'), px('b', 'on', { families: { anthropic: 'unreadable' } })] })} />)
const oneOn = W(<ProviderStep {...pp({ ...base, proxies: [px('local', 'on')] })} />)
const owner = W(<ProviderStep {...pp({ ...base, proxies: [px('local', 'auto', { own_keys: { anthropic: true }, in_use: { anthropic: 'env', openai: 'none' } })] })} />)
const fb = W(<ProviderStep {...pp({ ...base, proxy_can_read: false, proxies: [px('local', 'on', { readable: false, fallback: true })] })} />)
const got = { ts: 1765500000, route: '/v1/messages', status: 200, model: 'claude-haiku-4-5', client: 'curl' }
const named = W(<TestStep waitState="received" answer={{ seen: true, first_after: { ...got, replica: 'proxy-west' } }} proxies={[px('proxy-east', 'on'), px('proxy-west', 'on')]} onWait={noop} testing={false} testResult={null} onTest={noop} />)
const unnamed = W(<TestStep waitState="received" answer={{ seen: true, first_after: got }} proxies={[px('proxy-east', 'on'), px('proxy-west', 'on')]} onWait={noop} testing={false} testResult={null} onTest={noop} />)
const single = W(<TestStep waitState="received" answer={{ seen: true, first_after: got }} proxies={[px('local', 'on')]} onWait={noop} testing={false} testResult={null} onTest={noop} />)
console.log('@@' + JSON.stringify({ two, twoBad, one, oneOn, owner, fb, named, unnamed, single }))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x', origin: 'http://x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {}, body: { style: {} } }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const outside = s => s.replace(/<details[\s\S]*?<\/details>/g, '')
    // two_proxies_list_shows_each_mode_and_readable
    assert.ok(h.two.includes('data-testid="first-agent-proxies"'))
    assert.ok(h.two.includes('proxy-east') && h.two.includes('proxy-west'))
    assert.ok(h.two.includes('uses pasted keys only when it has no key of its own') && h.two.includes('ignores pasted keys'))
    assert.ok(h.two.includes('can use them: yes') && h.two.includes('can use them: no'))
    assert.ok(!h.one.includes('data-testid="first-agent-proxies"'), 'one proxy: no list')
    // auto_mode_with_env_key_explains_how_to_prefer_pasted_key: conditional sentence; the variable only in Technical details
    assert.ok(h.one.includes('data-testid="first-agent-mode-note"'))
    assert.ok(h.one.includes('uses a pasted key only when it has no key of its own'))
    assert.ok(h.one.includes('pasted key, unless the proxy has its own key'), 'older proxy: cautious in-use words')
    // the owner's exact setup (one auto proxy with its own key, a pasted key saved): the truth, and how to prefer the pasted one
    assert.ok(outside(h.owner).includes('the proxy&#x27;s own key') || outside(h.owner).includes("the proxy's own key"))
    assert.ok(!/In use: <span[^>]*>pasted key</.test(h.owner))
    assert.ok(h.owner.includes('keeps using its own key') && h.owner.includes('ask whoever runs the proxy to switch it to prefer pasted keys'))
    assert.ok(!/CC_[A-Z_]+/.test(outside(h.owner)) && h.owner.includes('CC_PROXY_STORED_KEYS=on'))
    // shared-mode fallback: the page says the other proxies are not reporting; one proxy: singular alert body
    assert.ok(h.fb.includes('the other proxies are not reporting') && h.fb.replace(/<!-- -->/g, '').includes('The proxy is not connected'))
    assert.ok(h.twoBad.replace(/<!-- -->/g, '').includes('That proxy is not connected'))
    assert.ok(h.one.includes('ask whoever runs the proxy to switch it to prefer pasted keys'))
    assert.ok(h.one.includes('CC_PROXY_STORED_KEYS=on'))
    for (const s of [h.one, h.two, h.oneOn]) assert.ok(!/CC_[A-Z_]+/.test(outside(s)), 'env names only inside Technical details')
    assert.ok(h.twoBad.includes('one of your proxies cannot use it yet'))
    assert.ok(h.oneOn.includes('prefers pasted keys') && !h.oneOn.includes('CC_PROXY_STORED_KEYS'))
    // step4_names_proxy_when_known
    assert.ok(h.named.includes('It went through proxy proxy-west.'))
    assert.ok(h.unnamed.includes('It went through a proxy; this page cannot tell which one.'))
    assert.ok(!h.single.includes('It went through'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
