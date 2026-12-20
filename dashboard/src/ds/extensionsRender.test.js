// Admin console > Extensions, server-rendered for every state: loading, error with retry, off banner, empty, rows (enabled, not reviewed,
// killed, risky, unsigned), a waiting request, the install panel, the review dialog. Buttons are labelled; nothing is colour-only.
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

const ext = (id, status, over = {}) => ({ extension_id: id, name: id.split('.')[1], version: '1.0.0', kind: 'pack', status, risky: false, signature: 'unsigned',
  label: 'Unsigned: nobody vouches for who published this.', integrity: { signature: 'unsigned', problems: [] }, enabled: [], egress_hosts: [],
  permissions: [{ permission: 'data.read:cost', risky: false, words: 'Reads cost figures.' }], ...over })
const DATA = {
  shared: false, flags: { extensions: true, extensions_remote: false }, pending_count: 0, requests: [],
  extensions: [
    ext('acme.starter', 'enabled', { enabled: [{ scope: 'instance', scope_id: '' }], integrity: { signature: 'trusted', problems: [] } }),
    ext('acme.fresh', 'installed'),
    ext('acme.hec', 'killed', { kind: 'connector', risky: true, egress_hosts: ['hooks.example.com'],
      permissions: [{ permission: 'egress:hooks.example.com', risky: true, words: 'Sends data to hooks.example.com.' }] }),
  ],
}
const REQ = { state_id: 'es_1', extension_id: 'acme.hec', scope_kind: 'org', scope_id: 'o1', state: 'pending', requested_by: 'ana' }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import AccountExtensions, { ExtensionsView, ReviewBody } from ${P('pages', 'account', 'Extensions.jsx')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const base = { data: null, err: '', notice: null, busy: false, me: 'bob', mode: 'local', review: null, confirm: null, onRetry: noop, onAct: noop, onReview: noop,
  onDecide: noop, onCheck: noop, onInstall: noop, onCloseReview: noop, onConfirm: noop, onCloseConfirm: noop, onDismiss: noop }
const V = over => R(<ExtensionsView {...base} {...over} />)
const { DATA, REQ } = JSON.parse(${JSON.stringify(JSON.stringify({ DATA, REQ }))})
const out = {
  page: R(<AccountExtensions />),
  error: V({ err: 'The extensions could not be read.' }),
  off: V({ data: { ...DATA, flags: { extensions: false, extensions_remote: false } } }),
  empty: V({ data: { ...DATA, extensions: [] } }),
  list: V({ data: DATA }),
  shared: V({ data: { ...DATA, shared: true, requests: [REQ] }, me: 'bob' }),
  own: V({ data: { ...DATA, shared: true, requests: [REQ] }, me: 'ana' }),
  notice: V({ data: DATA, notice: { tone: 'ok', text: 'Done: review.' } }),
  review: V({ data: DATA, review: DATA.extensions[2] }),
  body: R(<ReviewBody ext={DATA.extensions[2]} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of the Extensions page', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ext-page-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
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
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()
    assert.match(h.page, /data-testid="extension-loading"/)
    assert.match(h.error, /data-testid="extension-error"/)
    assert.match(text(h.error), /could not be read/)
    assert.match(h.off, /data-testid="extension-off"/)
    assert.match(h.off, /<button[^>]*disabled=""[^>]*data-testid="extension-install-btn"|data-testid="extension-install-btn"[^>]*disabled=""/, 'install is off while the feature is off')
    assert.match(h.empty, /data-testid="extension-empty"/)
    // rows: status words, integrity always labelled, risk counted, buttons by status
    assert.match(text(h.list), /starter acme\.starter 1\.0\.0/)
    assert.match(text(h.list), /Enabled/)
    assert.match(text(h.list), /Installed, not reviewed/)
    assert.match(text(h.list), /Stopped \(kill switch\)/)
    assert.match(text(h.list), /Signed, trusted publisher/)
    assert.match(text(h.list), /Unsigned/)
    assert.match(text(h.list), /Risky permissions/)
    assert.equal((h.list.match(/data-testid="extension-enable"/g) || []).length, 1, 'only the enabled one offers (re)enable; installed needs review, killed needs a lift')
    assert.match(text(h.list), /Lift kill/)
    assert.match(text(h.list), /Stop now/)
    assert.doesNotMatch(h.list, /Scope for/, 'no scope picker on a local install')
    // shared: scope picker and the waiting request; one's own request cannot be approved
    assert.match(h.shared, /aria-label="Scope for starter"/)
    assert.match(h.shared, /data-testid="extension-requests"/)
    assert.match(text(h.shared), /ana asked to enable acme\.hec for org o1/)
    assert.doesNotMatch(h.shared, /disabled="" title="You cannot approve your own request"/)
    assert.match(h.own, /disabled="" title="You cannot approve your own request"/)
    assert.match(h.notice, /data-testid="extension-notice"/)
    // the review dialog and body
    assert.match(h.review, /role="dialog"/)
    assert.match(text(h.review), /Permissions: hec/)
    assert.match(text(h.body), /egress:hooks\.example\.com risky/)
    assert.match(text(h.body), /May contact only: hooks\.example\.com/)
    assert.match(h.body, /aria-label="Permissions"/)
    // the install panel has a labelled textarea and file input
    assert.match(h.list, /for="extension-manifest"/)
    assert.match(h.list, /aria-label="Choose a manifest file"/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
