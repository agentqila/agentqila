// Admin console > Agentic security posture, server-rendered for every state: loading, error with retry, empty, ready (criteria grouped by area with
// status chips, evidence, ASI tags, fix links and Attest; the ten uniform risk cards) and the attest dialog. Nothing is colour-only.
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

const cr = (id, area, status, over = {}) => ({ id, area, statement: `Statement ${id}`, check: 'automatic', severity: 'high', fix: 'tools', risks: ['ASI02', 'ASI01'], status,
  why: `why ${id}`, evidence_key: 'tools.unregistered_policy', evidence_value: 'allow', attestation: null, ...over })
const RISKS = Array.from({ length: 10 }, (_, i) => ({ id: `ASI${String(i + 1).padStart(2, '0')}`, title: `Risk ${i + 1}`,
  status: ['covered', 'partial', 'gap', 'not_assessed'][i % 4], criteria: [{ id: 'a', statement: `Statement a${i}`, status: i % 2 ? 'met' : 'not_met' }, { id: 'b', statement: 'Statement b', status: 'not_attested' }] }))
const SCAN = { id: 'agentic_posture', title: 'Agentic security posture', source_note: 'Mapped to the OWASP Top 10 for Agentic Applications 2026 (paraphrased; verify against the official document)',
  scanned_at: 1790000000, scope: { kind: 'system', id: '' }, shared: false, disclaimer: 'A posture check against concrete criteria. Not a certification.',
  counts: { criteria: 4, met: 1, partly_met: 1, not_met: 1, attested: 0, not_attested: 1, not_assessed: 0 },
  areas: [{ id: 'tools', title: 'Tools' }, { id: 'spend', title: 'Spend' }, { id: 'memory', title: 'Memory' }, { id: 'identity', title: 'Identity' }],
  criteria: [cr('t1', 'tools', 'not_met'), cr('t2', 'tools', 'met', { evidence_value: 'withhold' }), cr('s1', 'spend', 'partly_met', { fix: 'cost', evidence_key: 'budgets.configured_levels', evidence_value: 1 }),
    cr('m1', 'memory', 'not_attested', { check: 'manual', evidence_key: null, evidence_value: null, fix: 'agentic-posture', risks: ['ASI06'] })], risks: RISKS }

// a scan with the detector criterion (not met, names CC_ANOMALY=on) and a met criterion that also names a setting: only the first gets Turn on
const DSCAN = { ...SCAN, areas: [...SCAN.areas, { id: 'monitoring', title: 'Monitoring' }], criteria: [...SCAN.criteria,
  cr('agentic.monitoring.detector', 'monitoring', 'not_met', { fix: 'incidents', evidence_key: 'monitoring.anomaly_enabled', evidence_value: false, enable: { setting: 'CC_ANOMALY', value: 'on', label: 'Turn on the incident detector' } }),
  cr('mon2', 'monitoring', 'met', { enable: { setting: 'CC_ANOMALY', value: 'on', label: 'Turn on the incident detector' } })] }
const ITEM = { name: 'CC_ANOMALY', value: 'off', source: 'default', locked: false, editable: true, applies: 'live', env_role: 'ceiling' }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import { enableFailWords, enableDoneWords } from ${P('ds', 'agenticPosture.js')}
import AccountAgenticPosture, { AgenticPostureView } from ${P('pages', 'account', 'AgenticPosture.jsx')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const base = { data: null, err: '', notice: null, busy: false, mode: 'local', attest: null, onRetry: noop, onAttest: noop, onCloseAttest: noop, onSubmitAttest: noop, onDismiss: noop }
const V = over => R(<AgenticPostureView {...base} {...over} />)
const { SCAN, DSCAN, ITEM } = JSON.parse(${JSON.stringify(JSON.stringify({ SCAN, DSCAN, ITEM }))})
const out = {
  page: R(<AccountAgenticPosture />),
  loading: V({}),
  error: V({ err: 'Compliance needs the database.' }),
  empty: V({ data: { ...SCAN, criteria: [] } }),
  ready: V({ data: SCAN }),
  attest: V({ data: SCAN, attest: SCAN.criteria[3] }),
  turnOn: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: true }),
  viewer: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: false }),
  fail409: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: true, notice: { tone: 'error', text: enableFailWords(409, 'locked') } }),
  fail422: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: true, notice: { tone: 'error', text: enableFailWords(422, 'the installation allows at most off') } }),
  doneLive: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: true, notice: { tone: 'ok', text: enableDoneWords(DSCAN.criteria[4], { ...ITEM, label: 'Incident detector' }) } }),
  locked: V({ data: DSCAN, settings: { CC_ANOMALY: { ...ITEM, locked: true, source: 'env var' } }, canWrite: true }),
  confirmLive: V({ data: DSCAN, settings: { CC_ANOMALY: ITEM }, canWrite: true, enabling: DSCAN.criteria[4] }),
  confirmRestart: V({ data: DSCAN, settings: { CC_ANOMALY: { ...ITEM, applies: 'restart' } }, canWrite: true, enabling: DSCAN.criteria[4] }),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of the Agentic security posture page', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-posture-page-'))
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
    // the title, the source note and the "posture, not compliance" line are on every state
    for (const k of ['loading', 'error', 'empty', 'ready']) {
      assert.match(text(h[k]), /Agentic security posture/, k)
      assert.match(text(h[k]), /OWASP Top 10 for Agentic Applications 2026/, k)
      assert.match(text(h[k]), /not a compliance framework/, k)
    }
    assert.match(h.loading, /data-testid="posture-loading"/); assert.match(h.loading, /aria-busy="true"/)
    assert.match(h.error, /data-testid="posture-error"/); assert.match(text(h.error), /needs the database/); assert.match(text(h.error), /Retry/)
    assert.match(h.empty, /data-testid="posture-empty"/)
    assert.ok(h.page.length > 0)
    // criteria: grouped by area (empty areas dropped), a chip with words, evidence, ASI tags, fix links only where work is needed, Attest on a manual one
    assert.match(h.ready, /data-testid="posture-area-tools"/); assert.match(h.ready, /data-testid="posture-area-memory"/)
    assert.doesNotMatch(h.ready, /data-testid="posture-area-identity"/)
    assert.equal((h.ready.match(/data-testid="criterion-status"/g) || []).length, 4)
    const t = text(h.ready)
    for (const w of ['Not met', 'Met', 'Partly met', 'Not attested']) assert.match(t, new RegExp(w))
    assert.doesNotMatch(t, /compliant|passed/i)
    assert.match(t, /tools\.unregistered_policy = withhold/); assert.match(t, /No automatic evidence exists/)
    assert.ok((h.ready.match(/data-testid="risk-tag"/g) || []).length >= 7, 'ASI chips on every criterion')
    assert.equal((h.ready.match(/data-testid="criterion-attest"/g) || []).length, 1, 'only the manual criterion has Attest')
    assert.equal((h.ready.match(/data-testid="criterion-fix"/g) || []).length, 2, 'the met and the manual criteria have no fix link')
    assert.match(h.ready, /href="\/account\/tools"|href="\/settings\/tools"|href="\/admin\/tools"/)
    // risks: ten uniform fixed-height cards with a status chip and the criteria that drive them
    assert.equal((h.ready.match(/data-testid="risk-card-ASI\d\d"/g) || []).length, 10)
    assert.equal((h.ready.match(/h-44/g) || []).length, 10, 'uniform fixed-height cards')
    assert.match(t, /3 covered, 3 partial, 2 gap, 2 not assessed/)
    assert.match(t, /1 of 2 criteria hold/)
    assert.match(t, /Not a certification/)
    // the attest dialog: labelled fields, required note, says we did not check it
    assert.match(h.attest, /role="dialog"/)
    assert.match(h.attest, /for="attest-note"/)
    assert.match(text(h.attest), /We did not check it ourselves/)
    assert.match(text(h.attest), /Statement m1/)
    // Turn on: only the not-met criterion that names a setting, only for someone who can change settings
    assert.equal((h.turnOn.match(/data-testid="criterion-enable"/g) || []).length, 1, 'one Turn on')
    assert.match(h.turnOn, /data-testid="criterion-agentic.monitoring.detector"[\s\S]*?data-testid="criterion-enable"/)
    assert.match(text(h.turnOn), /Turn on/)
    assert.equal((h.ready.match(/data-testid="criterion-enable"/g) || []).length, 0, 'no setting answer, no button')
    assert.equal((h.viewer.match(/data-testid="criterion-enable"/g) || []).length, 0, 'a viewer sees no button')
    for (const k of ['fail409', 'fail422']) {
      assert.match(h[k], /data-testid="posture-notice"/, k); assert.match(text(h[k]), /nothing was changed/, k); assert.doesNotMatch(text(h[k]), /CC_|HTTP|422|409/, k)
    }
    assert.match(text(h.fail409), /environment variable/); assert.match(text(h.fail422), /installation does not allow/)
    assert.match(text(h.doneLive), /The incident detector is on\. The posture check was run again and the change is in the audit log\./)
    assert.equal((h.locked.match(/data-testid="criterion-enable"/g) || []).length, 0, 'locked: no button')
    assert.match(h.locked, /data-testid="criterion-enable-why"/); assert.match(text(h.locked), /environment variable/)
    // the confirm dialog: what changes, live or restart, the address note
    assert.match(h.confirmLive, /data-testid="confirm-dialog"/)
    assert.match(text(h.confirmLive), /checking for unusual agent behaviour every few minutes and open incidents/)
    assert.match(text(h.confirmLive), /right away/); assert.match(text(h.confirmLive), /Admin console &gt; Incident detector|Admin console > Incident detector/)
    assert.match(text(h.confirmRestart), /after a restart/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
