// Server render of the settings story (Setup page): chapter rows, "More in this step", locked / secret / managed-elsewhere rows,
// the read-only database message, the step bar marks and the Review step. Same esbuild render as scopeSidebarRender.test.js.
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

test('setup story: rows, folds, locked, secret, managed link, read-only database, step bar, review', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-setup-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ChapterView from ${P('pages', 'account', 'setup', 'ChapterView.jsx')}
import SettingRow from ${P('pages', 'account', 'setup', 'SettingRow.jsx')}
import { SetupStoryView, SetupStoryError } from ${P('pages', 'account', 'setup', 'SetupStory.jsx')}
import ReviewStep from ${P('pages', 'account', 'setup', 'ReviewStep.jsx')}
import OrgNameField from ${P('components', 'ds', 'OrgNameField.jsx')}
const S = (name, o = {}) => ({ name, kind: 'flag', options: ['on', 'off'], default: 'off', value: 'off', source: 'default', locked: false, applies: 'live', pending_restart: false, secret: false, has_value: true, editable: true, managed_at: null, ...o })
const ws = { ref: 'setting:CC_WORKSPACES_LOCAL', plain: 'Use workspaces on this computer', why: 'Keeps teams apart.', essential: true, setting: S('CC_WORKSPACES_LOCAL') }
const modern = { ref: 'setting:CC_MODERN_UI', plain: 'Start in the modern interface', why: 'A cleaner look.', essential: false, setting: S('CC_MODERN_UI', { source: 'ui', value: 'on', applies: 'restart', pending_restart: true }) }
const locked = { ref: 'setting:CC_CORS', plain: 'Allowed dashboard addresses', why: 'Which sites may call the dashboard.', essential: true, setting: S('CC_CORS', { kind: 'origins', value: 'https://a.example', source: 'env var', locked: true }) }
const hook = { ref: 'setting:CC_HOOK_URL', plain: 'Where to send incident notices', why: 'A chat or pager address.', essential: true, setting: S('CC_HOOK_URL', { kind: 'secret_url', value: 'https://hooks.example/SECRETPART', source: 'ui', secret: true, has_value: true }) }
const debug = { ref: 'setting:CC_PROXY_DEBUG', plain: 'Debug mode', why: 'Holds live requests for inspection.', essential: false, setting: S('CC_PROXY_DEBUG', { editable: false, managed_at: '/debug/setup' }) }
const enf = { ref: 'setting:CC_LOCAL_TOKEN_ENFORCEMENT', plain: 'Require a workspace token on every request', why: 'Without a token a request cannot be tied to a workspace.', essential: false,
  option_labels: { attribute_only: 'Accept it and file it under a workspace anyway', require_token: 'Refuse it' },
  setting: S('CC_LOCAL_TOKEN_ENFORCEMENT', { kind: 'choice', options: ['attribute_only', 'require_token'], default: 'attribute_only', value: 'require_token', source: 'ui' }) }
const story = { chapters: [
  { id: 'basics', title: 'Basics', intro: 'Where the proxy lives.', collapsed: false, items: [ws, modern, { ref: 'link:/connections', plain: 'Connect a model', why: 'So requests can reach a provider.', essential: false }] },
  { id: 'access', title: 'Who can connect', intro: 'Who may send requests.', collapsed: false, items: [locked] },
  { id: 'safety', title: 'Safety and incidents', intro: 'Notices.', collapsed: false, items: [{ ...hook, setting: { ...hook.setting, has_value: false } }, debug] },
  { id: 'extras', title: 'Optional extras', intro: 'More.', collapsed: true, items: [{ ...modern, essential: false }, enf] },
] }
const org = { updated_at: null }

const orgStory = { chapters: [{ id: 'org', title: 'Organization', intro: '', collapsed: false, items: [{ ref: 'org:proxy_public_url', plain: 'Public proxy address', why: 'w', essential: true }] }] }
const noop = () => {}
const W = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const ch1 = W(<ChapterView chapter={story.chapters[0]} story={story} org={org} onSaved={noop} onNext={noop} onBack={noop} />)
const lockedRow = W(<SettingRow item={locked} onSave={noop} />)
const secretRow = W(<SettingRow item={hook} onSave={noop} />)
const debugRow = W(<SettingRow item={debug} onSave={noop} />)
const enfRow = W(<SettingRow item={enf} onSave={noop} />)
const orgBare = W(<OrgNameField ctx={{ mode: 'shared', org_name: '' }} bare />)
const orgBoxed = W(<OrgNameField ctx={{ mode: 'shared', org_name: '' }} />)
const restartRow = W(<SettingRow item={modern} onSave={noop} />)
const blocked = W(<ChapterView chapter={story.chapters[2]} story={story} org={org} onSaved={noop} onNext={noop} onBack={noop} initialBlocked="no writable database: instance settings cannot be changed" />)
const list = W(<SetupStoryView story={story} org={org} view="list" onOpen={noop} onReload={noop} />)
const step = W(<SetupStoryView story={story} org={org} view="access" onOpen={noop} onReload={noop} />)
const review = W(<ReviewStep story={story} onBack={noop} onDone={noop} />)
const orgFail = W(<SetupStoryView story={orgStory} org={null} orgError="The server could not answer just now." view="org" onOpen={noop} onReload={noop} />)
const errGeneric = W(<SetupStoryError error="The server could not answer just now." />)
const errForbidden = W(<SetupStoryError error="" forbidden />)
console.log('@@' + JSON.stringify({ orgFail, errGeneric, errForbidden, ch1, lockedRow, secretRow, debugRow, restartRow, enfRow, orgBare, orgBoxed, blocked, list, step, review }))
`)
    writeFileSync(join(dir, 'run.cjs'), `const store = new Map()
global.localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400 }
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

    // chapter 1: its essential row first, the rest folded under "More in this step"; no key name as visible text
    assert.ok(h.ch1.includes('Use workspaces on this computer') && h.ch1.includes('Keeps teams apart.'))
    assert.ok(h.ch1.includes('More in this step'))
    assert.ok(h.ch1.includes('Save and continue'))
    assert.ok(h.ch1.includes('Looks right'), 'an essential default can be confirmed')
    assert.ok(h.ch1.includes('href="/connections"'))
    // a locked setting: no control, the reason
    assert.ok(!/<input|<select/.test(h.lockedRow) && h.lockedRow.includes('set by the environment'))
    // a secret URL: set / not set, never the value
    assert.ok(!h.secretRow.includes('SECRETPART') && !h.secretRow.includes('hooks.example'))
    assert.ok(h.secretRow.includes('Set'))
    // managed elsewhere: a link, never a control
    assert.ok(h.debugRow.includes('href="/debug/setup"') && !/<input|<select/.test(h.debugRow))
    // a choice select shows plain labels and submits the raw value
    assert.ok(h.enfRow.includes('>Refuse it</option>') && h.enfRow.includes('value="require_token"') && !h.enfRow.includes('>require_token</option>'))
    // review prints the label, not the raw word
    assert.ok(h.review.includes('Refuse it') && !h.review.includes('>require_token<'))
    // the org name inside the story has no box and no second visible label; the settings page keeps the old look
    assert.ok(!h.orgBare.includes('border-white/5') && h.orgBare.includes('sr-only'))
    assert.ok(h.orgBoxed.includes('border-white/5') && !h.orgBoxed.includes('sr-only'))
    // restart-applied setting says so
    assert.ok(h.restartRow.includes('takes effect after a restart'))
    // read-only database: the message in the chapter, Save disabled for settings
    assert.ok(h.blocked.includes('data-testid="chapter-blocked"') && h.blocked.includes('no writable database'))
    assert.match(h.blocked, /<button[^>]*disabled=""[^>]*>Save and continue/)
    // step bar: statuses from the model; a chapter with no essentials has no mark
    for (const v of [h.list, h.step]) {
      assert.ok(v.includes('data-testid="setup-stepbar"') && v.includes('href="/account/settings/all"') && v.includes('All settings'))
      assert.ok(v.includes('data-status="attention"'), 'safety: secret set but restart? the model decides')
      assert.ok(v.includes('data-chapter="extras"') && !/data-chapter="extras"[^>]*data-status=/.test(v))
    }
    assert.ok(h.list.includes('data-testid="setup-chapter-list"'))
    assert.ok(h.step.includes('Step 2 of 4') && h.step.includes('Who can connect'))
    // review: changed values; restart flagged; secret as set, never its value
    assert.ok(h.review.includes('Start in the modern interface') && h.review.includes('takes effect after a restart'))
    assert.ok(h.review.includes('Where to send incident notices') && !h.review.includes('SECRETPART'))
    assert.ok(h.review.includes('Done'))
    // a failed org read: a warning with the reason, the org row disabled and saying why
    assert.ok(h.orgFail.includes('data-testid="setup-org-error"') && h.orgFail.includes('Organization fields could not be loaded: The server could not answer just now. They are shown read-only.'))
    assert.ok(h.orgFail.includes('data-testid="org-row-disabled"') && h.orgFail.includes('could not be loaded'))
    // the story itself failed: the reason and a way onward; a 403 gets its own plain sentence
    assert.ok(h.errGeneric.includes('The server could not answer just now.') && h.errGeneric.includes('href="/account/settings/all"') && h.errGeneric.includes('Open All settings'))
    assert.ok(h.errForbidden.includes('Only admins with configuration access can change setup.') && h.errForbidden.includes('href="/account/settings/all"'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
