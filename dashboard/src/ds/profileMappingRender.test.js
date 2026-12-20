// Render test of the client-profile mapping (local-mode L4): the two selects list only the server's profiles and
// workspaces (no free text), a workspace admin gets the controls, a member only reads, mapped profiles leave the list.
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

test('profile mapping view', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-profmap-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { ProfileMappingView, profileRows } from ${P('components', 'ds', 'ProfileMapping.jsx')}
const state = { client_profiles: ['claude_code', 'codex', 'cursor'], workspaces: [{ id: 'ws_default', name: 'Default' }, { id: 'ws_a', name: 'Team A' }],
  mappings: [{ client_profile: 'codex', workspace_id: 'ws_a' }] }
const noop = () => {}
const out = {}
out.admin = renderToString(<ProfileMappingView state={state} ws="ws_a" canManage onMap={noop} onUnmap={noop} />)
out.member = renderToString(<ProfileMappingView state={state} ws="ws_a" canManage={false} onMap={noop} onUnmap={noop} />)
out.empty = renderToString(<ProfileMappingView state={{ ...state, mappings: [] }} ws="ws_a" canManage onMap={noop} onUnmap={noop} />)
out.rows = profileRows(state.client_profiles, new Set(['codex'])).map(r => r.value)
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
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    // admin: two selects, no text input, the mapped profile is listed but not offered again
    assert.ok(h.admin.includes('data-testid="map-client"') && h.admin.includes('data-testid="map-ws"'))
    assert.ok(!/<input/.test(h.admin), 'no free text')
    assert.ok(h.admin.includes('data-testid="mapping-codex"') && h.admin.includes('Remove'))
    assert.deepEqual(h.rows, ['', 'claude_code', 'cursor'])
    assert.ok(h.admin.includes('value="ws_a"') && h.admin.includes('Team A'))
    // a member reads the list only
    assert.ok(h.member.includes('data-testid="mapping-codex"') && !h.member.includes('map-client') && !h.member.includes('Remove'))
    assert.ok(h.empty.includes('data-testid="profile-mapping-empty"'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
