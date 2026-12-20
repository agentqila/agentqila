// Admin console > Features (the switches), server-rendered for every state: loading, error with retry, empty, rows (on, off, risky,
// locked by the environment, core, owned elsewhere, request waiting), the dependency preview dialog (confirm, request, blocked), the
// requests panel, the scope picker (shared only). Every switch is a labelled role=switch button; the "why" text is tied to it.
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

const mk = (id, name, category, over = {}) => ({ id, name, category, risky: false, requires: [], pending: null, why: '', catalog: { on: `${name} is on.`, off: `${name} is off.`, cost: 'Nothing.' },
  state: { id, enabled: true, reason: '' }, control: { id, kind: 'registry', scopes: ['instance'], locked: false, locked_by: null, kill: true, owner_link: null }, ...over })
const DATA = {
  shared: false, edition: 'community', pillars: ['Observability', 'Evaluation', 'Compression'], pending_count: 0, solo_optin: false, requests: [],
  rows: [
    mk('incident_detector', 'Incident detector', 'Observability', { state: { id: 'incident_detector', enabled: false, reason: 'flag_off' }, why: 'Turned off: it is off until an administrator switches it on.' }),
    mk('judges_rules', 'Judges and rules', 'Evaluation', { risky: true, state: { id: 'judges_rules', enabled: false, reason: 'killed' }, why: 'Stopped by its kill switch.' }),
    mk('local_workspaces', 'Workspaces in local mode', 'Observability', { control: { id: 'local_workspaces', kind: 'registry', scopes: ['instance'], locked: true, locked_by: 'CC_LOCAL_WORKSPACES', kill: true } }),
    mk('compression_pipeline', 'Compression pipeline', 'Compression', { control: { id: 'compression_pipeline', kind: 'fixed', scopes: [], locked: false, kill: false } }),
    mk('mcp_gateway', 'MCP gateway', 'Evaluation', { state: { id: 'mcp_gateway', enabled: false, reason: 'flag_off' }, why: 'Turned off.', control: { id: 'mcp_gateway', kind: 'linked', scopes: [], locked: false, owner_link: '/account/gateways' } }),
    mk('quality_monitor', 'Quality monitor', 'Evaluation', { pending: { request_id: 'fs_1' } }),
  ],
}
const OPTS = [{ value: 'none', label: 'Not allowed' }, { value: 'department', label: 'Departments' }, { value: 'workspace', label: 'Departments and workspaces' }]
const OV = { active: [{ level: 'department', scope_id: 'd1', name: 'Support', by: 'ann', at: '2026-11-20T10:00:00Z' }], stale: [{ level: 'workspace', scope_id: 'w1', name: 'W1' }] }
const SHARED = { ...DATA, shared: true, override_options: OPTS, rows: DATA.rows.map(r => ({ ...r, pending: null, set_at: r.id === 'compression_pipeline' ? 'install' : 'organization',
  override_at: r.id === 'quality_monitor' ? 'department' : 'none', overrides: r.id === 'quality_monitor' ? OV : { active: [], stale: [] },
  control: r.control.scopes.length ? { ...r.control, scopes: r.id === 'quality_monitor' ? ['instance', 'org', 'department'] : ['instance', 'org'] } : r.control })) }
const PLAN = { ok: true, id: 'workspace_token_enforcement', name: 'Workspace token enforcement', desired: 'on', noop: false, kill: false, needs_approval: true,
  cascades: [{ id: 'local_workspaces', name: 'Workspaces in local mode', action: 'enable', reason: 'Enforcement needs workspaces.' }, { id: 'j', name: 'Judges', action: 'stops', reason: 'Judges need it.' }],
  consequences: [{ id: 'workspace_token_enforcement', name: 'Workspace token enforcement', on: 'Calls need a token.', cost: 'Untokened calls are refused.' }], blocks: [],
  effect: { on: 'Requests without a token are refused.', off: 'Attributed only.', cost: 'None.' } }
const REQ = { request_id: 'fs_1', feature_id: 'judges_rules', scope_kind: 'system', scope_id: '', desired: 'on', kill: false, state: 'pending', requested_by: 'ana', requested_at: '2026-11-22T10:00:00Z', approval_code: '' }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import AccountFeatures, { FeaturesView, PlanDialog, RequestsPanel, SwitchRow, Switch } from ${P('pages', 'account', 'Features.jsx')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const base = { data: null, err: '', scope: 'instance', setScope: noop, workspace: '', setWorkspace: noop, workspaces: [{ id: 'ws_a', name: 'Alpha' }], dialog: null, notice: null, busy: false,
  me: 'bob', mode: 'local', onRetry: noop, onToggle: noop, onKill: noop, onDecide: noop, onConfirm: noop, onCloseDialog: noop, onDismiss: noop }
const V = over => R(<FeaturesView {...base} {...over} />)
const data = ${JSON.stringify(JSON.stringify({ DATA, SHARED, PLAN, REQ }))}
const { DATA, SHARED, PLAN, REQ } = JSON.parse(data)
const out = {
  page: R(<AccountFeatures />),
  loading: V({}),
  error: V({ err: 'The features could not be read.' }),
  empty: V({ data: { ...DATA, rows: [], pillars: [] } }),
  local: V({ data: DATA }),
  shared: V({ data: SHARED }),
  sharedWs: V({ data: SHARED, scope: 'workspace' }),
  sharedOrg: V({ data: SHARED, scope: 'org' }),
  sharedDept: V({ data: SHARED, scope: 'department', department: 'd1', departments: [{ id: 'd1', name: 'Support' }] }),
  sharedWsPicked: V({ data: SHARED, scope: 'workspace', workspace: 'ws_a' }),
  notice: V({ data: DATA, notice: { tone: 'ok', text: 'Switched. The change is in the audit log.' } }),
  confirm: R(<PlanDialog plan={PLAN} shared={false} onConfirm={noop} onClose={noop} />),
  request: R(<PlanDialog plan={PLAN} shared onConfirm={noop} onClose={noop} />),
  blocked: R(<PlanDialog plan={{ ...PLAN, ok: false, cascades: [], consequences: [], blocks: [{ code: 'env_locked', id: 'x', message: 'CC_LOCAL_WORKSPACES is set by an environment variable.' }] }} shared onConfirm={noop} onClose={noop} />),
  noopDlg: R(<PlanDialog plan={{ ...PLAN, noop: true }} shared onConfirm={noop} onClose={noop} />),
  requestsOther: R(<RequestsPanel requests={[REQ]} names={{ judges_rules: 'Judges and rules' }} me="bob" soloOptin={false} busy={false} onDecide={noop} />),
  requestsOwn: R(<RequestsPanel requests={[REQ]} names={{}} me="ana" soloOptin={false} busy={false} onDecide={noop} />),
  requestsSolo: R(<RequestsPanel requests={[{ ...REQ, state: 'applied', approval_code: 'solo_override' }]} names={{}} me="ana" soloOptin busy={false} onDecide={noop} />),
  switchOn: R(<Switch checked label="X: on" onClick={noop} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of the Features page and its dialogs', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-features-ctl-'))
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
    // loading, error with retry, empty
    assert.match(h.page, /data-testid="feature-loading"/)
    assert.match(h.loading, /aria-busy="true"/)
    assert.match(h.error, /data-testid="feature-error"/)
    assert.match(h.error, /data-testid="feature-retry"/)
    assert.match(text(h.error), /The features could not be read/)
    assert.doesNotMatch(h.error, /feature-loading/)
    assert.match(h.empty, /data-testid="feature-empty"/)
    // rows, grouped by pillar in the server order
    const pillars = [...h.local.matchAll(/data-testid="feature-pillar-([A-Za-z]+)"/g)].map(m => m[1])
    assert.deepEqual(pillars, ['Observability', 'Evaluation', 'Compression'])
    assert.match(text(h.local), /Incident detector Off/)
    assert.match(text(h.local), /Judges and rules Killed Risky/)
    assert.match(text(h.local), /Workspaces in local mode On Locked by environment/)
    assert.match(text(h.local), /Compression pipeline Always on/)
    assert.match(text(h.local), /Request waiting/)
    // the switch is a labelled role=switch button tied to its why-text
    assert.match(h.local, /<button[^>]*role="switch"[^>]*aria-checked="false"[^>]*aria-label="Incident detector: off"[^>]*aria-describedby="feature-why-incident_detector"/)
    assert.match(h.local, /id="feature-why-incident_detector"/)
    assert.match(text(h.local), /Turned off: it is off until an administrator switches it on\./)
    // locked, core, owned elsewhere and pending rows cannot be switched, and say why
    for (const id of ['local_workspaces', 'compression_pipeline', 'mcp_gateway', 'quality_monitor']) {
      assert.match(h.local, new RegExp(`data-testid="feature-switch-${id}"`))
      const sw = h.local.match(new RegExp(`<button[^>]*data-testid="feature-switch-${id}"[^>]*>`))[0]
      assert.match(sw, /disabled=""/, id)
    }
    assert.match(text(h.local), /Set by the environment variable CC_LOCAL_WORKSPACES/)
    assert.match(text(h.local), /always on, never switched/)
    assert.match(h.local, /href="\/account\/gateways"[^>]*data-testid="feature-owner-link"|data-testid="feature-owner-link"[^>]*href="\/account\/gateways"/)
    assert.match(text(h.local), /waiting for approval/)
    const incident = h.local.match(/<button[^>]*data-testid="feature-switch-incident_detector"[^>]*>/)[0]
    assert.doesNotMatch(incident, /disabled=""/)
    assert.match(h.local, /data-testid="feature-kill-local_workspaces"/, 'an enabled row with a kill switch has the kill button')
    assert.doesNotMatch(h.local, /data-testid="feature-kill-incident_detector"/, 'an off row has nothing to kill')
    assert.match(h.local, /data-testid="feature-audit-link"[^>]*>|href="\/account\/audit"/)
    assert.match(text(h.local), /Settings behind the features/)
    // the older switchboard survives under the new page
    assert.match(h.page, /data-testid="feature-settings-behind"/)
    // scope picker: shared only; workspace scope asks for a workspace and holds the switches until one is chosen
    assert.doesNotMatch(h.local, /feature-scope-select/)
    assert.match(h.shared, /data-testid="feature-scope-select"/)
    assert.match(text(h.shared), /for an organization/)
    // set-at chips, the Overridable filter from the server's options, the org view's Allow overrides control, counts, stale clear
    assert.match(text(h.shared), /Quality monitor.*Organization Overridable: Departments/)
    assert.match(h.shared, /data-testid="feature-level-select"/)
    assert.match(text(h.shared), /Not allowed Departments Departments and workspaces/)
    assert.doesNotMatch(h.shared, /data-testid="feature-override-quality_monitor"/)
    assert.match(h.sharedOrg, /data-testid="feature-override-quality_monitor"/)
    assert.doesNotMatch(h.sharedOrg, /data-testid="feature-override-compression_pipeline"/)
    assert.match(text(h.sharedOrg), /1 override/)
    assert.match(text(h.sharedOrg), /1 override no longer apply\. Clear them/)
    assert.match(h.sharedOrg, /department Support: off, by ann on 2026-11-20/)
    assert.match(text(h.sharedOrg), /Compression pipeline Always on Install/)
    // department view: a picker, the switch only where overriding is allowed, else the reason
    assert.match(h.sharedDept, /data-testid="feature-department-select"/)
    assert.match(text(h.sharedDept), /Set by the organization; overriding is not allowed\./)
    assert.doesNotMatch(h.sharedDept.match(/<button[^>]*data-testid="feature-switch-quality_monitor"[^>]*>/)[0], /disabled=""/)
    assert.match(h.sharedDept.match(/<button[^>]*data-testid="feature-switch-incident_detector"[^>]*>/)[0], /disabled=""/)
    assert.match(h.sharedWs, /data-testid="feature-workspace-select"/)
    assert.match(h.sharedWs, /data-testid="feature-pick-workspace"/)
    assert.match(h.sharedWs.match(/<button[^>]*data-testid="feature-switch-incident_detector"[^>]*>/)[0], /disabled=""/)
    assert.doesNotMatch(h.sharedWsPicked, /feature-pick-workspace/)
    assert.match(h.notice, /data-testid="feature-notice"/)
    // the dependency preview
    assert.match(h.confirm, /data-mode="confirm"/)
    assert.match(text(h.confirm), /Turn on Workspace token enforcement\?/)
    assert.match(text(h.confirm), /Also turns on.*Also turns on Workspaces in local mode/)
    assert.match(text(h.confirm), /Will stop working.*Stops working: Judges/)
    assert.match(text(h.confirm), /Untokened calls are refused/)
    assert.match(h.request, /data-mode="request"/)
    assert.match(text(h.request), /waits until a different administrator approves it/)
    assert.match(text(h.request), /Send for approval/)
    assert.match(h.blocked, /data-mode="blocked"/)
    assert.match(text(h.blocked), /environment variable/)
    assert.match(h.blocked.match(/<button[^>]*>Turn on<\/button>/)[0], /disabled=""/)
    assert.match(h.noopDlg, /data-testid="plan-noop"/)
    // requests: another admin approves or rejects, the requester only cancels, a self-approval is marked
    assert.match(h.requestsOther, /data-testid="feature-request-approve"/)
    assert.match(h.requestsOther, /data-testid="feature-request-reject"/)
    assert.match(text(h.requestsOther), /Judges and rules: turn on \(this install\), asked by ana on 2026-11-22/)
    assert.doesNotMatch(h.requestsOwn, /feature-request-approve/)
    assert.match(h.requestsOwn, /data-testid="feature-request-cancel"/)
    assert.match(text(h.requestsSolo), /Self-approved/)
    assert.match(h.switchOn, /aria-checked="true"/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
