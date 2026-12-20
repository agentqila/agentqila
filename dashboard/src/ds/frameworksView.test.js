import test from 'node:test'
import assert from 'node:assert/strict'
import { DISCLAIMER, compactSummary, countsLine, defaultExpiry, evidenceText, fixLink, refusalLine, ringGeometry, ringTone, sortControls, statusChip } from './frameworksView.js'
import { ADMIN_PAGES } from './adminLayout.js'

test('the wording never claims certification and never shows not assessed as compliant', () => {
  assert.match(DISCLAIMER, /not a certification/)
  assert.match(DISCLAIMER, /not assessed is never counted as compliant|not assessed was never counted|never counted as compliant/i)
  assert.notEqual(statusChip('not_assessed').tone, 'ok')
  assert.equal(statusChip('not_assessed').label, 'Not assessed')
  assert.equal(statusChip('compliant').tone, 'ok')
  assert.equal(statusChip('nope').tone, 'off')
})

test('controls sort so the ones that need work come first', () => {
  const rows = sortControls([{ reference: 'Art. 9', status: 'compliant' }, { reference: 'Art. 30', status: 'not_assessed' }, { reference: 'Art. 5', status: 'not_compliant' },
    { reference: 'Art. 32', status: 'needs_attention' }, { reference: 'Art. 4', status: 'not_compliant' }])
  assert.deepEqual(rows.map(r => r.reference), ['Art. 4', 'Art. 5', 'Art. 32', 'Art. 30', 'Art. 9'])
})

test('the ring is clamped and coloured by readiness, grey when never scanned', () => {
  assert.equal(ringGeometry(150).pct, 100)
  assert.equal(ringGeometry(-3).dash, 0)
  assert.ok(Math.abs(ringGeometry(50).dash - ringGeometry(50).c / 2) < 1e-9)
  assert.equal(ringTone(90, true), 'ok'); assert.equal(ringTone(60, true), 'warn'); assert.equal(ringTone(10, true), 'bad'); assert.equal(ringTone(90, false), 'off')
})

test('every control fix pointer in the packs resolves to an Admin page; the link follows the mode', () => {
  assert.deepEqual(fixLink('privacy', 'shared'), { to: '/account/privacy', label: 'Content privacy' })
  assert.equal(fixLink('privacy', 'local').to, '/settings/privacy')
  assert.equal(fixLink('nope', 'shared'), null)
  for (const k of ['privacy', 'access-reviews', 'org-audit', 'org-settings', 'identity', 'telemetry', 'configuration', 'incident-detector', 'compliance-frameworks']) assert.ok(ADMIN_PAGES[k], k)
})

test('evidence and counts read in plain words', () => {
  assert.equal(evidenceText({ check: 'automatic', evidence_key: 'privacy.mode', evidence_value: 'standard' }), 'privacy.mode = standard')
  assert.equal(evidenceText({ check: 'automatic', evidence_key: 'audit.rows_30d', evidence_value: 12 }), 'audit.rows_30d = 12')
  assert.equal(evidenceText({ check: 'automatic', evidence_key: 'keys.health', evidence_value: null }), 'keys.health: not read')
  assert.equal(evidenceText({ check: 'manual' }), 'Attestation')
  assert.equal(countsLine({ compliant: 3, attested: 1, not_compliant: 2, needs_attention: 0, not_assessed: 4 }), '3 compliant, 1 attested, 2 not compliant, 4 not assessed')
  assert.equal(countsLine({}), 'No controls')
})

test('refusals are plain words; an unknown one falls back to the status', () => {
  assert.match(refusalLine({ error: 'compliance_frameworks_off' }, 404), /switched off/)
  assert.match(refusalLine({ error: 'note_required' }, 422), /note is required/)
  assert.match(refusalLine({}, 403), /do not administer/)
})

test('a default expiry is a year out, as a date input value', () => {
  assert.equal(defaultExpiry(new Date('2026-11-23T10:00:00Z')), '2027-11-23')
})

test('the compact summary lists enabled available frameworks only', () => {
  const d = { frameworks: [
    { id: 'gdpr', name: 'GDPR', status: 'available', enabled: true, latest: { readiness_pct: 62, counts: { not_compliant: 3 } } },
    { id: 'soc2', name: 'SOC 2', status: 'available', enabled: true, latest: null },
    { id: 'hipaa', name: 'HIPAA', status: 'available', enabled: false, latest: null },
    { id: 'pci_dss', name: 'PCI DSS', status: 'coming', enabled: false, latest: null }] }
  assert.deepEqual(compactSummary(d), [{ id: 'gdpr', name: 'GDPR', scanned: true, pct: 62, notCompliant: 3 }, { id: 'soc2', name: 'SOC 2', scanned: false, pct: null, notCompliant: null }])
  assert.deepEqual(compactSummary(null), [])
})
