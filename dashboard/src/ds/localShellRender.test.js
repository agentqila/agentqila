// Render test of the local-install parts of the workspace shell: the shared-only notice per code, the gate, the banner and the tokens
// note (only on a local install with workspaces), the Account refusal for a non-administrator, the workspace switcher with one
// and two workspaces, the Applications note, and the refusal sentences of the workspace routes.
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

test('local shell parts: notices, gate, banner, tokens note, refusal, switcher, applications note', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-localshell-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import SharedOnlyNotice from ${P('components', 'ds', 'SharedOnlyNotice.jsx')}
import SharedOnlyGate from ${P('components', 'ds', 'SharedOnlyGate.jsx')}
import LocalTokensNote from ${P('components', 'ds', 'LocalTokensNote.jsx')}
import WorkspaceSwitcher from ${P('components', 'WorkspaceSwitcher.jsx')}
import { LocalInstallBanner, AccountGate } from ${P('pages', 'account', 'common.jsx')}
import { NoWorkspace } from ${P('components', 'ds', 'ApplicationsPanel.jsx')}
import { refusalWords } from ${P('ds', 'workspaceMode.js')}
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
// the server render reads the store's initial state: set it in place
const setCtx = (catalogContext, user) => Object.assign(useStore.getState(), { catalogContext, user })
const ctx = (over = {}) => setCtx({ mode: 'local', role: 'admin', workspace_ui: true, ...over }, { username: 'admin', role: over.role || 'admin' })
const out = {}
out.notices = Object.fromEntries(['needs_identity_provider', 'needs_hosted_control_plane', 'single_user_install', 'needs_multiple_organizations', 'workspaces_switched_off', 'zzz']
  .map(c => [c, R(<SharedOnlyNotice code={c} reason="From the server." />)]))
out.noCode = R(<SharedOnlyNotice />)
ctx()
out.banner = R(<LocalInstallBanner />)
out.tokens = R(<LocalTokensNote />)
out.gateLocal = R(<SharedOnlyGate probe="accountIdentity"><div id="page">PAGE</div></SharedOnlyGate>)
ctx({ workspace_ui: false })
out.bannerOff = R(<LocalInstallBanner />)
out.tokensOff = R(<LocalTokensNote />)
out.gateOff = R(<SharedOnlyGate probe="accountIdentity"><div id="page">PAGE</div></SharedOnlyGate>)
setCtx({ mode: 'shared', role: 'admin', org_wide: true }, { username: 'admin', role: 'admin' })
out.bannerShared = R(<LocalInstallBanner />)
out.tokensShared = R(<LocalTokensNote />)
out.gateShared = R(<SharedOnlyGate probe="accountIdentity"><div id="page">PAGE</div></SharedOnlyGate>)
// the Account refusal for a non-administrator: local words on a local install, the shared words otherwise
ctx({ role: 'operator' })
out.refusedLocal = R(<AccountGate><div>SECRET-PAGE</div></AccountGate>)
setCtx({ mode: 'shared', role: 'viewer', org_wide: true }, { username: 'v', role: 'viewer' })
out.refusedShared = R(<AccountGate><div>SECRET-PAGE</div></AccountGate>)
ctx()
out.adminPage = R(<AccountGate><div>THE-PAGE</div></AccountGate>)
// the switcher: always the current name; the menu is closed in a static render, so the menu itself is checked through the props
const one = [{ id: 'ws_default', name: 'Default', ws_role: 'admin', department_id: 'd1', department_name: 'Default' }]
const two = [...one, { id: 'ws_fin', name: 'Finance', ws_role: 'admin', department_id: 'd1', department_name: 'Default' }]
out.switchOne = R(<WorkspaceSwitcher current={{ id: 'ws_default', name: 'Default' }} workspaces={one} onSelect={() => {}} canManage canCreate local />)
out.switchTwo = R(<WorkspaceSwitcher current={{ id: 'ws_default', name: 'Default' }} workspaces={two} onSelect={() => {}} canManage canCreate local />)
out.apps = R(<NoWorkspace mode="local" workspaceUi />)
out.appsOld = R(<NoWorkspace mode="local" />)
out.words = [refusalWords('default_workspace'), refusalWords('last_workspace_admin'), refusalWords('something_else'), refusalWords(undefined)]
console.log('@@' + JSON.stringify(out))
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
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()

    // one notice per code, each its own sentence, all on the account-unavailable test id
    const n = h.notices
    assert.ok(text(n.needs_identity_provider).includes('Sign-in through an identity provider (SSO) is managed in shared mode. This install signs in with local accounts.'))
    assert.ok(text(n.needs_hosted_control_plane).includes('Connectors and gateways need a hosted control plane (shared mode).'))
    assert.ok(text(n.single_user_install).includes('Applications and projects need workspaces: use a shared install, or switch workspaces on for this local install.'))
    assert.ok(text(n.needs_multiple_organizations).includes('More than one organization needs shared mode.'))
    assert.ok(text(n.workspaces_switched_off).includes('Workspaces are switched off on this install (CC_LOCAL_WORKSPACES=off).'))
    assert.ok(text(n.workspaces_switched_off).includes('restart'), 'says how to turn it on')
    assert.ok(text(n.zzz).includes('From the server.'), 'an unknown code shows the server reason')
    for (const html of Object.values(n)) assert.ok(html.includes('data-testid="account-unavailable"') && !html.includes('Available in shared mode'))
    assert.ok(n.needs_identity_provider.includes('data-code="needs_identity_provider"'))
    assert.ok(text(h.noCode).includes('This page needs a shared install.'))

    // banner and tokens note: a local install with workspaces only
    assert.ok(h.banner.includes('data-testid="local-install-banner"') && text(h.banner) === 'Local install: workspaces and departments organize and budget your work. They are not a security boundary: one administrator sees everything.')
    assert.ok(h.tokens.includes('data-testid="local-tokens-note"') && text(h.tokens).includes('The proxy attributes each request to a workspace'))
    for (const k of ['bannerOff', 'tokensOff', 'bannerShared', 'tokensShared']) assert.equal(h[k], '', k)

    // the gate probes on a local install (a placeholder, never the page before the answer), and is transparent elsewhere
    assert.ok(h.gateLocal.includes('data-testid="shared-only-checking"') && !h.gateLocal.includes('PAGE</div>'))
    assert.ok(h.gateOff.includes('id="page"') && h.gateShared.includes('id="page"'))

    // the Account refusal: local words on a local install, never the page
    assert.ok(text(h.refusedLocal).includes('The Admin console is for the local administrator') && text(h.refusedLocal).includes('403 account_only'))
    assert.ok(!h.refusedLocal.includes('SECRET-PAGE') && !h.refusedShared.includes('SECRET-PAGE'))
    assert.ok(text(h.refusedShared).includes('The Admin console is for org admins'))
    assert.ok(h.adminPage.includes('THE-PAGE'))

    // the switcher shows the current name with one workspace too
    assert.ok(h.switchOne.includes('data-testid="workspace-switcher"') && text(h.switchOne).startsWith('Default'))
    assert.ok(text(h.switchTwo).startsWith('Default'))

    // Applications on a local install with workspaces: the real page (no shared-only note); an older server keeps the old note
    assert.ok(!h.apps.includes('applications-local-note') && text(h.apps).includes('Select a workspace'))
    assert.ok(h.appsOld.includes('Applications need a shared install'))

    // refusal sentences
    assert.equal(h.words[0], 'The default workspace can never be archived or deleted.')
    assert.match(h.words[1], /at least one administrator/)
    assert.equal(h.words[2], 'something_else')
    assert.equal(h.words[3], null)  // JSON: undefined -> null
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
