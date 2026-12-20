// The drawn parts of the tree's navigation and the workspace Setup tab (react-dom/server over an esbuild bundle, like orgTreeRender.test.js):
// kind icons, row figures, the + Add menu closed, the Setup steps with done / not done and their counts, and the client list states.
// NOT a browser test: opening the menu and moving focus are the manual checks listed in docs/accessibility.md.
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

test('render: kind icons, row figures, the add menu, the Setup steps', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgnav-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { AddMenu, KindIcon, RowFigures } from ${P('components', 'ds', 'OrgTreeNavParts.jsx')}
import SetupPanel from ${P('components', 'ds', 'OrgTreeSetup.jsx')}
const R = el => renderToStaticMarkup(<MemoryRouter>{el}</MemoryRouter>)
const data = { done: 1, total: 4, can_edit: true, steps: [
  { key: 'clients', label: 'Clients', noun: 'client', count: 2, done: true, help: 'Connect clients.' },
  { key: 'applications', label: 'Applications', noun: 'application', count: 0, done: false, help: 'Register apps.' },
  { key: 'agents', label: 'Agents', noun: 'agent', count: 1, done: false, help: 'Agents.' },
  { key: 'projects', label: 'Projects', noun: 'project', count: 0, done: false, help: 'Projects.' }] }
const out = {
  icon: R(<KindIcon kind="client" />),
  figures: R(<RowFigures node={{ kind: 'workspace', badges: { runs_24h: 5, spend_usd: 12.5, issues: 1 } }} />),
  none: R(<RowFigures node={{ kind: 'client', badges: {} }} />),
  menu: R(<AddMenu items={[{ kind: 'department', label: 'Department', to: '/account/departments', tab: '' }]} onTab={() => {}} />),
  noMenu: R(<AddMenu items={[]} onTab={() => {}} />),
  setup: R(<SetupPanel data={data} node={{ id: 'f1', name: 'Fin One' }} step="" onStep={() => {}} />),
  empty: R(<SetupPanel data={{ steps: [] }} node={{ id: 'f1', name: 'Fin One' }} step="" onStep={() => {}} />),
}
console.log('@@' + JSON.stringify(out))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.sessionStorage = global.localStorage
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, localStorage: global.localStorage }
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

    assert.ok(h.icon.includes('aria-hidden="true"') && h.icon.includes('stroke="currentColor"'), 'an icon is decoration drawn in the text colour')
    assert.ok(!/#[0-9a-f]{3,6}/i.test(h.icon), 'no hard-coded colour')
    assert.equal(text(h.figures), '5 runs 24h $12.50 1 open')
    assert.equal(h.none, '')
    assert.ok(h.menu.includes('aria-haspopup="menu"') && h.menu.includes('aria-expanded="false"') && !h.menu.includes('role="menu"'), 'the menu is closed until opened')
    assert.equal(h.noMenu, '', 'no valid child, no button')

    assert.ok(h.setup.includes('aria-label="Workspace setup steps"'))
    const t = text(h.setup)
    assert.ok(t.includes('1 of 4 steps done in Fin One'))
    for (const k of ['clients', 'applications', 'agents', 'projects']) assert.ok(h.setup.includes(`data-testid="setup-step-${k}"`), k)
    assert.ok(h.setup.includes('data-testid="setup-step-clients"') && /setup-step-clients"[^>]*data-done="true"/.test(h.setup))
    assert.ok(/setup-step-applications"[^>]*data-done="false"/.test(h.setup))
    assert.ok(t.includes('2 clients') && t.includes('0 applications') && t.includes('1 agent') && t.includes('Done') && t.includes('Not done'))
    assert.ok(h.setup.includes('id="setup-body-applications"') && !h.setup.includes('id="setup-body-clients"'), 'the first unfinished step is open')
    assert.ok(text(h.empty).includes('nothing to set up'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
