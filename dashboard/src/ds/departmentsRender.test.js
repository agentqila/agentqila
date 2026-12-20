// Account > Departments: the pure helpers (name check, list rows, lifecycle) and a render of the department detail
// sections in order, the default department's danger zone, the ownership-change guard (no preview, no crash), and the
// New department dialog fields.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { nameProblem, departmentRows, onlyDefault, movableWorkspaces, workspacesIn, lifecycleState, count, lengthHint } from './departmentsView.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

const deps = [
  { id: 'd0', name: 'Default', status: 'active', is_default: true, workspaces: 1, version: 1 },
  { id: 'd1', name: 'Finance', status: 'active', is_default: false, workspaces: 1, version: 2 },
  { id: 'd2', name: 'Archive', status: 'archived', is_default: false, workspaces: 0, version: 1 },
]

test('helpers: name check, rows, search, lifecycle, counts', () => {
  assert.equal(nameProblem('', deps), 'Give the department a name.')
  assert.equal(nameProblem('  finance ', deps), 'A department with this name already exists.')
  assert.equal(nameProblem('finance', deps, 'd1'), '', 'renaming to its own name is fine')
  assert.match(nameProblem('x'.repeat(129), deps), /at most 128/)
  assert.equal(nameProblem('Legal', deps), '')
  assert.equal(lengthHint('Legal'), '5/128')
  const rows = departmentRows(deps, { d1: 2 }, '')
  assert.deepEqual(rows.map(r => r.id), ['d0', 'd2', 'd1'].sort((a, b) => (a === 'd0' ? -1 : b === 'd0' ? 1 : deps.find(d => d.id === a).name.localeCompare(deps.find(d => d.id === b).name))))
  assert.equal(rows.find(r => r.id === 'd1').admins, 2)
  assert.equal(rows.find(r => r.id === 'd0').admins, null, 'unknown count stays unknown')
  assert.deepEqual(departmentRows(deps, {}, 'fin').map(r => r.id), ['d1'])
  assert.equal(onlyDefault([deps[0]]), true)
  assert.equal(onlyDefault(deps), false)
  assert.equal(onlyDefault([]), false)
  const ws = [{ id: 'a', department_id: 'd0' }, { id: 'b', department_id: 'd1' }]
  assert.deepEqual(movableWorkspaces(ws, 'd1').map(w => w.id), ['a'])
  assert.deepEqual(workspacesIn(ws, 'd1').map(w => w.id), ['b'])
  assert.deepEqual([lifecycleState(deps[0], 0).rename, lifecycleState(deps[0], 0).archive], [false, false])
  assert.equal(lifecycleState(deps[1], 1).archive, false)
  assert.match(lifecycleState(deps[1], 1).why, /Move every workspace out/)
  assert.deepEqual([lifecycleState(deps[1], 0).rename, lifecycleState(deps[1], 0).archive], [true, true])
  assert.equal(count(1, 'workspace'), '1 workspace')
  assert.equal(count(2, 'admin'), '2 admins')
})

test('render: detail sections in order, default danger zone, no preview crash, dialog fields', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-departments-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { DepartmentDetail, NewDepartmentDialog } from ${P('pages', 'account', 'Departments.jsx')}
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const deps = ${JSON.stringify(deps)}
const wss = [{ id: 'w0', name: 'Core', department_id: 'd0', department_name: 'Default', department_version: 1, members: 2 },
  { id: 'w1', name: 'Ledger', department_id: 'd1', department_name: 'Finance', department_version: 1, members: 3 }]
const props = (d, extra = {}) => ({ department: d, workspaces: wss, departments: deps, adminCount: 1, active: deps, busy: false, run: () => {}, setNotice: () => {}, refresh: () => {}, ...extra })
const out = {}
out.finance = R(<DepartmentDetail {...props(deps[1])} />)
out.fin0 = R(<DepartmentDetail {...props({ ...deps[1], workspaces: 0 }, { workspaces: [wss[0]] })} />)
out.def = R(<DepartmentDetail {...props(deps[0], { adminCount: null })} />)
out.dialog = R(<NewDepartmentDialog departments={deps} onClose={() => {}} onDone={() => {}} />)
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.sessionStorage = global.localStorage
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

    const order = ['department-overview', 'department-workspaces', 'department-admins', 'department-governance', 'department-danger']
    const at = order.map(id => h.finance.indexOf(`data-testid="${id}"`))
    assert.ok(at.every(i => i >= 0) && [...at].sort((a, b) => a - b).join() === at.join(), 'sections in order: ' + at)
    assert.ok(h.finance.includes('data-testid="delegations-d1"') && h.finance.includes('data-testid="department-monitor-d1"'), 'existing test ids kept')
    assert.ok(text(h.finance).includes('1 workspace') && text(h.finance).includes('1 administrator'))
    // ownership: no pending move renders no preview block (the undefined === undefined crash guard) and disables the buttons
    assert.ok(!h.finance.includes('Effective settings before and after'))
    assert.ok(h.finance.includes('aria-label="Workspace to move here"') && text(h.finance).includes('Core (now in Default)'))
    assert.ok(/<button[^>]*disabled=""[^>]*>Preview policy changes/.test(h.finance) && /<button[^>]*disabled=""[^>]*>Save ownership/.test(h.finance))
    assert.ok(text(h.finance).includes('New workspace in this department') && h.finance.includes('aria-label="Workspace name"'))
    // a department that still holds a workspace cannot be archived; an empty one can
    assert.ok(/<button[^>]*disabled=""[^>]*>Archive/.test(h.finance) && text(h.finance).includes('Move every workspace out'))
    assert.ok(/<button[^>]*class="[^"]*"[^>]*>Archive/.test(h.fin0) && !/<button[^>]*disabled=""[^>]*>Archive/.test(h.fin0))
    // the default department: no rename, no archive
    assert.ok(!/>Archive</.test(h.def) && !h.def.includes('id="rename-department"') && text(h.def).includes('cannot be renamed or archived'))
    assert.ok(text(h.def).includes('default') && text(h.def).includes('administrators: see below'))
    // the dialog: name with helper and length hint, administrator dropdown, optional first workspace
    const d = text(h.dialog)
    assert.ok(h.dialog.includes('data-testid="new-department-dialog"') && h.dialog.includes('aria-label="New department name"'))
    assert.ok(d.includes('0/128') && d.includes('First administrator') && d.includes('Create a first workspace now'))
    assert.ok(h.dialog.includes('id="new-department-admin"') && h.dialog.includes('<select'))
    assert.ok(!h.dialog.includes('First workspace name'), 'the workspace name appears only once the box is ticked')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
