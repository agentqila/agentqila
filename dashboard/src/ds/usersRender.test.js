// Render test of the consolidated Users page parts: the summary strip, the local access answer (level and why per node, credentials,
// never a secret), the history table, the page's New user button and its table headers.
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

test('Users page parts: strip, local access, history, page frame', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-users-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import UsersConsole, { LocalAccess, LocalHistory, UsersStrip } from ${P('pages', 'account', 'UsersConsole.jsx')}
import { useStore } from ${P('store.js')}
const summary = { total: 4, people: 3, service: 1, active: 2, disabled: 1, admins: 1, without_mfa: 2, never_signed_in: 1, local_managed: 2, idp_managed: 1 }
const access = { user: 'ann', status: 'active', org_role: { role: 'operator', source: 'local account', managed: false }, instance: { api_key: true, push_token: false },
  nodes: [{ id: 'org_default', kind: 'org', name: 'Organization', level: 'content', source: 'Org role operator', capped: false },
    { id: 'ns_sales', kind: 'namespace', name: 'Sales', level: 'content', source: 'Org role operator', capped: false },
    { id: 'ns_priv', kind: 'namespace', name: 'Private', level: 'none', source: '', capped: false }], reaches: 1,
  credentials: [{ kind: 'api_key', id: 'k1', label: 'ci key', owner: 'ann', scope: 'workspace: ws_a', expires_at: null, last_used_at: null, status: 'active', secret: 'sk-SECRETVALUE', token_hash: 'abc' }] }
const history = { window_days: 400, truncated: true, rows: [
  { id: 2, when: '2026-11-17T09:30:00+00:00', actor: 'root', action: 'user_update', stage: 'done', direction: 'about', subject: 'ann', detail: { role: 'operator' } },
  { id: 1, when: '2026-11-16T09:30:00+00:00', actor: 'ann', action: 'user_update', stage: 'done', direction: 'by', subject: 'bob', detail: { active: 'false' } }] }
Object.assign(useStore.getInitialState(), { user: { role: 'admin' }, catalogContext: { mode: 'local' } })  // a server render reads the initial state
console.log('@@' + JSON.stringify({
  strip: renderToString(<UsersStrip summary={summary} truncated />),
  access: renderToString(<LocalAccess access={access} now={Date.parse('2026-11-18T00:00:00Z')} />),
  history: renderToString(<LocalHistory data={history} />),
  empty: renderToString(<LocalHistory data={{ rows: [], window_days: 400 }} />),
  page: renderToString(<MemoryRouter><UsersConsole /></MemoryRouter>),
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
    // the strip: every number, the amber ones marked, and the cut note
    for (const t of ['3 people + 1 service', '2 active', '1 disabled', '1 admin', '2 without MFA', '1 never signed in', '2 locally managed · 1 by the IdP', 'First 500 shown']) assert.ok(h.strip.includes(t), t)
    // local access: the level and why per node, nodes out of reach hidden behind a toggle, credentials without a secret
    assert.ok(h.access.includes('Reaches 1 namespace; 1 node is out of reach.') && h.access.includes('Org role operator') && h.access.includes('Sales'))
    assert.ok(!h.access.includes('Private') && h.access.includes('data-testid="access-toggle"') && h.access.includes('Show 1 node out of reach'))
    assert.ok(h.access.includes('API key') && h.access.includes('ci key') && h.access.includes('workspace: ws_a') && h.access.includes('Never used'))
    assert.ok(!h.access.includes('SECRETVALUE') && !h.access.includes('token_hash') && !h.access.includes('abc'))
    assert.ok(h.access.includes('A dashboard API key is set') && !h.access.includes('push token'))
    // history: sentences, about or by the account, the older-rows note
    assert.ok(h.history.includes('Account role set to operator') && h.history.includes('Deactivated bob') && h.history.includes('done by this account'))
    assert.ok(h.history.includes('2026-11-17 09:30') && h.history.includes('Older changes exist'))
    assert.ok(h.empty.includes('No recorded changes') && h.empty.includes('400'))
    // the page frame: New user for an admin, the one table, no shared-only links in local mode
    assert.ok(h.page.includes('data-testid="new-user"') && h.page.includes('data-testid="users"'))
    assert.ok(!h.page.includes('roles-link') && !h.page.includes('export-access'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
