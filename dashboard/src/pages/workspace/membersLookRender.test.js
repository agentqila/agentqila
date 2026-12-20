// The Members page look: compact role cell (fixed select, one chip per note, sentence in the title), the limit said once above the table,
// chips for kind and via, a quiet Remove, primary and secondary buttons, a roomy table. Behaviour (endpoints, roles, guards) is unchanged.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const rd = (...p) => readFileSync(join(DASH, 'src', ...p), 'utf8')

test('role cell: compact, chips with the sentence in the title, read-only as a chip', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-mem-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { RoleCell, MembersPanel } from ${P('pages', 'workspace', 'panels.jsx')}
const opts = (a, o) => [{ role: 'admin', allowed: a, ...(a ? {} : { reason: 'above_org_role' }) }, { role: 'operator', allowed: o, ...(o ? {} : { reason: 'above_org_role' }) }, { role: 'viewer', allowed: true }]
const noop = () => {}
const capped = { principal_id: 'cy', ws_role: 'admin', capped: true, effective_role: 'viewer', org_role: 'viewer', cap: 'viewer', options: opts(false, false), via: null }
const plain = { principal_id: 'bob', ws_role: 'operator', org_role: 'operator', cap: 'operator', options: opts(false, true), via: null, locked: null }
const last = { principal_id: 'al', ws_role: 'admin', options: opts(true, true), locked: 'last_workspace_admin', via: null }
const grp = { principal_id: 'dee', ws_role: 'user', via: 'grp_x' }
console.log('@@' + JSON.stringify({
  capped: renderToString(<RoleCell m={capped} canManage onRole={noop} />),
  plain: renderToString(<RoleCell m={plain} canManage onRole={noop} />),
  last: renderToString(<RoleCell m={last} canManage onRole={noop} />),
  grp: renderToString(<RoleCell m={grp} canManage onRole={noop} />),
  ro: renderToString(<RoleCell m={plain} canManage={false} onRole={noop} />),
  panel: renderToString(<MemoryRouter><MembersPanel ws="ws_a" canManage principals={[]} workspace={null} me="al" /></MemoryRouter>),
  panelRo: renderToString(<MemoryRouter><MembersPanel ws="ws_a" canManage={false} principals={[]} workspace={null} me="al" /></MemoryRouter>),
}))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    // one fixed-width select; the per-row limit sentence is hidden text, not a visible second line
    assert.ok(/<select[^>]*class="cc-role-select[^"]*"[^>]*data-testid="role-bob"/.test(h.plain) || /class="cc-role-select[^"]*"[^>]*data-testid="role-bob"|data-testid="role-bob"[^>]*class="cc-role-select/.test(h.plain))
    assert.ok(h.plain.includes('<span class="sr-only" data-testid="cap-reason">') && h.plain.includes('at most operator'))
    assert.ok(!h.plain.includes('capped-note') && !h.plain.includes('last-admin-reason'))
    // a stored role above the cap: a small chip, the sentence in its title
    assert.match(h.capped, /<span class="cc-chip warn" data-testid="capped-note" title="Stored admin, in effect viewer: the organization role caps it">capped to viewer<\/span>/)
    // the last admin: the select is disabled, one chip, the reason in its title
    assert.match(h.last, /<select[^>]*disabled=""/)
    assert.ok(h.last.includes('data-testid="last-admin-reason"') && />last admin</.test(h.last) && /title="[^"]*last workspace admin/.test(h.last))
    // read-only and group rows: a chip with the role, no select
    assert.ok(!h.ro.includes('<select') && h.ro.includes('class="cc-chip"') && h.ro.includes('>operator<'))
    assert.ok(!h.grp.includes('<select') && h.grp.includes('title="Held through a group"'))
    // the panel: the limit said once, the roomy table, primary and secondary buttons for who may manage, none for who may not
    assert.ok(h.panel.includes('data-testid="members-role-legend"') && (h.panel.match(/members-role-legend/g) || []).length === 1)
    assert.ok(h.panel.includes('cc-dt') && h.panel.includes('class="cc-btn" data-testid="transfer-ownership"') && h.panel.includes('class="cc-btn primary" data-testid="add-member"'))
    assert.ok(!h.panelRo.includes('transfer-ownership') && !h.panelRo.includes('add-member'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('the people cell, the chips and the quiet Remove are in the columns; behaviour calls are the same', () => {
  const s = rd('pages', 'workspace', 'panels.jsx')
  assert.ok(s.includes('className="cc-avatar"') && s.includes('className="cc-person-name"') && s.includes('className="cc-id"'), 'avatar initial, sans name, mono id only')
  assert.ok(s.includes("wsApi.setMember(ws, m.principal_id, role)") && s.includes('wsApi.removeMember(ws, removing.principal_id)') && s.includes('accountApi.transferOwnership(ws, v.to_principal)'))
  assert.ok(s.includes('className="cc-remove"') && s.includes('disabled={r.disabled} title={r.reason || undefined}'), 'Remove keeps its disabled state and reason')
  assert.ok(s.includes('if (m.via) return null'), 'a group-held row still has no Remove')
})

test('styles: sans text, 44px rows, sticky header, 160px role select, chips and buttons use tokens only', () => {
  const css = rd('styles', 'globals.css')
  // the members/table block only: the pre-login screens and boot colours after it legitimately define literal colours
  const from = css.indexOf('.cc-dt { font-family')
  const preLogin = css.indexOf('/* Pre-login screens', from)
  const tail = css.slice(from, preLogin > from ? preLogin : undefined)
  assert.match(tail, /\.cc-dt \.enterprise-table td \{[^}]*font-family: var\(--cc-sans\)[^}]*height: 44px/)
  assert.match(tail, /\.cc-dt \.enterprise-table th \{ position: sticky; top: 0;/)
  assert.match(tail, /\.cc-role-select \{ width: 160px;/)
  assert.ok(!/#[0-9a-fA-F]{3,8}\b|rgba?\(/.test(tail), 'no colour literals')
  assert.ok(!/font-size: (9|10|11)px/.test(tail))
  const dt = rd('components', 'ds', 'DataTable.jsx')
  assert.ok(dt.includes("roomy = false") && dt.includes('Personal saved views') && dt.includes('Export this page (CSV)') && dt.includes('Copy view link'), 'the table keeps its features')
})
