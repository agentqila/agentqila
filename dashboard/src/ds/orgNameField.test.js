// The organization name field on Admin > Organization settings: editable on a shared install (current name, Save, the rule in words,
// the audit note), read-only with a one-line note on a single-user install, loading while the context is unknown.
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

test('render: shared (named, unnamed), single-user (read-only), loading', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-orgfield-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import OrgNameField from ${P('components', 'ds', 'OrgNameField.jsx')}
const R = el => renderToStaticMarkup(el)
const out = {
  named: R(<OrgNameField ctx={{ mode: 'shared', org_name: 'Acme Corp' }} />),
  unnamed: R(<OrgNameField ctx={{ mode: 'shared', org_name: 'Organization' }} />),
  local: R(<OrgNameField ctx={{ mode: 'local' }} />),
  loading: R(<OrgNameField />),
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
    assert.ok(h.named.includes('value="Acme Corp"') && !h.named.includes('disabled=""') && h.named.includes('org-name-save-setting'))
    assert.ok(text(h.named).includes('org.rename') && text(h.named).includes('1 to 80'), 'the audit note and the rule')
    assert.ok(h.unnamed.includes('value=""') && h.unnamed.includes('placeholder="Your organization"'), 'the seed placeholder is not shown as a name')
    assert.ok(h.local.includes('value="Your organization"') && h.local.includes('disabled=""') && !h.local.includes('org-name-save-setting'))
    assert.ok(text(h.local).includes('single-user install has no organization name'))
    assert.ok(h.loading.includes('org-name-loading') && !h.loading.includes('<input'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
