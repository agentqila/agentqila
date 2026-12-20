// Render test of Connect > Routing (docs/handoff/routing-page): the hub tab mounts with one Why/Do, the panel shows the
// story, the profiles, the single-upstream note with the Codex sentence, the routed rows, and the copy-only box.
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

test('Routing tab: story, profiles, upstream note, copy box; routed rows; failure says so', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-routing-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter, Routes, Route } from 'react-router-dom'
import ConnectHub from ${P('pages', 'hubs', 'ConnectHub.jsx')}
import RoutingPanel from ${P('components', 'ds', 'RoutingPanel.jsx')}
import { useStore } from ${P('store.js')}
Object.assign(useStore.getInitialState(), { user: { role: 'viewer' }, catalogContext: { role: 'viewer', mode: 'local' } })
const cl = (id, level, extra) => ({ id, source: 'built_in', level, content_storage: true, debug_logs: true, prompt_scoring: 'workspace',
  tools: { mode: 'gate' }, mcp: { mode: 'deny' }, agents: { reach: 'none', peers: 'none' }, upstream: null, auth: 'passthrough',
  match: { routes: ['/v1/x'], user_agent: [id] }, activity: { recent: 1, last_seen: null }, ...extra })
const single = { available: true, proxy: { reachable: true }, table: { from_file: false, matches_proxy: true },
  clients: [cl('claude_code', 'O2'), cl('codex', 'O0'), cl('default', 'O0', { applies: false })],
  routing: { mode: 'single', single: { host: 'api.anthropic.com' }, codex_routed: false } }
const routed = { ...single, routing: { mode: 'routed', codex_routed: true, issues: [], refused: { count: 0, reasons: {} },
  upstreams: [{ id: 'openai', family: 'openai_responses', host: 'api.openai.com', enabled: true, circuit: 'closed' }] } }
const panel = (d, extra = {}) => renderToString(<MemoryRouter initialEntries={['/connect/routing']}><RoutingPanel initial={d} {...extra} /></MemoryRouter>)
const routed3 = { ...single, clients: [cl('claude_code', 'O2', { upstream: 'anthropic' }), cl('codex', 'O0', { upstream: 'openai' }), cl('default', 'O0', { applies: false })], routing: { mode: 'routed', codex_routed: true, issues: [], refused: { count: 0, reasons: {} }, upstreams: [
  { id: 'anthropic', family: 'anthropic', host: 'api.anthropic.com', enabled: true, circuit: 'closed' },
  { id: 'openai', family: 'openai_responses', host: 'api.openai.com', enabled: true, circuit: 'closed' },
  { id: 'chatgpt', family: 'openai_responses', host: 'chatgpt.com', enabled: false, circuit: 'closed' }] } }
const ccfg = { exists: true, version: 'sha256:ab', file_name: 'clients.json', env_file_in_use: false, file_issues: [], content: {},
  effective: { clients: { claude_code: { id: 'claude_code', level: 'O2', upstream: 'anthropic', match: { routes: ['/v1/messages'], user_agent: ['claude-cli'] } },
    codex: { id: 'codex', level: 'O0', upstream: 'openai', protection: { workflow_capture: 'metadata' }, match: { routes: ['/v1/responses'], user_agent: ['codex'] } } },
    default_client: { id: 'default', level: 'O0' } }, built_in: ['claude_code', 'codex'], options: { routes: ['/v1/messages'] }, upstreams: [] }
const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic', default_for: ['anthropic'] }
const O = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses' }
const C = { id: 'chatgpt', base: 'https://chatgpt.com/backend-api/codex', family: 'openai_responses', enabled: false }
const ucfg = { exists: true, version: 'sha256:cd', file_name: 'upstreams.json', env_file_in_use: false, file_issues: [], content: { upstreams: [A, O, C] },
  rows: [{ id: 'anthropic', host: 'api.anthropic.com' }, { id: 'openai', host: 'api.openai.com' }, { id: 'chatgpt', host: 'chatgpt.com' }], proxy: { mode: 'routed', applied: false }, options: {} }
import { formFromRow } from ${P('ds', 'upstreamsEditor.js')}
const admin = () => Object.assign(useStore.getState(), { user: { role: 'admin' }, permissions: ['read', 'config'] })
const pre = { single: panel(single), routed: panel(routed), failed: panel({ available: false, reason: 'client_table_unreadable' }) }
const hub = renderToString(<MemoryRouter initialEntries={['/connect/routing']}><Routes><Route path="*" element={<ConnectHub />} /></Routes></MemoryRouter>)
admin()
const managed = panel(routed3, { editorInitial: { config: ccfg }, upstreamsInitial: { config: ucfg }, toolsInitial: { clientVersions: [{ name: 'clients.json.bak.20260101T000000000000Z', at: 1767225600 }] } })
const envFile = panel(routed3, { editorInitial: { config: { ...ccfg, env_file_in_use: true, file_name: 'c.yaml' } }, upstreamsInitial: { config: ucfg } })
const synced = panel({ ...single, routing: { ...routed3.routing, upstreams: routed3.routing.upstreams.slice(0, 2) } }, { editorInitial: { config: ccfg }, upstreamsInitial: { config: ucfg } })
const opened = panel(routed3, { editorInitial: { config: ccfg }, upstreamsInitial: { config: ucfg, open: true } })
const enable = panel(routed3, { editorInitial: { config: ccfg }, upstreamsInitial: { config: ucfg, validation: { ok: true, issues: [], rows: [] },
  editing: { id: 'chatgpt', isNew: false, form: { ...formFromRow(C), enabled: true } } } })
const refusedRun = panel({ ...routed3, clients: [cl('claude_code', 'O2', { upstream: 'anthropic' }), cl('codex', 'O0'), cl('default', 'O0', { applies: false })], routing: { ...routed3.routing, upstreams: [{ ...routed3.routing.upstreams[0], refusal: 'provider_excluded' }, routed3.routing.upstreams[1]] } },
  { editorInitial: { config: { ...ccfg, effective: { ...ccfg.effective, clients: { ...ccfg.effective.clients, codex: { ...ccfg.effective.clients.codex, upstream: null } } } } }, upstreamsInitial: { config: ucfg } })
console.log('@@' + JSON.stringify({ managed, envFile, synced, hub, opened, enable, refusedRun,
  ...pre }))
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
    assert.ok(h.hub.includes('data-testid="routing-panel"') && h.hub.includes('>Clients &amp; routing<'))
    assert.ok(h.single.includes('data-testid="clients-editor"'))
    assert.equal((h.hub.match(/data-testid="why-do"/g) || []).length, 1)
    assert.ok(h.hub.includes('Check that the agents report'))
    // one sentence, one status line from facts (no internal names), no "measured" tag
    assert.ok(h.single.includes('Each AI client gets its own settings. Claude Code and Codex are set up by default.'))
    assert.ok(h.single.includes('data-testid="routing-story"') && h.single.includes('2 clients · 1 provider · Codex is not routed'))
    assert.ok(!h.single.includes('client profiles in force') && !/>measured</i.test(h.single))
    assert.ok(h.managed.includes('2 clients · 3 providers · chatgpt provider is off'))
    assert.ok(h.synced.includes('2 clients · 2 providers · all healthy'))
    assert.ok(h.single.includes('data-testid="routing-client-codex"') && h.single.includes('routing-client-default'))
    assert.ok(h.single.includes('>Manage providers<') && h.single.includes('2 clients · 1 provider · Codex is not routed'))
    assert.ok(h.single.includes('aq config show --client codex') && h.single.includes('aq config check clients.yaml'))
    // (with CC_CLIENTS_FILE) only when the variable is in use; a managed file says where it is saved
    assert.ok(!h.managed.includes('CC_CLIENTS_FILE)') && h.managed.includes('Saved in clients.json.'))
    assert.ok(h.envFile.includes('c.yaml (with CC_CLIENTS_FILE)'))
    // Clients: one table, one Edit button per row, Add client above; no info icons; settings summary
    const ci = h.managed.indexOf('data-testid="clients-list"')
    const clients = h.managed.slice(ci, h.managed.indexOf('</table>', ci))
    assert.equal((clients.match(/data-testid="clients-row-/g) || []).length, 3)
    assert.equal((clients.match(/>Edit</g) || []).length, 3)
    assert.ok(!clients.includes('Reset to built-in') && !clients.includes('>Delete<') && !h.managed.includes('\u24d8'))
    for (const col of ['Client', 'Last request', 'Sends to', 'Settings']) assert.ok(clients.includes('>' + col + '</th>'), col)
    assert.ok(h.managed.includes('data-testid="clients-prot-codex">O0 · capture metadata<'))
    assert.ok(h.managed.includes('data-testid="clients-add"') && !h.managed.includes('clients-new-id'))
    assert.equal((h.managed.match(/data-testid="clients-list"/g) || []).length, 1)
    // exactly ONE table on the page body: Clients; Sends to holds provider, host and health
    assert.equal((h.managed.match(/<table/g) || []).length, 1)
    assert.equal((h.synced.match(/<table/g) || []).length, 1)
    assert.ok(h.managed.includes('>Status</th>'))
    assert.ok(h.synced.includes('data-testid="clients-sends-claude_code" style') || h.synced.includes('anthropic · api.anthropic.com · healthy'))
    const cell = (html, id) => { const i = html.indexOf('data-testid="clients-sends-' + id + '"'); return html.slice(i, html.indexOf('</td>', i)) }
    assert.ok(cell(h.synced, 'claude_code').includes('anthropic · api.anthropic.com · healthy') && !cell(h.synced, 'claude_code').includes('sends-badge'))
    // the saved openai row matches; the saved table removed nothing; chatgpt is disabled in the file but running -> badge only on its users
    assert.ok(cell(h.managed, 'codex').includes('openai · api.openai.com · healthy'))
    assert.ok(cell(h.refusedRun, 'claude_code').includes('not running: the install switched this provider off'))
    assert.ok(cell(h.refusedRun, 'codex').includes('default (anthropic: anthropic)'))
    // Manage providers: closed by default (no provider list on the page body), lists all providers when opened
    assert.match(h.managed, /data-testid="upstreams-editor" data-mode="routed" data-open="false"/)
    assert.ok(h.managed.includes('>Manage providers<') && !h.managed.includes('data-testid="upstreams-list"') && !h.managed.includes('data-testid="upstreams-row-'))
    assert.ok(h.opened.includes('data-testid="providers-panel"') && h.opened.includes('aria-expanded="true"'))
    for (const id of ['anthropic', 'openai', 'chatgpt']) assert.ok(h.opened.includes('data-testid="upstreams-row-' + id + '"'), id)
    assert.ok(h.opened.includes('data-testid="upstreams-usedby-chatgpt">—<') && h.opened.includes('data-testid="upstreams-edit-chatgpt"'))
    assert.ok(h.opened.includes('data-testid="upstreams-usedby-anthropic">claude_code, default for anthropic<'))
    assert.equal((h.opened.match(/<table/g) || []).length, 1)
    // enabling the unused chatgpt row through the panel's Edit: the existing form, enabled true in the diff, Save ready
    assert.ok(h.enable.includes('data-testid="upstreams-form"') && h.enable.includes('Edit provider <span class="font-mono">chatgpt</span>'))
    assert.ok(h.enable.includes('Ready to save. Providers apply at the next proxy restart.') && h.enable.includes('&quot;enabled&quot;: false'))
    assert.equal((h.managed.match(/Codex ChatGPT sign-in/g) || []).length, 0)
    assert.equal((h.opened.match(/Codex ChatGPT sign-in/g) || []).length, 1)
    // Tools: one disclosure, collapsed by default, holding the tester, version history and the how-to
    assert.match(h.managed, /data-testid="routing-tools" data-open="false"/)
    const tools = h.managed.slice(h.managed.indexOf('data-testid="routing-tools"'))
    assert.ok(tools.includes('data-testid="clients-test"') && tools.includes('A Codex request') && tools.includes('data-testid="routing-versions"'))
    assert.ok(tools.includes('2026-01-01 00:00:00 UTC') && tools.includes('data-testid="routing-howto"'))
    assert.ok(h.failed.includes('could not be read') && h.failed.includes('client_table_unreadable') && !h.failed.includes('routing-clients'))
    for (const k of ['single', 'routed', 'failed']) assert.ok(!/text-\\[\\d+px\\]/.test(h[k]), k + ': tiny text')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
