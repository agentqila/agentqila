// Render test of the Clients & routing editor (docs/handoff/clients-editor): list, form, validation, diff, Save reasons,
// versions, the match test; nothing secret is ever rendered. (Adapted from routingRender.test.js.)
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

test('Clients editor: viewer, invalid, valid, env file, refused file, non-profile route', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-clients-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import ClientsEditor from ${P('components', 'ds', 'ClientsEditor.jsx')}
import { useStore } from ${P('store.js')}
import { formFromProfile } from ${P('ds', 'clientsEditor.js')}
const SECRET = 'sk-ant-' + 'z'.repeat(30)
const eff = { clients: { claude_code: { id: 'claude_code', level: 'O2', match: { routes: ['/v1/messages'], user_agent: ['claude-cli'] } },
  codex: { id: 'codex', level: 'O0', match: { routes: ['/v1/responses'], user_agent: ['codex'] } },
  aider: { id: 'aider', level: 'O1', match: { routes: ['/v1/messages'], user_agent: ['aider'] } } }, default_client: { id: 'default', level: 'O0' } }
const config = { exists: true, version: 'sha256:ab', file_name: 'clients.json', env_file_in_use: false, file_issues: [],
  content: { clients: { aider: { level: 'O1' }, codex: { level: 'O0' } } }, effective: eff, built_in: ['claude_code', 'codex'],
  options: { level: ['O0', 'O1', 'O2', 'O3'], prompt_scoring: ['off', 'workspace', 'on'], tools_mode: ['gate', 'deny_all'],
    tools_additional: ['gate', 'deny_all'], mcp_mode: ['deny', 'allow_listed'], agents_reach: ['none', 'listed', 'all'],
    peers_reach: ['none', 'listed', 'all'], max_depth: [0, 1, 2, 3], auth: ['passthrough', 'proxy_key'], auth_ref_prefix: 'ref:',
    routes: ['/v1/messages', '/v1/responses'],
    protection: { privacy_mode: ['standard', 'encrypted', 'sealed'], content_storage: ['on', 'off'], debug_logs: ['on', 'off'],
      workflow_capture: ['off', 'metadata', 'content'] } },
  upstreams: [{ id: 'anthropic', family: 'anthropic', enabled: true }, { id: 'spare', family: 'anthropic', enabled: false }] }
const provs = [{ id: 'anthropic', host: 'api.anthropic.com', running: { id: 'anthropic', enabled: true, circuit: 'closed' }, saved: { enabled: true, defaults: 'anthropic' }, state: { key: 'running', text: 'Running' } }]
const r = (role, perms, init) => { Object.assign(useStore.getState(), { user: { role }, permissions: perms })
  return renderToString(<MemoryRouter><ClientsEditor initial={init} providers={provs} /></MemoryRouter>) }
const editing = { id: 'aider', isNew: false, form: { ...formFromProfile(eff.clients.aider), level: 'O3', auth: '' } }
const upcfg = { exists: true, version: 'sha256:cd', content: { upstreams: [{ id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic' }] },
  rows: [{ id: 'anthropic', host: 'api.anthropic.com' }], options: { family: ['anthropic', 'openai_responses'] } }
console.log('@@' + JSON.stringify({
  viewer: r('viewer', ['read'], { config }),
  addNew: r('admin', ['read', 'config'], { config, editing: { id: '', isNew: true, form: formFromProfile({}) } }),
  badId: r('admin', ['read', 'config'], { config, editing: { id: 'Bad-Id', isNew: true, form: formFromProfile({}) } }),
  override: r('admin', ['read', 'config'], { config, editing: { id: 'codex', isNew: false, form: { ...formFromProfile(eff.clients.codex), tools_mode: 'gate', mcp_mode: 'allow_listed' } } }),
  provEdit: r('admin', ['read', 'config'], { config, upstreams: upcfg, provider: { id: 'anthropic', isNew: false },
    editing: { id: 'aider', isNew: false, form: { ...formFromProfile(eff.clients.aider), upstream: 'anthropic' } } }),
  provAdd: r('admin', ['read', 'config'], { config, upstreams: upcfg, provider: { id: '', isNew: true }, editing }),
  provDone: r('admin', ['read', 'config'], { config, providerNote: 'Providers apply at the next proxy restart.',
    editing: { id: 'aider', isNew: false, form: { ...formFromProfile(eff.clients.aider), upstream: 'fresh' } } }),
  invalid: r('admin', ['read', 'config'], { config, editing, validation: { ok: false, issues: [{ code: 'secret_in_profile', client: 'aider', field: 'auth' }] } }),
  valid: r('admin', ['read', 'config'], { config, editing, validation: { ok: true, issues: [] },
    match: { applies: true, client: 'claude_code', matched_by: 'user_agent', profile: { level: 'O2', content_storage: true } } }),
  protect: r('admin', ['read', 'config'], { config: { ...config, effective: { ...eff, clients: { ...eff.clients, codex: { ...eff.clients.codex, protection: { content_storage: 'off' } } } } },
    editing: { id: 'codex', isNew: false, form: { ...formFromProfile(eff.clients.codex), prot_content_storage: 'off', prot_privacy_mode: 'sealed' } },
    validation: { ok: true, issues: [] },
    protection: { clients: { codex: { content_storage: { effective: 'off', source: 'client_profile', raised: false, client_profile: 'off' },
      privacy_mode: { effective: 'sealed', source: 'client_profile', raised: false, client_profile: 'sealed' },
      debug_logs: { effective: 'on', source: 'install_floor', raised: false, client_profile: null } } } } }),
  env: r('admin', ['read', 'config'], { config: { ...config, env_file_in_use: true, file_name: 'c.yaml' } }),
  refused: r('admin', ['read', 'config'], { config: { ...config, content: null, file_issues: [{ code: 'secret_in_profile', client: 'aider', field: 'auth' }] } }),
  nomatch: r('admin', ['read', 'config'], { config, match: { applies: false, route: '/v1/chat/completions', routes: ['/v1/messages', '/v1/responses'] } }),
  unknown: r('admin', ['read', 'config'], { config, validation: { ok: false, issues: [] },
    editing: { id: 'aider', isNew: false, form: { ...formFromProfile(eff.clients.aider), level: 'O9', upstream: 'gone', auth: 'ref:team',
      routes: ['/v1/messages', '/v2/custom'], prot_workflow_capture: 'bogus' } } }),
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
    // viewer: one table, one disabled Edit per row, Add client disabled, nothing else in the rows
    assert.ok(h.viewer.includes('data-testid="clients-row-claude_code"') && h.viewer.includes('data-testid="clients-row-aider"'))
    assert.ok(h.viewer.includes('Needs the config privilege') && /disabled=""[^>]*>Edit</.test(h.viewer))
    assert.match(h.viewer, /disabled=""[^>]*data-testid="clients-add">Add client</)
    assert.equal((h.viewer.match(/>Edit</g) || []).length, 4)
    assert.ok(!h.viewer.includes('>Delete<') && !h.viewer.includes('Reset to built-in') && !h.viewer.includes('clients-form'))
    // Delete (a file profile) and Reset to built-in (a changed built-in) live in the edit view
    assert.ok(h.invalid.includes('data-testid="clients-delete"') && !h.invalid.includes('data-testid="clients-reset"'))
    assert.ok(h.override.includes('data-testid="clients-reset"') && !h.override.includes('data-testid="clients-delete"'))
    // Add client opens the same edit view, empty, id first; the id rules show only on error
    assert.ok(h.addNew.includes('data-testid="clients-form"') && h.addNew.includes('>Add client</h3>'))
    assert.ok(h.addNew.indexOf('id="cl-f-id"') < h.addNew.indexOf('data-testid="clients-group-basics"'))
    assert.ok(h.addNew.includes('value=""') && !h.addNew.includes('clients-id-error') && h.addNew.includes('Save is off: Enter an id for the client'))
    assert.ok(h.badId.includes('data-testid="clients-id-error"') && h.badId.includes('Use lowercase letters'))
    // three groups; Advanced collapsed with the non-default count
    for (const g of ['basics', 'privacy', 'advanced']) assert.ok(h.invalid.includes(`data-testid="clients-group-${g}"`), g)
    assert.match(h.addNew, /data-testid="clients-group-advanced" data-open="false"/)
    assert.ok(h.addNew.includes('>all default<') && h.override.includes('>2 non-default settings<'))
    const basics = h.invalid.slice(h.invalid.indexOf('clients-group-basics'), h.invalid.indexOf('clients-group-privacy'))
    assert.ok(basics.includes('>Sends to</label>') && basics.includes('cl-f-level') && basics.includes('cl-f-routes') && !basics.includes('cl-f-tools_mode'))
    const privacy = h.invalid.slice(h.invalid.indexOf('clients-group-privacy'), h.invalid.indexOf('clients-group-advanced'))
    assert.ok(privacy.includes('cl-prot-privacy_mode') && privacy.includes('cl-prot-workflow_capture') && privacy.includes('cl-f-debug_logs'))
    const adv = h.invalid.slice(h.invalid.indexOf('clients-group-advanced'))
    assert.ok(adv.includes('cl-f-tools_mode') && adv.includes('cl-f-mcp_mode') && adv.includes('cl-f-agents_reach') && adv.includes('cl-f-auth'))
    // Edit provider / Add provider next to Sends to; the provider form opens in the same panel; restart note after a save
    assert.ok(h.invalid.includes('data-testid="clients-edit-provider"') && h.invalid.includes('data-testid="clients-add-provider"'))
    assert.ok(!h.viewer.includes('clients-add-provider'))
    assert.ok(h.provEdit.includes('data-testid="clients-provider-flow"') && h.provEdit.includes('data-testid="upstreams-form"') && h.provEdit.includes('Edit provider <span class="font-mono">anthropic</span>'))
    assert.ok(h.provEdit.includes('Providers apply at the next proxy restart.') && !h.provEdit.includes('clients-group-basics'))
    assert.ok(h.provAdd.includes('>Add provider</h3>') && h.provAdd.includes('id="up-f-id"'))
    assert.ok(h.provDone.includes('data-testid="clients-provider-note">Providers apply at the next proxy restart.<'))
    assert.ok(h.provDone.includes('&quot;upstream&quot;: &quot;fresh&quot;'))
    // Basics shows the selected provider's host and health, the same facts as the Sends to cell
    assert.ok(h.provDone.includes('data-testid="clients-provider-summary"') && h.provDone.includes('fresh · not in the providers list'))
    assert.ok(h.invalid.includes('default (anthropic: anthropic)'))
    assert.equal((h.viewer.match(/<table/g) || []).length, 1)
    // invalid: sentence, aria-describedby on fields, Save off with reason, diff before/after
    assert.ok(h.invalid.includes('Not valid: Profile aider holds something that looks like a credential'))
    assert.ok(h.invalid.includes('aria-describedby="cl-f-level-help clients-validation"') && h.invalid.includes('for="cl-f-level"'))
    assert.ok(h.invalid.includes('Save is off: The table is not valid'))
    assert.ok(h.invalid.includes('data-testid="clients-diff"') && h.invalid.includes('&quot;O3&quot;'))
    assert.ok(h.invalid.includes('can only narrow what the install allows') && h.invalid.includes('docs/client-profiles.md'))
    // valid: Save on; match result
    assert.ok(h.valid.includes('Ready to save.') && h.valid.includes('Valid: the validator accepts this table.'))
    assert.ok(h.invalid.includes('data-testid="clients-impact"') && h.invalid.includes('break the prompt cache'))
    assert.ok(h.invalid.includes('keeps the last loaded table in force'))
    // protection: a section per profile, Inherit plus stricter values only, the source text, the list column
    assert.ok(h.protect.includes('data-testid="clients-protection"') && h.protect.includes('can only tighten, never loosen'))
    assert.ok(h.protect.includes('aria-describedby="cl-prot-content_storage-help cl-prot-content_storage-src clients-validation"'))
    const pmSel = h.protect.slice(h.protect.indexOf('id="cl-prot-privacy_mode"'), h.protect.indexOf('id="cl-prot-privacy_mode-help"'))
    assert.ok(pmSel.includes('>Inherit<') && pmSel.includes('>encrypted<') && pmSel.includes('>sealed<') && !pmSel.includes('>standard<'))
    assert.ok(!h.protect.includes('clients-protection-privacy-kept') && !h.protect.includes('not enforced on every capture path'))
    assert.ok(h.protect.includes('Runs under off: set by this client profile.') && h.protect.includes('from the install floor; this profile sets nothing'))
    const store = h.protect.slice(h.protect.indexOf('id="cl-prot-content_storage"'), h.protect.indexOf('id="cl-prot-content_storage-help"'))
    assert.ok(store.includes('>Inherit<') && store.includes('>off<') && !store.includes('>on<'))
    assert.ok(h.protect.includes('data-testid="clients-prot-codex">O0 · store off<'))
    // workflow capture: off / metadata / content, content disabled and explained under Sealed (valid: not sealed)
    const cap = h.protect.slice(h.protect.indexOf('id="cl-prot-workflow_capture"'), h.protect.indexOf('id="cl-prot-workflow_capture-help"'))
    assert.ok(cap.includes('value="off"') && cap.includes('value="metadata"'))
    assert.match(cap, /<option value="content" disabled="" title="not available under Sealed">content \(not available under Sealed\)</)
    assert.ok(h.protect.includes('data-testid="clients-capture-sealed"') && h.protect.includes('runs under Sealed'))
    const capOpen = h.valid.slice(h.valid.indexOf('id="cl-prot-workflow_capture"'), h.valid.indexOf('id="cl-prot-workflow_capture-help"'))
    assert.ok(capOpen.includes('<option value="content">content</option>') && !h.valid.includes('clients-capture-sealed'))
    assert.ok(h.viewer.includes('data-testid="clients-prot-claude_code">'))
    assert.ok(h.env.includes('c.yaml (with CC_CLIENTS_FILE)') && h.env.includes('edit that file'))
    assert.ok(!h.viewer.includes('with CC_CLIENTS_FILE') && h.viewer.includes('Saved in clients.json.'))
    assert.ok(h.refused.includes('role="alert"') && h.refused.includes('the previous table stays in force'))
    // enumerated inputs (plan 2026-11-12): every closed field is a select with the API's options
    const sel = (html, id) => html.slice(html.indexOf(`<select id="${id}"`), html.indexOf('</select>', html.indexOf(`<select id="${id}"`)))
    for (const [id, vals] of [['cl-f-level', ['O0', 'O1', 'O2', 'O3']], ['cl-f-prompt_scoring', ['off', 'workspace', 'on']], ['cl-f-tools_mode', ['gate', 'deny_all']],
      ['cl-f-tools_additional', ['gate', 'deny_all']], ['cl-f-mcp_mode', ['deny', 'allow_listed']], ['cl-f-agents_reach', ['none', 'listed', 'all']],
      ['cl-f-peers_reach', ['none', 'listed', 'all']], ['cl-f-max_depth', ['0', '1', '2', '3']], ['cl-f-upstream', ['', 'anthropic', 'spare']],
      ['cl-f-auth', ['', 'passthrough', 'proxy_key', 'ref']]]) {
      const html = sel(h.valid, id)
      assert.ok(html.length > 0, id)
      for (const v of vals) assert.ok(html.includes(`value="${v}"`), `${id} ${v}`)
    }
    assert.match(sel(h.valid, 'cl-f-upstream'), /<option value="spare" disabled="" title="disabled">spare \(anthropic\) \(disabled\)</)
    assert.ok(h.valid.includes('data-testid="cl-f-routes-group"') && h.valid.includes('Add a custom route'))
    // an unknown saved value renders selected and flagged
    assert.match(sel(h.unknown, 'cl-f-level'), /<option value="O9" selected="">O9 \(not a known option\)</)
    assert.ok(h.unknown.includes('data-testid="cl-f-level-unknown"') && h.unknown.includes('aria-invalid="true"'))
    assert.match(sel(h.unknown, 'cl-f-upstream'), /<option value="gone" selected="">gone \(not a known option\)</)
    assert.match(sel(h.unknown, 'cl-prot-workflow_capture'), /<option value="bogus" selected="">bogus \(not a known option\)</)
    assert.match(sel(h.unknown, 'cl-f-auth'), /<option value="ref" selected="">/)
    assert.ok(h.unknown.includes('value="team"') && h.unknown.includes('/v2/custom') && h.unknown.includes('(custom)'))
    // and survives the save round trip unchanged (the After diff carries it as written)
    assert.ok(h.unknown.includes('&quot;O9&quot;') && h.unknown.includes('&quot;gone&quot;') && h.unknown.includes('&quot;bogus&quot;') && h.unknown.includes('&quot;ref:team&quot;'))
    for (const k of Object.keys(h)) { assert.ok(!/text-\[\d+px\]/.test(h[k]), k + ': tiny text'); assert.ok(!h[k].includes('sk-ant-'), k) }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
