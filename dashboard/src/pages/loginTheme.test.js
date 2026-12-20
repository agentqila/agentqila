// The sign-in page and the other screens around it follow the saved theme (else the system's) and use theme tokens only: no hard-coded dark
// colours, and the theme is known before the first paint (no dark flash).
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const rd = (...p) => readFileSync(join(DASH, ...p), 'utf8')

const PRE_LOGIN = [['src', 'pages', 'Login.jsx'], ['src', 'pages', 'SsoComplete.jsx'], ['src', 'pages', 'DeviceApprove.jsx'], ['src', 'shell-modern', 'ShellSwitch.jsx']]
// the dark-only classes that made the sign-in page ignore a light theme
const DARK = /bg-\[#0|bg-black|bg-gray-9|text-white|text-gray-[2-8]00|text-gray-[2-9]\d\d|border-white|bg-white\/|from-cyan|to-blue|text-cyan-[34]00|text-red-[34]00|font-mono|#[0-9a-fA-F]{6}\b/

test('no pre-login screen hard-codes dark colours; each is framed by PreAuth', () => {
  for (const f of PRE_LOGIN) {
    const body = rd(...f)
    const jsx = body.slice(body.indexOf('return'))   // the drawn part
    assert.ok(body.includes("PreAuth"), f.join('/') + ' uses PreAuth')
    const m = DARK.exec(jsx)
    assert.ok(!m, `${f.join('/')}: ${m && m[0]}`)
  }
  const app = rd('src', 'App.jsx')
  assert.ok(!app.includes('bg-[#090d14]') && app.includes('<PreAuth><div className="cc-pre-wait">Loading...</div></PreAuth>') && app.includes('<PreAuth testid="workspaces-error">'))
})

test('the frame carries its own light and dark tokens; colour literals live only in those definitions', () => {
  const css = rd('src', 'styles', 'globals.css')
  const tail = css.slice(css.indexOf('/* Pre-login screens'))
  assert.match(tail, /\.cc-pre\[data-theme="light"\] \{ --pre-bg: #ffffff;/)
  const rules = tail.split('\n').filter((l) => !/^\.cc-pre \{ --pre|^\.cc-pre\[data-theme="light"\] \{ --pre|^  --pre|^:root \{ --boot|^\/\*|^  min-height/.test(l))
  assert.ok(!rules.some((l) => /#[0-9a-fA-F]{3,8}\b|rgba?\(/.test(l)), 'no literal outside a token definition')
  assert.ok(!/font-size: (9|10|11)px/.test(tail))
})

test('before the first paint: the boot theme is set from the saved choice, else prefers-color-scheme, and cleared after the first draw', () => {
  const html = rd('index.html')
  assert.ok(html.indexOf('<script>') < html.indexOf('<div id="root">'), 'the inline script runs before the app mounts')
  assert.ok(html.includes("localStorage.getItem('cc.modern-theme')") && html.includes('prefers-color-scheme: light') && html.includes("setAttribute('data-cc-boot', t)"))
  assert.ok(rd('src', 'main.jsx').includes("removeAttribute('data-cc-boot')"))
})

test('the sign-in page renders light when the saved theme is light, dark when it is dark, and follows the system otherwise', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-login-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import Login from ${P('pages', 'Login.jsx')}
const html = renderToString(<Login onLogin={() => {}} />)
console.log('@@' + JSON.stringify({ html }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    const run = (saved, sysLight) => {
      writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => ${JSON.stringify(saved)}, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: ${sysLight}, addEventListener() {}, removeEventListener() {} }) }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
      const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
      return JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2)).html
    }
    assert.ok(run('light', false).includes('data-theme="light"'), 'saved light wins over a dark system')
    assert.ok(run('dark', true).includes('data-theme="dark"'), 'saved dark wins over a light system')
    assert.ok(run(null, true).includes('data-theme="light"'), 'no choice: the system (light)')
    assert.ok(run(null, false).includes('data-theme="dark"'), 'no choice: the system (dark)')
    const h = run('light', false)
    assert.ok(h.includes('data-testid="login-page"') && h.includes('id="cc-username"') && h.includes('id="cc-password"') && h.includes('Sign In'), 'same form and fields')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
