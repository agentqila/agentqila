// Admin console > Extensions > Community, server-rendered for every state: loading, error with retry, the offline note, empty, filtered-empty,
// cards (available, installed, update, revoked, incompatible, extension), the tab bar, the review dialog that reuses the permission review.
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

const card = (id, over = {}) => ({ id: `contextcompiler.${id}`, kind: 'connector_preset', kind_label: 'Connector preset', title: id.toUpperCase(), summary: `Summary of ${id}.`, tags: [], tier: 'official',
  declared_tier: 'official', tier_note: '', publisher: { id: 'contextcompiler', name: 'AgentQila' }, version: '1.0.0', license: 'Apache-2.0', maturity: 'beta', screenshots: [],
  changelog: [{ version: '1.0.0', date: '2026-11-23', notes: 'First release.' }], permissions: [], risky: false, egress_hosts: [], integrity: { signature: 'unsigned', problems: [] },
  label: 'Unsigned: nobody vouches for who published this.', applies: { applied: { connector_presets: 1 }, not_applied: {} }, state: 'available', revoked: null, manifest: { id: `contextcompiler.${id}` }, ...over })
const SCHEMA = { kinds: [{ id: 'widget', label: 'Widget' }, { id: 'connector_preset', label: 'Connector preset' }], tiers: [{ id: 'official', label: 'Official' }, { id: 'community', label: 'Community' }] }
const DATA = { source: 'bundled', offline: true, note: 'Showing the bundled catalog. Turn on remote extensions and set a community index URL to also fetch the public one.', index_trusted: true,
  total: 6, shown: 6, flags: { extensions: true, extensions_remote: false }, schema: SCHEMA, counts: { kind: { connector_preset: 5, widget: 1 }, tier: { official: 6 } }, rejected: [], revoked_installed: [],
  items: [card('splunk'), card('slack', { state: 'installed' }), card('pager', { state: 'update_available' }), card('bad', { state: 'revoked', revoked: { reason: 'key stolen' }, tier: 'community', tier_note: 'Claimed verified, but the signature does not verify.' }),
    card('future', { state: 'incompatible' }), card('sink', { kind: 'extension', kind_label: 'Extension', risky: true, applies: null, egress_hosts: ['127.0.0.1'],
      permissions: [{ permission: 'egress:127.0.0.1', risky: true, words: 'Sends data to 127.0.0.1.' }] })] }
const EXT = { shared: false, flags: { extensions: true, extensions_remote: false }, pending_count: 0, requests: [], extensions: [] }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import { ExtensionsView } from ${P('pages', 'account', 'Extensions.jsx')}
import { CommunityView } from ${P('pages', 'account', 'Community.jsx')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const { DATA, EXT } = JSON.parse(${JSON.stringify(JSON.stringify({ DATA, EXT }))})
const cv = over => R(<CommunityView data={DATA} err="" filters={{}} busy={false} onFilter={noop} onRetry={noop} onReview={noop} {...over} />)
const base = { data: EXT, err: '', notice: null, busy: false, me: 'bob', mode: 'local', review: null, confirm: null, onRetry: noop, onAct: noop, onReview: noop,
  onDecide: noop, onCheck: noop, onInstall: noop, onCloseReview: noop, onConfirm: noop, onCloseConfirm: noop, onDismiss: noop, onTab: noop,
  community: { data: DATA, err: '', filters: {}, onFilter: noop, onRetry: noop }, onCommunityReview: noop, onCommunityInstall: noop, onCloseCommunityReview: noop }
const V = over => R(<ExtensionsView {...base} {...over} />)
const out = {
  loading: cv({ data: null }),
  error: cv({ data: null, err: 'The catalog could not be read.' }),
  cards: cv({}),
  empty: cv({ data: { ...DATA, total: 0, shown: 0, items: [] } }),
  filtered: cv({ data: { ...DATA, shown: 0, items: [] }, filters: { kind: 'widget' } }),
  trusted: cv({ data: { ...DATA, offline: false, note: '', source: 'remote', generated_at: '2026-12-01T00:00:00Z' } }),
  untrusted: cv({ data: { ...DATA, offline: false, note: '', source: 'remote', index_trusted: false } }),
  off: cv({ data: { ...DATA, flags: { extensions: false, extensions_remote: false } } }),
  revInstalled: cv({ data: { ...DATA, revoked_installed: [{ id: 'gone.thing', reason: 'stolen key' }], rejected: [{ id: 'x' }] } }),
  filterOn: cv({ filters: { kind: 'widget', tier: 'official', q: 'cost' } }),
  tabInstalled: V({ tab: 'installed' }),
  tabCommunity: V({ tab: 'community' }),
  noTabs: V({ onTab: undefined }),
  review: V({ tab: 'community', communityReview: DATA.items[5] }),
  reviewRevoked: V({ tab: 'community', communityReview: DATA.items[3] }),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of the Community tab', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-community-page-'))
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
    assert.match(h.loading, /data-testid="community-loading"/)
    assert.match(h.error, /data-testid="community-error"/)
    assert.match(text(h.error), /could not be read/)
    assert.match(text(h.error), /Retry/)
    // cards: tier badge, kind chip, risk tag, publisher, license, state, one button each
    assert.equal((h.cards.match(/data-testid="community-contextcompiler\./g) || []).length, 6)
    assert.equal((h.cards.match(/data-testid="community-tier"/g) || []).length, 6)
    assert.equal((h.cards.match(/data-testid="community-review-install"/g) || []).length, 6)
    assert.match(text(h.cards), /AgentQila · 1\.0\.0 · Apache-2\.0/)
    assert.match(text(h.cards), /Asks for nothing/)
    assert.match(text(h.cards), /1 permission, risky/)
    assert.match(text(h.cards), /Installed/)
    assert.match(text(h.cards), /Update available/)
    assert.match(text(h.cards), /Revoked/)
    assert.match(text(h.cards), /Needs another version/)
    assert.match(text(h.cards), /Review and update/)
    // the revoked, incompatible and installed cards cannot start an install
    const disabled = (h.cards.match(/<button[^>]*disabled=""[^>]*data-testid="community-review-install"/g) || []).length
    assert.equal(disabled, 3, 'installed, revoked and incompatible are disabled')
    assert.match(text(h.cards), /Revoked: key stolen/)
    // offline note, trusted and untrusted remote
    assert.match(text(h.cards), /Showing the bundled catalog/)
    assert.match(text(h.trusted), /public community index \(generated 2026-12-01\), signed by a registry key you trust/)
    assert.match(text(h.untrusted), /every item is shown as Community/)
    // empty states
    assert.match(h.empty, /data-testid="community-empty"/)
    assert.match(text(h.empty), /The catalog is empty/)
    assert.match(text(h.filtered), /Nothing matches those filters/)
    // features off: installing is blocked with the reason, browsing still works
    assert.match(text(h.off), /Extensions are switched off for this install/)
    assert.equal((h.off.match(/<button[^>]*disabled=""[^>]*data-testid="community-review-install"/g) || []).length, 6)
    // revoked installed items and rejected entries are called out
    assert.match(h.revInstalled, /data-testid="community-revoked-installed"/)
    assert.match(text(h.revInstalled), /gone\.thing: stolen key/)
    assert.match(text(h.revInstalled), /1 entry was left out/)
    // filters are labelled controls built from the server's vocabulary, with counts
    assert.match(h.cards, /for="community-q"/)
    assert.match(h.cards.replace(/<!-- -->/g, ''), /<option value="widget">Widget \(1\)<\/option>/)
    assert.match(h.cards, /<option value="community">Community<\/option>/)
    assert.match(h.filterOn, /value="cost"/)
    // the tab bar: installed is the default; community swaps the body; no tabs when no handler
    assert.match(h.tabInstalled, /role="tablist"/)
    assert.match(h.tabInstalled, /aria-selected="true"[^>]*data-testid="extension-tab-installed"/)
    assert.doesNotMatch(h.tabInstalled, /data-testid="community-tab"/)
    assert.match(h.tabInstalled, /data-testid="extension-install"/)
    assert.match(h.tabCommunity, /data-testid="community-tab"/)
    assert.doesNotMatch(h.tabCommunity, /data-testid="extension-install"/)
    assert.doesNotMatch(h.noTabs, /role="tablist"/)
    // install goes through the SAME permission review dialog
    assert.match(h.review, /data-testid="community-review-dialog"/)
    assert.match(h.review, /data-testid="extension-review"/)
    assert.match(text(h.review), /egress:127\.0\.0\.1 risky/)
    assert.match(text(h.review), /May contact only: 127\.0\.0\.1/)
    assert.match(text(h.review), /Install \(does not enable it\)/)
    assert.match(text(h.review), /by AgentQila\. License Apache-2\.0/)
    assert.match(h.reviewRevoked, /data-testid="community-revoked"/)
    assert.match(h.reviewRevoked, /data-testid="community-tier-note"/)
    assert.match(h.reviewRevoked, /<button[^>]*disabled=""[^>]*data-testid="community-install"/, 'a revoked item cannot be installed from the dialog either')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
