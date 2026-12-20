// Render test of the Identity page's draft box, impact table and drift tab (access plan, phase D): Save is disabled until
// the draft is previewed, the table shows before/after and the capped note, the drift table shows reason and action, and the
// kind filter is a dropdown.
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

test('Identity preview parts: draft box, impact table, drift tab', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-idp-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { DraftBox, ImpactTable, DriftPanel } from ${P('pages', 'account', 'IdentityPreview.jsx')}
import { emptyDraft, draftKey, stageRoleSet } from ${P('ds', 'identityPreview.js')}
const noop = () => {}
const draft = stageRoleSet(emptyDraft(), [], { group: 'g1', role: 'admin' })
const res = { counts: { people_affected: 2, people_gain: 1, people_lose: 0, people_change: 1 }, truncated: true, limit: 200, partial: false, people_limit: 8000,
  rows: [{ person: 'ann', name: 'Ann', node_kind: 'workspace', node_id: 'w1', node_name: 'One', kind: 'gain', direction: null, before: { role: null }, after: { role: 'viewer', capped: true, stored_role: 'admin' }, why: 'the mapped role admin is capped' },
    { person: 'bob', name: 'Bob', node_kind: 'org', node_id: 'org', kind: 'change', direction: 'up', before: { role: 'viewer' }, after: { role: 'admin' }, why: 'org role' }] }
const drift = { counts: { total: 2, by_kind: { org_role_override: 1, empty_group: 1 } }, truncated: false, limit: 200, partial: false, people_limit: 8000,
  rows: [{ kind: 'org_role_override', subject: 'cy', subject_name: 'Cy', subject_kind: 'person', node_id: 'org', expected: 'operator', actual: 'viewer', reason: 'REASON-ONE', action: 'ACTION-ONE' },
    { kind: 'empty_group', subject: 'g_e', subject_name: 'g_e', subject_kind: 'group', node_id: null, expected: null, actual: 0, reason: 'REASON-TWO', action: 'ACTION-TWO' }] }
const box = (previewedKey, preview) => renderToString(<DraftBox draft={draft} gname={x => x} wname={x => x} previewedKey={previewedKey} preview={preview} busy={false} onPreview={noop} onSave={noop} onClear={noop} />)
console.log('@@' + JSON.stringify({
  empty: renderToString(<DraftBox draft={emptyDraft()} gname={x => x} wname={x => x} previewedKey="" preview={null} busy={false} onPreview={noop} onSave={noop} onClear={noop} />),
  unpreviewed: box('', null),
  previewed: box(draftKey(draft), res),
  table: renderToString(<ImpactTable res={res} />),
  drift: renderToString(<DriftPanel res={drift} kind="" onKind={noop} />),
  driftFiltered: renderToString(<DriftPanel res={drift} kind="empty_group" onKind={noop} />),
  driftNone: renderToString(<DriftPanel res={{ counts: { total: 0, by_kind: {} }, rows: [] }} kind="" onKind={noop} />),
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(h.empty.includes('data-testid="draft-empty"') && !h.empty.includes('save-draft'))
    // not previewed: Save is disabled and says why; Preview is enabled
    assert.match(h.unpreviewed, /<button[^>]*disabled=""[^>]*data-testid="save-draft"/)
    assert.ok(h.unpreviewed.includes('Preview the impact of these changes first') && !/<button[^>]*disabled=""[^>]*data-testid="preview-impact"/.test(h.unpreviewed))
    assert.ok(h.unpreviewed.includes('g1 gives the organization role admin') && !h.unpreviewed.includes('impact-preview'))
    // previewed: Save is enabled and the table is shown
    assert.ok(!/<button[^>]*disabled=""[^>]*data-testid="save-draft"/.test(h.previewed) && h.previewed.includes('impact-preview'))
    // the table: summary, truncation note, before/after, the capped note, the reason
    assert.ok(h.table.includes('1 person gains access') && h.table.includes('data-testid="impact-note"') && h.table.includes('Showing the first 200'))
    assert.ok(h.table.includes('>none<') && h.table.includes('>viewer<') && h.table.includes('data-testid="impact-capped"') && h.table.includes('mapped admin, capped to viewer by the org role'))
    assert.ok(h.table.includes('Gains access') && h.table.includes('Changes role') && h.table.includes('(up)') && h.table.includes('Organization'))
    // drift: reason, action, a dropdown filter with only the kinds that occur
    assert.ok(h.drift.includes('REASON-ONE') && h.drift.includes('ACTION-ONE') && h.drift.includes('REASON-TWO') && h.drift.includes('Cy (cy)'))
    assert.match(h.drift, /<select[^>]*data-testid="drift-kind"/)
    assert.ok(h.drift.includes('Manual organization role (1)') && !h.drift.includes('Mapping to a deleted workspace'))
    assert.ok(h.driftFiltered.includes('REASON-TWO') && !h.driftFiltered.includes('REASON-ONE'))
    assert.ok(h.driftNone.includes('Everyone matches the current mappings.') && !h.driftNone.includes('drift-kind'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
