// Accessibility foundation: render tests (react-dom/server over an esbuild bundle, like hubMount.test.js) for the dialog frame,
// InfoTip, the shell (skip link, landmarks, responsive nav), plus the stylesheet's tokens, a computed contrast check of the
// token pairs, a tiny-text guard on the shared components and the audit ratchet. NOT a browser test: focus movement, zoom and
// screen-reader output are listed in docs/accessibility.md as manual checks.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const ROOT = join(DASH, '..')
const require = createRequire(join(DASH, 'package.json'))
const fwd = (...p) => join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/')
const css = readFileSync(join(DASH, 'src', 'styles', 'globals.css'), 'utf8')

let html
async function rendered() {
  if (html) return html
  const dir = mkdtempSync(join(tmpdir(), 'cc-a11y-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import Modal from ${JSON.stringify(fwd('components', 'ds', 'Modal.jsx'))}
import InfoTip from ${JSON.stringify(fwd('components', 'ds', 'InfoTip.jsx'))}
import AppShell from ${JSON.stringify(fwd('components', 'AppShell.jsx'))}
import { workspaceNav } from ${JSON.stringify(fwd('shell.js'))}
import { navTarget } from ${JSON.stringify(fwd('ds', 'sidebarNav.js'))}
const r = (el) => renderToStaticMarkup(<MemoryRouter initialEntries={['/w/ws1/runs']}>{el}</MemoryRouter>)
const nav = workspaceNav('ws1')
console.log('@@' + JSON.stringify({
  modal: r(<Modal title="Revoke key" description="This cannot be undone." testid="m" onClose={() => {}}><button>OK</button></Modal>),
  modalPlain: r(<Modal title="Plain" onClose={() => {}}><span>x</span></Modal>),
  tip: r(<InfoTip label="What is this">Because.</InfoTip>),
  shell: r(<AppShell area="workspace" areas={[]} nav={nav} topBar={<header>bar</header>}><p>page</p></AppShell>),
  navTos: nav.flatMap((sec) => sec.items).map((i) => navTarget(i, false)),  // debug mode off in a server render: the Debug row opens Setup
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
    html = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    return html
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('modal: a labelled, described, modal dialog with a named close button and a focusable panel', async () => {
  const { modal, modalPlain } = await rendered()
  assert.match(modal, /role="dialog"[^>]*aria-modal="true"/)
  const labelled = /aria-labelledby="([^"]+)"/.exec(modal)[1]
  assert.ok(modal.includes(`<h2 id="${labelled}"`) && modal.includes('>Revoke key</h2>'))
  const desc = /aria-describedby="([^"]+)"/.exec(modal)[1]
  assert.ok(modal.includes(`id="${desc}"`) && modal.includes('This cannot be undone.'))
  assert.ok(modal.includes('aria-label="Close"') && modal.includes('data-dialog-panel') && modal.includes('tabindex="-1"'))
  assert.ok(modal.includes('data-testid="m"'))
  assert.ok(!modalPlain.includes('aria-describedby'), 'no description, no dangling reference')
})

test('InfoTip: a button that owns the text (aria-describedby), closed by default, text stays in the page', async () => {
  const { tip } = await rendered()
  const id = /aria-describedby="([^"]+)"/.exec(tip)[1]
  assert.ok(tip.includes(`id="${id}"`) && tip.includes('role="tooltip"') && tip.includes('Because.'))
  assert.ok(tip.includes('aria-expanded="false"') && tip.includes('aria-label="What is this"') && tip.includes('type="button"'))
  assert.ok(tip.includes('invisible') && tip.includes('data-open="false"'), 'closed by default')
  assert.ok(!/\bmt-1\b/.test(tip), 'no gap between the icon and the popover (it stays hoverable)')
})

test('shell: skip link first, one main landmark with the stable id, labelled nav, menu button for narrow screens, every entry linked', async () => {
  const { shell, navTos } = await rendered()
  assert.equal(/<(a|button)[ >]/.exec(shell)[1], 'a', 'the first focusable element is the skip link')
  assert.ok(shell.indexOf('Skip to main content') < shell.indexOf('<aside'), 'the skip link comes before the navigation')
  assert.ok(shell.includes('href="#main-content"'))
  assert.equal((shell.match(/<main\b/g) || []).length, 1)
  assert.match(shell, /<main id="main-content" tabindex="-1"/)
  assert.ok(shell.includes('<nav') && shell.includes('aria-label="Main"'))
  assert.ok(shell.includes('<header>bar</header>'))
  assert.match(shell, /aria-expanded="false"[^>]*aria-controls="[^"]+"|aria-controls="[^"]+"[^>]*aria-expanded="false"/)
  assert.ok(shell.includes('data-testid="nav-menu-button"'))
  assert.ok(shell.includes('hidden md:contents'), 'a drawer below md, the usual column from md')
  assert.ok(shell.includes('aria-haspopup="dialog"'))
  assert.equal(navTos.length, 16)   // the workspace sidebar (one more: Connect an agent is a row for every role; 18 before the four Build workspace rows became Admin tabs of Workspaces)
  for (const to of navTos) assert.ok(shell.includes(`href="${to}"`), `${to} is linked in the navigation`)
})

test('tokens: type, spacing, surface, focus and the six data-trust status colours exist', () => {
  for (const t of ['--cc-text-body: 14px', '--cc-text-meta: 12px', '--cc-text-label: 11px', '--cc-mono', '--cc-space-1', '--cc-space-6', '--cc-surface-0', '--cc-surface-3', '--cc-border-strong', '--cc-focus:', '--cc-text-muted'])
    assert.ok(css.includes(t), t)
  for (const s of ['measured', 'estimated', 'partial', 'stale', 'unavailable', 'not-permitted']) {
    assert.ok(css.includes(`--cc-status-${s}:`) && css.includes(`--cc-status-${s}-bg:`), `status ${s}`)
    assert.ok(css.includes(`.badge-${s} `), `chip ${s}`)
  }
})

test('focus ring: one :focus-visible rule covers buttons, links, tabs, inputs, summaries and role=button/tab/link, and utilities cannot remove it', () => {
  const at = css.indexOf('a:focus-visible')
  const rule = css.slice(at, css.indexOf('}', at))
  for (const s of ['button:focus-visible', 'input:focus-visible', 'select:focus-visible', 'textarea:focus-visible', 'summary:focus-visible', '[role="button"]:focus-visible', '[role="tab"]:focus-visible', '[role="link"]:focus-visible'])
    assert.ok(rule.includes(s), s)
  assert.ok(/outline:[^;]*var\(--cc-focus\)[^;]*!important/.test(rule))
  assert.ok(css.includes('.cc-skip-link:focus'))
})

test('reduced motion: transitions and animations off, spinner keeps a static indicator, skeleton stops', () => {
  const m = css.slice(css.indexOf('@media (prefers-reduced-motion: reduce)'))
  assert.ok(m.includes('transition-duration: 0.001ms !important') && m.includes('animation-duration: 0.001ms !important'))
  assert.ok(m.includes('.animate-spin') && m.includes('.skeleton'))
  assert.ok(m.includes('scroll-behavior: auto'))
})

// WCAG contrast of the token text colours on the dark surfaces (a calculation, not a rendered measurement)
const lum = (hex) => {
  const v = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
  return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
}
const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05) }
const tok = (n) => new RegExp(`--cc-${n}:\\s*(#[0-9a-fA-F]{6})`).exec(css)[1]
test('contrast: text and status colours reach 4.5:1 on the page, chrome and popover surfaces', () => {
  for (const surface of ['surface-0', 'surface-1', 'surface-2', 'surface-3'])
    for (const fg of ['text', 'text-strong', 'text-muted', 'status-measured', 'status-estimated', 'status-partial', 'status-stale', 'status-unavailable', 'status-not-permitted', 'focus'])
      assert.ok(ratio(tok(fg), tok(surface)) >= 4.5, `${fg} on ${surface}: ${ratio(tok(fg), tok(surface)).toFixed(2)}`)
  assert.ok(ratio('#6b7280', tok('surface-0')) < 4.5, 'the old gray-500 muted text was under 4.5:1 (why muted is gray-400)')
})

test('shared components carry no 8-11px text classes', () => {
  const shared = ['StatTile', 'Collapsible', 'Guide', 'InfoTip', 'PageTabs', 'HubHeadline', 'DataTable', 'NeedsAttention', 'Alert', 'StatusBadge', 'Modal', 'NavFrame', 'DialogLayer']
  for (const n of shared) assert.ok(!/text-\[(8|9|10|11)(\.\d+)?px\]/.test(readFileSync(join(DASH, 'src', 'components', 'ds', `${n}.jsx`), 'utf8')), n)
  assert.ok(!/text-\[(8|9|10|11)px\]/.test(readFileSync(join(DASH, 'src', 'components', 'EstimatedBadge.jsx'), 'utf8')))
})

test('audit ratchet: the tiny-text count never grows past audit.json', async () => {
  const mod = await import(new URL('../../a11y/audit.mjs', import.meta.url))
  assert.equal(mod.count('<i class="text-[10px] text-[8.5px] text-xs">'), 2)
  assert.equal(mod.count('a { font-size: 11px } b { font-size: 12px }'), 1)
  assert.deepEqual(mod.regressions({ 'a.jsx': 3, 'b.jsx': 1 }, { 'a.jsx': 3 }), [{ file: 'b.jsx', was: 0, now: 1 }])
  execFileSync(process.execPath, [join(DASH, 'a11y', 'audit.mjs'), '--check'], { stdio: 'pipe' })
})
