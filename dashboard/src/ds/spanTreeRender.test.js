// Server-rendered states of the span tree (Traces) and the breadcrumb + children of the span page.
// Same esbuild render as adminHomeRender.test.js.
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

test('render: the tree rows (indent, kind icon and word, chevron, count), the breadcrumb and the children list', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-spantree-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { SpanTreeView } from ${P('components', 'ds', 'SpanTree.jsx')}
import { SpanBreadcrumb, SpanChildren } from ${P('components', 'ds', 'SpanTrail.jsx')}
import { breadcrumb, flattenVisible, fromList, withChildren } from ${P('ds', 'spanTree.js')}
const kid = (id, kind, name, n = 0, extra = {}) => ({ span_id: id, parent_id: 'c1', kind, name, child_count: n, children_loaded: false, has_more: false, children: [], extra: {}, ...extra })
let st = fromList([{ span_id: 'c1', kind: 'conversation', name: 'my conversation', child_count: 2 }, { span_id: 'c2', name: 'lone' }])
st = withChildren(st, { span_id: 'c1', kind: 'conversation', name: 'my conversation', child_count: 2, children_loaded: true, has_more: true,
  children: [kid('r1', 'run', 'the run', 3), kid('t1', 'tool', 'Read')] })
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const view = (expanded, selectedId) => { const f = flattenVisible(st, new Set(expanded)); return R(<SpanTreeView rows={f.rows} truncated={f.truncated} selectedId={selectedId} onSelect={noop} onToggle={noop} onKey={noop} onMore={noop} />) }
const out = {
  closed: view([]),
  open: view(['c1'], 'r1'),
  empty: R(<SpanTreeView rows={[]} truncated={false} onSelect={noop} onToggle={noop} onKey={noop} />),
  crumbs: R(<SpanBreadcrumb crumbs={breadcrumb({ span_id: 't', kind: 'tool', name: 'Read', path: [{ span_id: 'c', kind: 'conversation', name: 'conv' }, { span_id: 'r', kind: 'run', name: 'the run' }, { span_id: 'a', kind: 'agent', name: 'main' }] })} />),
  noCrumbs: R(<SpanBreadcrumb crumbs={[]} />),
  kids: R(<SpanChildren node={{ child_count: 5, has_more: true, children: [kid('r1', 'run', 'the run', 3), kid('t1', 'tool', 'Read')] }} />),
  noKids: R(<SpanChildren node={{ child_count: 0, has_more: false, children: [] }} />),
}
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
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm[/]cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split(String.fromCharCode(10)).find(l => l.startsWith('@@')).slice(2))
    // closed: the first level only, a chevron on the row that has children, kind as icon and word, the child count
    assert.match(h.closed, /data-testid="span-tree"/); assert.match(h.closed, /role="tree"/)
    assert.match(h.closed, /data-testid="span-row-c1"/); assert.match(h.closed, /data-testid="span-row-c2"/); assert.doesNotMatch(h.closed, /span-row-r1/)
    assert.match(h.closed, /aria-expanded="false"/); assert.match(h.closed, /Conversation/); assert.match(h.closed, /title="2 child spans"/)
    assert.equal((h.closed.match(/span-toggle-/g) || []).length, 1, 'a leaf has no chevron')
    // open: children indented one level deeper, the selected row marked, the "more" line
    assert.match(h.open, /data-testid="span-row-r1"[^>]*data-depth="1"/); assert.match(h.open, /aria-expanded="true"/)
    assert.match(h.open, /aria-selected="true"/); assert.match(h.open, /padding-left:20px/); assert.match(h.open, /padding-left:4px/)
    assert.match(h.open, /Run/); assert.match(h.open, /Tool/); assert.match(h.open, /data-testid="span-more-c1"/)
    assert.match(h.empty, /No spans/)
    // the breadcrumb: root first, each ancestor a link to its span, the span itself current and not a link
    assert.match(h.crumbs, /data-testid="span-breadcrumb"/); assert.match(h.crumbs, /href="\/span\/c"/); assert.match(h.crumbs, /href="\/span\/a"/)
    assert.match(h.crumbs, /aria-current="page"/); assert.doesNotMatch(h.crumbs, /href="\/span\/t"/)
    assert.ok(h.crumbs.indexOf('Conversation') < h.crumbs.indexOf('Run') && h.crumbs.indexOf('Run') < h.crumbs.indexOf('Agent') && h.crumbs.indexOf('Agent') < h.crumbs.indexOf('Tool'))
    assert.equal(h.noCrumbs, '')
    // children list
    assert.match(h.kids, />Children</); assert.match(h.kids, /href="\/span\/r1"/); assert.match(h.kids, /Showing the first 2 of 5 children/)
    assert.match(h.noKids, /No child spans/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
