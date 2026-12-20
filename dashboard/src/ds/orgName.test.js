// The organization's own name: the label rule, the form's validation (the same rule as Rust org_name_check), the breadcrumb, the
// level switcher's org segment, and the drawn tree root, name editor and agent Overview (react-dom/server over an esbuild bundle).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { ORG_DEFAULT_LABEL, orgLabel, orgNameProblem, orgNamed, badgeLine } from './orgTree.js'
import { crumbs, rollupLabel } from './viewLevel.js'
import { breadcrumbs, orgCrumb } from '../shell.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('the label: the name when chosen, "Your organization" for the seed placeholder or nothing', () => {
  assert.equal(orgLabel('Acme Corp'), 'Acme Corp')
  assert.equal(orgLabel('  Acme  '), 'Acme')
  for (const v of ['Organization', '', '   ', null, undefined]) assert.equal(orgLabel(v), ORG_DEFAULT_LABEL, String(v))
  assert.equal(ORG_DEFAULT_LABEL, 'Your organization')
  assert.equal(orgNamed('Acme'), true)
  assert.equal(orgNamed('Organization'), false)
})

test('validation mirrors the server: trimmed, 1 to 80 characters, no control characters', () => {
  assert.equal(orgNameProblem('Acme'), '')
  assert.equal(orgNameProblem('  Acme  '), '')
  assert.match(orgNameProblem(''), /name/)
  assert.match(orgNameProblem('   '), /name/)
  assert.equal(orgNameProblem('x'.repeat(80)), '')
  assert.match(orgNameProblem('x'.repeat(81)), /80/)
  assert.match(orgNameProblem('a\nb'), /control/)
  assert.match(orgNameProblem('a\u0000b'), /control/)
  assert.equal(orgNameProblem('Société 東京'), '')
})

test('the breadcrumb says ORGANIZATION <name> once there is a name, the bare word before; the {label, to} shape is kept', () => {
  assert.deepEqual(orgCrumb('Acme'), { label: 'ORGANIZATION Acme', to: '/account' })
  assert.deepEqual(orgCrumb('Organization'), { label: 'Organization', to: '/account' })
  assert.deepEqual(orgCrumb(''), { label: 'Organization', to: '/account' })
  const ws = { workspaceName: 'Fin', shared: true, departmentName: 'Treasury' }
  assert.deepEqual(breadcrumbs('/w/ws_fin/runs', null, { ...ws, organizationName: 'Acme' }).slice(0, 2), [{ label: 'ORGANIZATION Acme', to: '/account' }, { label: 'Treasury', to: '/account/departments' }])
  assert.equal(breadcrumbs('/w/ws_fin/runs', null, ws)[0].label, 'Organization', 'no name: as before')
  assert.deepEqual(breadcrumbs('/account/catalogs', null, { organizationName: 'Acme' }).map(c => c.label), ['ORGANIZATION Acme', 'Catalog settings'])
  assert.deepEqual(breadcrumbs('/account/organization', null, { organizationName: 'Acme' }).map(c => c.label), ['ORGANIZATION Acme', 'Tree'], 'the page is not called Organization again')
})

test('the level switcher labels the organization segment with its name', () => {
  const o = { levels: ['org', 'department', 'workspace'], workspaces: [{ id: 'a' }, { id: 'b' }], departments: [] }
  assert.equal(crumbs(o, 'org', 'Acme')[0].label, 'Acme')
  assert.equal(crumbs(o, 'org', 'Organization')[0].label, 'Organization')
  assert.equal(crumbs(o, 'org')[0].label, 'Organization')
  assert.equal(crumbs(o, 'org', 'Acme')[1].label, 'Department')
  assert.equal(rollupLabel(o, 'org', '', 'Acme'), 'Acme: 2 workspaces')
  assert.equal(rollupLabel(o, 'org'), 'Organization: 2 workspaces')
})

test('agent and group rows get a short count line', () => {
  assert.equal(badgeLine({ kind: 'agent', badges: { runs: 4, cost_usd: 1.24 } }), '4 runs · $1.24')
  assert.equal(badgeLine({ kind: 'group', badges: { count: 7 } }), '7')
})

test('render: tree root shows the name with an ORG badge, the name prompt, the editor, the agent overview', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgname-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import TreeView from ${P('components', 'ds', 'TreeView.jsx')}
import { KindMark } from ${P('components', 'ds', 'OrgTreePanels.jsx')}
import { LeafPanel, OrgNameEditor } from ${P('components', 'ds', 'OrgTreeLeaf.jsx')}
import { emptyState, mergeNodes, rowsOf } from ${P('ds', 'orgTree.js')}
const R = el => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
const n = (id, name, kind, parent, depth, x = {}) => ({ id, name, kind, parent_id: parent, depth, has_children: !!x.kids, posinset: 1, setsize: 1, selectable: true, ...x })
let s = mergeNodes(emptyState(), [n('org', 'Acme Corp', 'org', null, 0, { kids: true }), n('fin', 'Finance', 'department', 'org', 1, { kids: true }), n('grp:f1:agents', 'Agents', 'group', 'fin', 2, { kids: true, selectable: false }), n('agent:f1:new', 'new-agent', 'agent', 'grp:f1:agents', 3, { chip: 'New' })], {})
const rows = rowsOf(s, { expanded: new Set(['org', 'fin', 'grp:f1:agents']) }).map(r => ({ ...r, icon: <KindMark kind={r.kind} />, chip: r.node && r.node.chip }))
const leaf = { leaf: true, kind: 'agent', new: true, status: { activity: { level: 'ok', word: 'Active: seen in the last 7 days' }, incidents: { level: 'bad', word: 'Incidents: critical open', rule: 'a critical incident is open' } },
  facts: [{ label: 'Runs (7 days)', value: 4 }, { label: 'Open incidents', value: 2 }, { label: 'Guard blocks (7 days)', value: 3 }, { label: 'Cost (7 days)', value: 1.239 }, { label: 'First seen', value: '2026-11-23T10:00:00Z' }, { label: 'Last seen', value: '2026-11-23T10:01:00Z' }, { label: 'Model', value: 'm1' }, { label: 'Registered', value: false }],
  tools: [{ name: 'bash', here: 'not_overridable', editable: false, source: { level: 'workspace', node_id: 'f1', name: 'Fin One' }, why: 'Set in the workspace agent registry.' }],
  pending_approvals: null,
  links: [{ label: 'Open Agents', to: '/w/f1/agents' }, { label: 'Open incidents', to: '/w/f1/incidents' }, { label: 'Open Guard', to: '/w/f1/guard' }, { label: 'Open Approvals', to: '/w/f1/guard/approvals' }] }
const out = {
  tree: R(<TreeView rows={rows} selectedId="org" label="Organization tree" testid="t" />),
  prompt: R(<OrgNameEditor name="Your organization" named={false} onSaved={() => {}} />),
  rename: R(<OrgNameEditor name="Acme Corp" named onSaved={() => {}} />),
  leaf: R(<LeafPanel data={leaf} />),
  leafCounted: R(<LeafPanel data={{ ...leaf, pending_approvals: 5 }} />),
  leafNoTools: R(<LeafPanel data={{ ...leaf, tools: [], new: false }} />),
}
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

    // the root node is the organization's name with a small ORG mark, not the generic word
    assert.ok(text(h.tree).includes('Acme Corp') && text(h.tree).includes('ORG'))
    assert.ok(!/>Organization</.test(h.tree), 'the bare word is not a row name')
    assert.ok(text(h.tree).includes('new-agent') && text(h.tree).includes('New'), 'a new agent carries the New chip')
    assert.ok(h.tree.includes('aria-level="4"'), 'org > department > group > agent')
    // the name prompt and the editor
    assert.ok(h.prompt.includes('data-testid="org-name-prompt"') && text(h.prompt).includes('Name your organization') && text(h.prompt).includes('Name it'))
    assert.ok(h.rename.includes('data-testid="org-rename"') && text(h.rename).includes('Rename') && !h.rename.includes('org-name-prompt'))
    // an agent's overview: figures, activity in words, the New note, read-only tools with their source, links to existing pages
    const l = text(h.leaf)
    for (const w of ['Active: seen in the last 7 days', 'New: first seen in the last 24 hours', 'Runs (7 days)', '$1.24', 'bash', 'Not overridable here (Fin One)', 'Open Agents', 'No, found from its runs']) assert.ok(l.includes(w), w)
    // per-agent incident dot, guard blocks and approvals, each with its link to an existing page; an unknown approvals count says so
    for (const w of ['Incidents: critical open', 'Open incidents', 'Guard blocks (7 days)', 'Approvals pending', 'See Approvals', 'Open Guard', 'Open Approvals']) assert.ok(l.includes(w), w)
    assert.ok(h.leaf.includes('href="/w/f1/incidents"') && h.leaf.includes('href="/w/f1/guard"') && h.leaf.includes('href="/w/f1/guard/approvals"'))
    assert.ok(h.leaf.includes('org-leaf-approvals-note') && !h.leafCounted.includes('org-leaf-approvals-note') && text(h.leafCounted).includes('Approvals pending 5'))
    assert.ok(h.leaf.includes('href="/w/f1/agents"') && !h.leaf.includes('<select') && !h.leaf.includes('<input'))
    assert.ok(h.leafNoTools.includes('org-leaf-no-tools') && !h.leafNoTools.includes('org-leaf-new'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
