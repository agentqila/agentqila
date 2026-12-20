// The Context catalog page: one tab row (Actions, What my agents use, Policy, Catalog explorer), the open tab kept in ?tab=.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('the tab row lists the wireframe tabs in order and ?tab= picks the open one', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-browse-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import BrowseHome from ${P('pages', 'explorer', 'BrowseHome.jsx')}
const R = (url) => renderToString(<MemoryRouter initialEntries={[url]}><BrowseHome base="/context-catalog" /></MemoryRouter>)
console.log('@@' + JSON.stringify({ bare: R('/context-catalog'), agents: R('/context-catalog?tab=agents-use'), policy: R('/context-catalog?tab=policy') }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')] })
    writeFileSync(join(dir, 'run.cjs'), `global.window = { location: { pathname: '/', search: '' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    for (const page of [h.bare, h.agents, h.policy]) {
      const order = ['pagetab-actions', 'pagetab-agents-use', 'pagetab-policy', 'pagetab-explorer'].map((t) => page.indexOf(`data-testid="${t}"`))
      assert.ok(order.every((i) => i > 0) && order.every((v, i) => !i || v > order[i - 1]), 'tabs in wireframe order')
    }
    assert.ok(h.bare.includes('data-testid="pagetab-body-actions"'), 'opens on Actions')
    assert.ok(h.agents.includes('data-testid="pagetab-body-agents-use"') && h.agents.includes('data-testid="agents-use"'))
    assert.ok(h.policy.includes('data-testid="pagetab-body-policy"') && h.policy.includes('data-testid="catalog-policy"'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
