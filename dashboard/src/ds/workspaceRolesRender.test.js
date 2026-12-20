// Render test of the Members tab parts (access plan, phase B): the role dropdown with the cap reason, the last-admin
// lock, a group row read-only, and the danger zone of the workspace delete (archived only, never the default one).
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

test('Members parts: role select with cap reason, last admin lock, group row, danger zone', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-wsroles-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { RoleCell, DangerZone } from ${P('pages', 'workspace', 'panels.jsx')}
const opts = (a, o) => [{ role: 'admin', allowed: a, ...(a ? {} : { reason: 'above_org_role' }) }, { role: 'operator', allowed: o, ...(o ? {} : { reason: 'above_org_role' }) }, { role: 'viewer', allowed: true }]
const noop = () => {}
const capped = { principal_id: 'bob', ws_role: 'operator', org_role: 'operator', cap: 'operator', options: opts(false, true), via: null, locked: null }
const stored = { principal_id: 'cy', ws_role: 'admin', capped: true, effective_role: 'viewer', org_role: 'viewer', cap: 'viewer', options: opts(false, false), via: null }
const last = { principal_id: 'al', ws_role: 'admin', options: opts(true, true), locked: 'last_workspace_admin', via: null }
const group = { principal_id: 'dee', ws_role: 'user', via: 'grp_x' }
console.log('@@' + JSON.stringify({
  capped: renderToString(<RoleCell m={capped} canManage onRole={noop} />),
  stored: renderToString(<RoleCell m={stored} canManage onRole={noop} />),
  last: renderToString(<RoleCell m={last} canManage onRole={noop} />),
  group: renderToString(<RoleCell m={group} canManage onRole={noop} />),
  viewerOnly: renderToString(<RoleCell m={capped} canManage={false} onRole={noop} />),
  active: renderToString(<DangerZone workspace={{ id: 'ws_a', name: 'A', status: 'active' }} onDelete={noop} />),
  archived: renderToString(<DangerZone workspace={{ id: 'ws_a', name: 'A', status: 'archived' }} onDelete={noop} />),
  def: renderToString(<DangerZone workspace={{ id: 'ws_default', name: 'Default', status: 'archived' }} onDelete={noop} />),
  none: renderToString(<DangerZone workspace={null} onDelete={noop} />),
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
    // a fixed-set dropdown of the three roles; the cap disables admin with its reason written under the control
    assert.ok(/<select[^>]*data-testid="role-bob"/.test(h.capped) && h.capped.includes('>admin<') && h.capped.includes('>operator<') && h.capped.includes('>viewer<'))
    assert.ok(/<option value="admin" disabled=""/.test(h.capped) && !/<option value="operator" disabled=""/.test(h.capped))
    assert.ok(h.capped.includes('data-testid="cap-reason"') && h.capped.includes('at most operator'))
    // a stored role above the cap says so
    assert.ok(h.stored.includes('data-testid="capped-note"') && h.stored.includes('Stored admin, in effect viewer'))
    // the last workspace admin: the select is disabled and the reason is shown
    assert.match(h.last, /<select[^>]*disabled=""/); assert.ok(h.last.includes('data-testid="last-admin-reason"') && h.last.includes('last workspace admin'))
    assert.ok(!/<select[^>]*disabled=""/.test(h.capped))
    // a group row, and a caller who cannot manage, see text
    assert.ok(!h.group.includes('<select') && h.group.includes('operator'))
    assert.ok(!h.viewerOnly.includes('<select'))
    // danger zone: shown, disabled with the reason until archived; enabled when archived; never for the default workspace
    assert.ok(/data-testid="delete-workspace"[^>]*disabled=""|disabled=""[^>]*data-testid="delete-workspace"/.test(h.active) && h.active.includes('Archive the workspace first'))
    assert.ok(!/disabled=""[^>]*data-testid="delete-workspace"|data-testid="delete-workspace"[^>]*disabled=""/.test(h.archived) && !h.archived.includes('data-testid="delete-reason"'))
    assert.ok(h.def.includes('can never be deleted') && /disabled=""/.test(h.def))
    assert.equal(h.none, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
