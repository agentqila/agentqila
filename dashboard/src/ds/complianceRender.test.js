// Admin console > Compliance frameworks, server-rendered for every state: loading, off, error with retry, empty, cards (enabled, not enabled,
// coming), the control table (every status, fix links, attest buttons), no scan yet and the attest dialog. Nothing is colour-only.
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

const ctl = (id, status, over = {}) => ({ id, reference: `Art. ${id.length}`, title: `Title ${id}`, requirement: `Requirement ${id}`, check: 'automatic', severity: 'high', fix: 'privacy',
  status, why: `why ${id}`, evidence_key: 'privacy.mode', evidence_value: 'standard', attestation: null, ...over })
const LATEST = { framework: 'gdpr', name: 'GDPR', version: 'Regulation (EU) 2016/679', scanned_at: 1790000000, readiness_pct: 38, assessed_pct: 77,
  counts: { total: 5, applicable: 5, compliant: 1, attested: 1, not_compliant: 1, needs_attention: 1, not_assessed: 1, not_applicable: 0 },
  controls: [ctl('a', 'compliant'), ctl('bb', 'not_compliant'), ctl('ccc', 'needs_attention', { evidence_value: 'local' }),
    ctl('dddd', 'not_assessed', { evidence_value: null }), ctl('eeeee', 'attested', { check: 'manual', evidence_key: null, evidence_value: null, attestation: { by: 'ana', note: 'ROPA in wiki', at: 1 } })] }
const FW = (id, name, over = {}) => ({ id, name, version: 'v', summary: `${name} summary`, status: 'available', controls: 12, automatic: 8, manual: 4, enabled: false, latest: null, ...over })
const DATA = { scope: { kind: 'system', id: '' }, scopes: [{ kind: 'system', id: '', label: 'This install' }, { kind: 'workspace', id: 'ws1', label: 'Workspace: one' }], shared: false,
  disclaimer: 'x', frameworks: [FW('gdpr', 'GDPR', { enabled: true, latest: { scan_id: 's', readiness_pct: 38, counts: LATEST.counts, scanned_at: 1790000000 } }), FW('soc2', 'SOC 2'),
    FW('pci_dss', 'PCI DSS', { status: 'coming', controls: 0, automatic: 0, manual: 0 })] }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import AccountComplianceFrameworks, { ComplianceFrameworksView, Ring } from ${P('pages', 'account', 'ComplianceFrameworks.jsx')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const base = { data: null, err: '', off: false, notice: null, busy: false, mode: 'local', scopeKey: 'system:', openId: '', scan: null, scanErr: '', attest: null,
  onScope: noop, onRetry: noop, onToggle: noop, onScan: noop, onSelect: noop, onAttest: noop, onCloseAttest: noop, onSubmitAttest: noop, onExport: noop, onDismiss: noop }
const V = over => R(<ComplianceFrameworksView {...base} {...over} />)
const { DATA, LATEST } = JSON.parse(${JSON.stringify(JSON.stringify({ DATA, LATEST }))})
const out = {
  page: R(<AccountComplianceFrameworks />),
  off: V({ off: true }),
  error: V({ err: 'Compliance needs the database.' }),
  empty: V({ data: { ...DATA, frameworks: [] } }),
  cards: V({ data: DATA }),
  open: V({ data: DATA, openId: 'gdpr', scan: { latest: LATEST, history: [{ readiness_pct: 38, scanned_at: 1790000000 }, { readiness_pct: 20, scanned_at: 1780000000 }] } }),
  noscan: V({ data: DATA, openId: 'soc2', scan: { latest: null, history: [] } }),
  loadingScan: V({ data: DATA, openId: 'gdpr' }),
  attest: V({ data: DATA, openId: 'gdpr', scan: { latest: LATEST, history: [] }, attest: LATEST.controls[4] }),
  ring: R(<Ring name="GDPR" pct={62} scanned />),
  ringNone: R(<Ring name="GDPR" pct={0} scanned={false} />),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of the Compliance frameworks page', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-compliance-page-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), ENTRY)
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
    const h = JSON.parse(raw.split('\n').find(l => l.startsWith('@@')).slice(2))
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()
    // the honest wording is on every state
    for (const k of ['page', 'off', 'error', 'cards', 'open']) assert.match(text(h[k]), /not a certification/, k)
    assert.match(h.page, /data-testid="compliance-loading"/)
    assert.match(h.off, /data-testid="compliance-off"/)
    assert.match(h.error, /data-testid="compliance-error"/)
    assert.match(text(h.error), /needs the database/)
    assert.match(h.empty, /data-testid="compliance-empty"/)
    // cards: enabled, not enabled, coming; coming has no buttons
    assert.match(text(h.cards), /GDPR/); assert.match(text(h.cards), /SOC 2/); assert.match(text(h.cards), /Coming/)
    assert.match(text(h.cards), /Enabled/); assert.match(text(h.cards), /Not enabled/)
    assert.equal((h.cards.match(/data-testid="framework-toggle"/g) || []).length, 2, 'the coming framework cannot be enabled')
    assert.match(h.cards, /<label[^>]*for="compliance-scope"/, 'two scopes: a labelled picker')
    assert.match(h.cards, /aria-label="GDPR: 38 percent ready"/)
    assert.match(h.cards, /aria-label="SOC 2: not scanned yet"/)
    // the SOC 2 card is not enabled, so it cannot scan or open
    assert.match(h.cards, /disabled=""[^>]*data-testid="framework-scan"|data-testid="framework-scan"[^>]*disabled=""/)
    // control table: every status is a word, fix links only for what is not fine, attest only for manual
    const t = text(h.open)
    for (const w of ['Compliant', 'Not compliant', 'Needs attention', 'Not assessed', 'Attested']) assert.match(t, new RegExp(w), w)
    assert.match(t, /privacy\.mode = standard/); assert.match(t, /privacy\.mode: not read/)
    assert.equal((h.open.match(/data-testid="control-fix"/g) || []).length, 3, 'not compliant, needs attention and not assessed link to the fix; compliant and attested do not')
    assert.match(h.open, /href="\/settings\/privacy"/)
    assert.equal((h.open.match(/data-testid="control-attest"/g) || []).length, 1)
    assert.match(t, /Attest again/); assert.match(t, /By ana: ROPA in wiki/)
    assert.match(h.open, /data-testid="export-csv"/); assert.match(h.open, /data-testid="export-print"/)
    assert.ok(h.open.indexOf('Not compliant') < h.open.indexOf('Compliant</span>'), 'what needs work comes first')
    assert.match(h.open, /<th scope="col"/)
    assert.match(h.noscan, /data-testid="compliance-no-scan"/)
    assert.match(h.loadingScan, /data-testid="compliance-scan-loading"/)
    // the attest dialog: labelled fields, required note, says we did not check it
    assert.match(h.attest, /role="dialog"/)
    assert.match(h.attest, /for="attest-note"/); assert.match(h.attest, /id="attest-note"[^>]*required|required=""[^>]*id="attest-note"/)
    assert.match(text(h.attest), /We did not check it ourselves/)
    // the ring says its number in words and in the middle
    assert.match(h.ring, /role="img"/); assert.match(h.ring, />62%</)
    assert.match(h.ringNone, /not scanned yet/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
