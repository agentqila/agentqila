// Render test of the role-views UI (P4, P5-UI): the merged Roles page parts (loading, empty, refused option, 409, diff, effects,
// matrix, history) and the preview / access-changed banners. Same harness as customRolesRender.test.js (esbuild + renderToString).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Roles page parts and the role-view banners render what the model says', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-roleviews-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import RolesWorkbench, { RolesTable, RoleEditor, RoleMatrix, HistoryPanel, ConflictNotice } from ${P('pages', 'account', 'RolesWorkbench.jsx')}
import { RoleViewBanners } from ${P('components', 'ds', 'RoleViewSync.jsx')}
import { SCHEMA, ROLES, HISTORY, VIEW_PREVIEW } from ${P('ds', 'roleViewsFixtures.js')}
import { roleRows, draftFromRole, emptyDraft, matrixModel } from ${P('ds', 'roleViews.js')}
import { useStore } from ${P('store.js')}
const noop = () => {}
const rows = roleRows(SCHEMA.presets, ROLES)
const saved = draftFromRole(ROLES[0])
const lookups = { departments: [{ id: 'dept_1', name: 'Finance' }], workspaces: [{ id: 'ws_1', name: 'Payments' }] }
const common = { schema: SCHEMA, onChange: noop, onSave: noop, onReset: noop, onCancel: noop, busy: false, error: '', conflict: null, onTakeTheirs: noop, onKeepMine: noop,
  effects: { loading: false, error: '', lines: [] }, held: null, lookups, dashboards: [{ value: 'dash_1', label: 'Finance weekly' }], readOnly: false, note: '', onNote: noop }
const edited = { ...saved, capabilities: ['overview.view', 'incidents.view'], profile: { ...saved.profile, landing: 'incidents' } }
const list = { rows, onOpen: noop, onDuplicate: noop, onHistory: noop, onArchive: noop, onRestore: noop, onDelete: noop, onAssign: noop, onPreview: noop, canPreview: true }
useStore.setState({ user: { role: 'admin' }, catalogContext: { role_views: true, mode: 'shared' } })
console.log('@@' + JSON.stringify({
  list: renderToString(<RolesTable {...list} />),
  empty: renderToString(<RolesTable {...list} rows={[]} />),
  noPreview: renderToString(<RolesTable {...list} canPreview={false} />),
  fresh: renderToString(<RoleEditor {...common} draft={emptyDraft()} saved={emptyDraft()} />),
  refused: renderToString(<RoleEditor {...common} draft={{ ...saved, level: 'workspace', capabilities: ['overview.view'] }} saved={saved} held={new Set(['overview.view', 'incidents.view'])} />),
  diff: renderToString(<RoleEditor {...common} draft={edited} saved={saved} effects={{ loading: false, error: '', lines: ['2 people affected', '2 lose cost.view_totals'] }} />),
  effectsRefused: renderToString(<RoleEditor {...common} draft={edited} saved={saved} effects={{ loading: false, error: 'This would leave the organization with no one who can manage roles and users', lines: [] }} />),
  conflict: renderToString(<RoleEditor {...common} draft={edited} saved={saved} conflict={{ ...ROLES[0], version: 4, updated_by: 'ann' }} error="" />),
  conflictAlone: renderToString(<ConflictNotice current={{ version: 4, updated_by: 'ann' }} onTakeTheirs={noop} onKeepMine={noop} />),
  saveError: renderToString(<RoleEditor {...common} draft={saved} saved={saved} error="You cannot give a permission you do not hold yourself: audit.read" />),
  readOnly: renderToString(<RoleEditor {...common} draft={{ ...emptyDraft(), name: 'Admin', capabilities: ['overview.view'] }} saved={emptyDraft()} readOnly />),
  matrix: renderToString(<RoleMatrix model={matrixModel(SCHEMA, rows, ['viewer', 'crole_0123456789abcdef'])} onToggle={noop} />),
  history: renderToString(<HistoryPanel role={ROLES[0]} versions={HISTORY} loading={false} error="" onRevert={noop} onClose={noop} />),
  loading: renderToString(<MemoryRouter initialEntries={['/account/roles']}><RolesWorkbench /></MemoryRouter>),
  banners: renderToString(<RoleViewBanners view={VIEW_PREVIEW} preview={null} accessChanged onExit={noop} onDismiss={noop} />),
  bannersOff: renderToString(<RoleViewBanners view={null} preview={null} accessChanged={false} onExit={noop} onDismiss={noop} />),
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    const dis = (html, id) => new RegExp(`<input[^>]*data-testid="${id}"[^>]*disabled=""|<input[^>]*disabled=""[^>]*data-testid="${id}"`).test(html)
    const btnDis = (html, id) => new RegExp(`<button[^>]*data-testid="${id}"[^>]*disabled=""|<button[^>]*disabled=""[^>]*data-testid="${id}"`).test(html)

    // list: presets first (read-only), customs with owner, level, version, permissions, people, status; delete off while assigned; preview button
    assert.ok(h.list.indexOf('role-row-admin') < h.list.indexOf('role-row-crole_0123456789abcdef'))
    assert.ok(h.list.includes('Organization') && h.list.includes('Workspace') && h.list.includes('v3') && h.list.includes('Archived'))
    assert.ok(/data-testid="users-crole_0123456789abcdef">2</.test(h.list) && /data-testid="caps-crole_0123456789abcdef">2</.test(h.list))
    assert.ok(btnDis(h.list, 'delete-crole_0123456789abcdef') && h.list.includes('Still assigned: archive it instead'))
    assert.ok(!btnDis(h.list, 'delete-crole_1111111111111111'))
    assert.ok(h.list.includes('data-testid="restore-crole_1111111111111111"') && h.list.includes('data-testid="archive-crole_0123456789abcdef"'))
    assert.ok(h.list.includes('data-testid="open-admin"') && />View</.test(h.list), 'a preset is viewed, not edited')
    assert.ok(h.list.includes('data-testid="preview-crole_0123456789abcdef"') && h.list.includes('Preview as role'))
    assert.ok(!h.noPreview.includes('Preview as role'))
    assert.ok(h.empty.includes('data-testid="roles-empty"'))

    // editor: dropdowns for fixed sets, grouped permissions, sensitive badge, a refused option greyed with the reason
    assert.ok(/<select[^>]*data-testid="role-level"/.test(h.fresh) && /<select[^>]*data-testid="profile-landing"/.test(h.fresh) && /<select[^>]*data-testid="profile-density"/.test(h.fresh))
    assert.ok(/<select[^>]*data-testid="role-owner-kind"/.test(h.fresh) && /<select[^>]*data-testid="profile-dashboard"/.test(h.fresh))
    assert.ok(!/<input[^>]*type="text"[^>]*data-testid="profile-/.test(h.fresh), 'no free-typed profile ids')
    assert.ok(h.fresh.includes('data-testid="perm-group-observe"') && h.fresh.includes('data-testid="sensitive-runs.view_rows"') && h.fresh.includes('Create role'))
    assert.ok(h.fresh.includes('Give the role a name') && btnDis(h.fresh, 'role-save'))
    assert.ok(h.fresh.includes('Finance weekly'))
    assert.ok(dis(h.refused, 'perm-overview.view') === false, 'a checked option stays removable')
    assert.ok(dis(h.refused, 'perm-audit.read') && h.refused.includes('data-testid="perm-reason-audit.read"'))
    assert.ok(h.refused.includes('You do not hold this permission'))
    assert.ok(h.refused.includes('Also gives: overview.view'))

    // diff and effects
    assert.ok(h.diff.includes('data-testid="diff-added-incidents.view"') && h.diff.includes('data-testid="diff-removed-cost.view_totals"'))
    assert.ok(h.diff.includes('Landing page') && h.diff.includes('2 people affected') && h.diff.includes('2 lose cost.view_totals'))
    assert.ok(!btnDis(h.diff, 'role-save') && !btnDis(h.diff, 'role-reset'))
    assert.ok(h.effectsRefused.includes('data-testid="effects-refused"') && h.effectsRefused.includes('no one who can manage roles'))
    assert.ok(btnDis(h.saveError, 'role-save') && h.saveError.includes('data-testid="diff-clean"'), 'nothing to save yet')
    assert.ok(h.saveError.includes('do not hold yourself'))

    // 409: the newer version, with both ways forward
    assert.ok(h.conflict.includes('data-testid="role-conflict"') && h.conflict.includes('now version 4, by ann') && h.conflict.includes('data-testid="conflict-keep"') && h.conflict.includes('data-testid="conflict-take"'))
    assert.ok(h.conflictAlone.includes('Someone else saved this role first'))

    // a preset is shown read-only: no save, no reset
    assert.ok(h.readOnly.includes('(read-only)') && !h.readOnly.includes('data-testid="role-save"') && h.readOnly.includes('>Close<'))

    // matrix: a cell per permission and role, the built-in column read-only with the reason, a real table for screen readers
    assert.ok(/data-testid="cell-cost.view_totals-crole_0123456789abcdef" data-state="granted"/.test(h.matrix) && /data-testid="cell-cost.view_totals-viewer" data-state="none"/.test(h.matrix))
    assert.ok(h.matrix.includes('<caption') && h.matrix.includes('scope="row"') && h.matrix.includes('Built-in roles cannot be changed'))

    // history: newest first, current marked, revert only on older versions
    assert.ok(h.history.indexOf('version-3') < h.history.indexOf('version-2') && h.history.includes('Current') && h.history.includes('data-testid="revert-2"') && !h.history.includes('data-testid="revert-3"'))

    // page states: loading shows a status; the flag-on Roles page mounts the workbench
    assert.ok(h.loading.includes('data-testid="roles-loading"'))
    // the flag picks the page (zustand's server snapshot cannot be seeded here, so the switch is pinned in the source)
    const roles = readFileSync(fileURLToPath(new URL('../pages/account/Roles.jsx', import.meta.url)), 'utf8')
    assert.ok(/role_views === true/.test(roles) && /on \? <WorkbenchPage \/> : <RolesPage \/>/.test(roles), 'flag off keeps the existing page')
    assert.ok(/<RolesWorkbench \/>/.test(roles))

    // P5: the preview banner is always shown with Exit; "Your access changed" with Dismiss; nothing with neither
    assert.ok(h.banners.includes('Previewing Finance reviewer') && h.banners.includes('data-testid="preview-exit"') && h.banners.includes('Your access changed') && h.banners.includes('data-testid="access-changed-dismiss"'))
    assert.equal(h.bannersOff, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
