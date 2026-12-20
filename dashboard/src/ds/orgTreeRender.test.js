// The Organization page's drawn parts (react-dom/server over an esbuild bundle, like departmentsRender.test.js): the accessible tree
// attributes (level, expanded, selected, setsize, posinset, one tab stop), 1,000 rows virtualized to a small DOM, the load-more and
// loading rows, status that never relies on colour alone, and the Overview panel. NOT a browser test: focus movement is the pure
// treeKey map (orgTree.test.js) and the manual checks listed in docs/accessibility.md.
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

test('render: tree attributes, windowed 1,000 rows, load-more and loading rows, status words, overview', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgtree-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import TreeView from ${P('components', 'ds', 'TreeView.jsx')}
import { OverviewPanel, StatusChip, StatusDots, Skeleton } from ${P('components', 'ds', 'OrgTreePanels.jsx')}
import { emptyState, mergeNodes, rowsOf } from ${P('ds', 'orgTree.js')}
const R = el => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
const n = (id, parent, depth, pos, set, x = {}) => ({ id, name: id, kind: depth === 0 ? 'org' : depth === 1 ? 'department' : 'workspace', parent_id: parent, depth, has_children: !!x.kids, posinset: pos, setsize: set, selectable: true, ...x })
let s = mergeNodes(emptyState(), [n('org', null, 0, 1, 1, { kids: true }), n('fin', 'org', 1, 1, 2, { kids: true }), n('ops', 'org', 1, 2, 2, { kids: true })], { org: { total: 2, next: null } })
s = mergeNodes(s, [n('f1', 'fin', 2, 1, 120), n('f2', 'fin', 2, 2, 120)], { fin: { total: 120, next: '2' } })
const small = rowsOf(s, { expanded: new Set(['org', 'fin']), loading: new Set() })
const big = []
for (let i = 0; i < 1000; i++) big.push({ id: 'w' + i, name: 'Space ' + i, depth: 1, hasChildren: false, posinset: i + 1, setsize: 1000 })
const status = { budget: { level: 'bad', word: 'Budget: over limit', rule: 'r' }, compliance: { level: 'none', word: 'Compliance: not enabled' }, incidents: { level: 'ok', word: 'Incidents: none open' } }
const out = {
  small: R(<TreeView rows={small} selectedId="fin" onToggle={() => {}} onOpen={() => {}} label="Organization tree" testid="org-tree" />),
  busy: R(<TreeView rows={rowsOf(s, { expanded: new Set(['org', 'ops']), loading: new Set(['ops']) })} selectedId="org" label="t" />),
  big: R(<TreeView rows={big} selectedId="w0" label="Big" testid="big" virtualize={480} />),
  bigPlain: R(<TreeView rows={big.slice(0, 150)} selectedId="w0" label="Small" testid="plain" virtualize={480} />),
  dots: R(<StatusDots status={status} />),
  chip: R(<StatusChip status={status.budget} testid="c" />),
  skeleton: R(<Skeleton rows={3} label="Loading" />),
  overview: R(<OverviewPanel data={{ counts: { workspaces: 2, people: 5, issues: 1 }, status, facts: [{ label: 'Departments', value: 3 }],
    children: [{ id: 'fin', kind: 'department', name: 'Finance', selectable: true, badges: { workspaces: 2, people: 5, issues: 1 }, status }, { id: 'p', kind: 'department', name: 'Path', selectable: false }],
    children_total: 9, links: [{ label: 'Open the full page', to: '/account/departments' }] }} onSelect={() => {}} />),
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
    const count = (html, re) => (html.match(re) || []).length
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()

    // the ARIA treeview attributes
    assert.ok(h.small.includes('role="tree"') && h.small.includes('aria-label="Organization tree"'))
    assert.equal(count(h.small, /role="treeitem"/g), 6, 'org, fin, f1, f2, load more, ops')
    assert.ok(h.small.includes('aria-level="1"') && h.small.includes('aria-level="3"'))
    assert.ok(/data-testid="tree-fin"[^>]*>/.test(h.small) && /aria-selected="true"[^>]*data-testid="tree-fin"|data-testid="tree-fin"[^>]*aria-selected="true"/.test(h.small), 'the open node is aria-selected')
    assert.ok(/aria-expanded="true"/.test(h.small))
    assert.ok(h.small.includes('aria-setsize="120"') && h.small.includes('aria-posinset="2"'), 'true place among siblings')
    assert.equal(count(h.small, /tabindex="0"/g), 1, 'one tab stop')
    assert.ok(text(h.small).includes('Load more (118 more)'), 'a partly loaded parent offers the next page')
    assert.ok(h.busy.includes('aria-busy="true"') && text(h.busy).includes('Loading…'), 'a loading row while children load')

    // large lists: only a window is mounted, the true size is still announced
    const mounted = count(h.big, /role="treeitem"/g)
    assert.ok(mounted < 250 && mounted > 10, `1,000 workspaces mount ${mounted} rows`)
    assert.ok(h.big.includes('aria-setsize="1000"'))
    assert.ok(h.big.includes('aria-hidden="true"'), 'a spacer keeps the scroll height')
    assert.equal(count(h.bigPlain, /role="treeitem"/g), 150, 'a list of 200 rows or fewer is not windowed')

    // status never relies on colour alone
    assert.ok(h.dots.includes('aria-label="Budget: over limit"') && h.dots.includes('role="img"'))
    assert.ok(!h.dots.includes('Compliance: not enabled'), 'a status of "none" draws no dot')
    assert.ok(text(h.chip).includes('Budget: over limit'), 'the chip prints the word with the mark')
    assert.ok(h.skeleton.includes('role="status"') && h.skeleton.includes('aria-busy="true"'))

    // overview
    const o = text(h.overview)
    for (const w of ['Workspaces', 'People (seats)', 'Open incidents', 'Departments', 'Finance', 'Budget: over limit', 'Open the full page']) assert.ok(o.includes(w), w)
    assert.ok(h.overview.includes('data-testid="org-count-people"'))
    assert.ok(/button[^>]*>Finance</.test(h.overview) && !/button[^>]*>Path</.test(h.overview), 'a path-only child is text, not a button')
    assert.ok(o.includes('7 more'), '9 total, 2 shown')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
