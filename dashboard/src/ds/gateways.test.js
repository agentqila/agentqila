import test from 'node:test'
import assert from 'node:assert/strict'
import { INBOUND_MODES, OUTBOUND_MODES, cidrProblem, classCounts, createBody, diffText, directionCards, discrepancyRows,
  editPatch, emptyForm, formFromGateway, formProblem, issueBlocked, issuedNotice, jobText, keyDaysProblem, keyTone,
  latestByDirection, modeLine, parseCidrs, reconcileError, refProblem, relays, runRow, snippetItems, truncatedNote,
  urlProblem, verdictBadge, windowText } from './gateways.js'
import { badgeTone } from './badges.js'

const valid = over => ({ ...emptyForm(), name: 'edge', base_url: 'https://gw.example.com', ...over })

test('refProblem: a reference passes, a secret value does not', () => {
  for (const ok of ['', ' ', 'env:CC_GW_SECRET_LL', 'file:/run/secrets/k']) assert.equal(refProblem(ok), '', ok)
  for (const bad of ['sk-' + 'a'.repeat(40), 'Bearer abc', 'env:PATH', 'env:CC_GW_SECRET_', 'file:', 'file:a b']) {
    assert.match(refProblem(bad), /secret value is refused/, bad)
  }
})

test('url, cidr and key-day checks', () => {
  assert.equal(urlProblem('https://gw.example.com'), '')
  assert.equal(urlProblem(''), 'Required')
  assert.equal(urlProblem('', false), '')
  assert.equal(urlProblem('ftp://x'), 'An https:// URL')
  assert.deepEqual(parseCidrs('10.0.0.0/8, 192.168.1.5\n2001:db8::/32'), ['10.0.0.0/8', '192.168.1.5', '2001:db8::/32'])
  assert.equal(cidrProblem(['10.0.0.0/8', '2001:db8::/32', '::1']), '')
  assert.match(cidrProblem(['10.0.0.0/33']), /Not an address/)
  assert.match(cidrProblem(['300.1.1.1']), /Not an address/)
  assert.match(cidrProblem(['nonsense']), /Not an address/)
  assert.match(cidrProblem(Array.from({ length: 33 }, () => '10.0.0.1')), /At most 32/)
  assert.equal(keyDaysProblem(''), '')
  assert.equal(keyDaysProblem('90'), '')
  for (const bad of ['0', '91', '1.5', 'x']) assert.match(keyDaysProblem(bad), /1-90/, bad)
})

test('formProblem: the first problem, in order', () => {
  assert.equal(formProblem(valid()), '')
  assert.match(formProblem(valid({ name: ' ' })), /name/)
  assert.match(formProblem(valid({ base_url: '' })), /Base URL/)
  assert.match(formProblem(valid({ default_key_ref: 'sk-secretvalue' })), /Default key/)
  assert.match(formProblem(valid({ source_cidrs: 'abc' })), /Source addresses/)
  assert.match(formProblem(valid({ outbound: false })), /at least one direction/)
  assert.match(formProblem(valid({ inbound: true })), /service principal/)
  assert.match(formProblem(valid({ inbound: true, principal_id: 'p', kind: 'portkey', inbound_identity: 'asserted' })), /Portkey/)
  assert.match(formProblem(valid({ inbound: true, principal_id: 'p', inbound_identity: 'asserted' })), /assertion secret/)
  assert.equal(formProblem(valid({ inbound: true, principal_id: 'p', inbound_identity: 'asserted',
    assertion_secret_ref: 'env:CC_GW_SECRET_A' })), '')
})

test('every mode has a one-line consequence', () => {
  for (const m of [...OUTBOUND_MODES, ...INBOUND_MODES]) assert.ok(m.line.length > 20 && !m.line.includes('\n'), m.value)
  assert.match(modeLine(INBOUND_MODES, 'gateway_only'), /service principal/)
  assert.equal(modeLine(INBOUND_MODES, 'nope'), '')
})

test('createBody drops blanks and fields of the other kind', () => {
  const b = createBody(valid({ default_key_ref: 'env:CC_GW_SECRET_K', default_virtual_key_ref: 'env:CC_GW_SECRET_V',
    portkey_config_id: 'pc-1', source_cidrs: '10.0.0.0/8\n10.1.0.0/16' }))
  assert.equal(b.name, 'edge')
  assert.equal(b.kind, 'litellm')
  assert.equal(b.default_key_ref, 'env:CC_GW_SECRET_K')
  assert.deepEqual(b.source_cidrs, ['10.0.0.0/8', '10.1.0.0/16'])
  assert.equal('default_virtual_key_ref' in b, false)
  assert.equal('portkey_config_id' in b, false)
  assert.equal('admin_url' in b, false)
  assert.equal(b.outbound, true)
  const p = createBody(valid({ kind: 'portkey', litellm_key_header_name: 'X-K', portkey_config_id: 'pc-1' }))
  assert.equal(p.portkey_config_id, 'pc-1')
  assert.equal('litellm_key_header_name' in p, false)
})

test('editPatch sends only what changed, null to clear, a list for cidrs', () => {
  const g = { gateway_id: 'gw_1', kind: 'litellm', name: 'edge', base_url: 'https://gw.example.com', admin_url: 'https://gw.example.com',
    outbound: true, outbound_credentials: 'managed', default_key_ref: 'env:CC_GW_SECRET_K', inbound: false,
    inbound_identity: 'gateway_only', source_cidrs: ['10.0.0.0/8'], principal_id: null }
  const f = formFromGateway(g)
  assert.deepEqual(editPatch(g, f), {})
  assert.deepEqual(editPatch(g, { ...f, default_key_ref: '' }), { default_key_ref: null })
  assert.deepEqual(editPatch(g, { ...f, name: ' renamed ', outbound: false }), { name: 'renamed', outbound: false })
  assert.deepEqual(editPatch(g, { ...f, source_cidrs: '10.0.0.0/8\n10.1.0.1' }), { source_cidrs: ['10.0.0.0/8', '10.1.0.1'] })
  assert.deepEqual(editPatch(g, { ...f, source_cidrs: '' }), { source_cidrs: [] })
  assert.deepEqual(editPatch(g, { ...f, kind: 'portkey' }), {})
})

test('keys: tone, issue limit and the issued notice', () => {
  assert.equal(keyTone({ status: 'active' }), 'active')
  assert.equal(keyTone({ status: 'weird' }), 'unknown')
  const g = { inbound: true, keys: [{ status: 'active' }, { status: 'revoked' }] }
  assert.equal(issueBlocked(g), '')
  assert.match(issueBlocked({ ...g, keys: [{ status: 'active' }, { status: 'active' }] }), /At most 2 live keys/)
  assert.match(issueBlocked({ inbound: false, keys: [] }), /inbound/)
  assert.equal(relays({ outbound: true, inbound: true }), true)
  assert.equal(relays({ outbound: true, inbound: false }), false)
  assert.deepEqual(issuedNotice({ ok: true, token: 'ccgk_x', prefix: 'ccgk_x', token_id: 't1', expires_at: 'e' }),
    { token: 'ccgk_x', prefix: 'ccgk_x', tokenId: 't1', expiresAt: 'e' })
  assert.equal(issuedNotice({ ok: true }), null)
})

test('snippetItems reads each snippet with its own placeholders', () => {
  const items = snippetItems({ snippets: [
    { direction: 'outbound', target: 'cc_proxy', format: 'env', text: 'CC_UPSTREAM=x', placeholders: [] },
    { direction: 'inbound', target: 'portkey', format: 'json', text: '{}', placeholders: ['REPLACE-WITH-CC-GATEWAY-KEY'] }] })
  assert.equal(items.length, 2)
  assert.match(items[0].title, /proxy environment/)
  assert.match(items[1].title, /Portkey/)
  assert.deepEqual(items[1].placeholders, ['REPLACE-WITH-CC-GATEWAY-KEY'])
  assert.deepEqual(snippetItems(null), [])
})

const RUN = { run_id: 'r2', direction: 'outbound', window_start: '2026-10-22T10:00:00+00:00', window_end: '2026-10-22T10:15:00+00:00',
  verdict: 'drift', error: null,
  totals: { cc_micros: 1_500_000, gw_micros: 1_000_000, diff_micros: 500_000, diff_pct: 50, matched: 9, unmatched_cc: 1, unmatched_gw: 2, outside_cc: 4 },
  classes: { gateway_cache_hit: 0, unpriced: 2, model_mismatch: 0, token_mismatch: 1, price_mismatch: 0 } }

test('verdictBadge: ok, drift and unknown have a tone', () => {
  assert.deepEqual(verdictBadge({ verdict: 'ok' }), { status: 'ok', label: 'OK' })
  assert.deepEqual(verdictBadge({ verdict: 'drift' }), { status: 'drift', label: 'Drift' })
  assert.deepEqual(verdictBadge({ verdict: 'unknown', error: 'pull_failed' }), { status: 'unknown', label: 'Unknown (pull_failed)' })
  assert.deepEqual(verdictBadge({ verdict: 'garbage' }), { status: 'unknown', label: 'Unknown' })
  assert.equal(badgeTone('ok'), 'success')
  assert.equal(badgeTone('drift'), 'warning')
  assert.equal(badgeTone('unknown'), 'neutral')
})

test('runRow: dollars, diff, counts, outside_cc apart from the classes', () => {
  const r = runRow(RUN, { gateway_id: 'gw_1', name: 'edge' })
  assert.equal(r.ccUsd, '$1.50')
  assert.equal(r.gwUsd, '$1.00')
  assert.equal(r.diff, '+50.0%')
  assert.equal(r.matched, 9)
  assert.equal(r.outsideCc, 4)
  assert.equal(r.badge.status, 'drift')
  assert.deepEqual(r.classes.map(c => [c.cls, c.count]).slice(0, 2), [['unpriced', 2], ['token_mismatch', 1]])
  assert.equal(r.classes.some(c => c.cls === 'outside_cc'), false)
  const none = runRow({ run_id: 'x', direction: 'inbound', verdict: 'unknown', error: 'pull_failed', totals: {}, classes: {} }, null)
  assert.equal(none.ccUsd, '—')
  assert.equal(none.diff, '—')
  assert.equal(diffText(null), '—')
  assert.equal(diffText(-0.25), '-0.25%')
  assert.equal(diffText(0), '0.0%')
})

test('latest run per direction, direction cards and the truncated note', () => {
  const older = { ...RUN, run_id: 'r1', window_end: '2026-10-22T09:15:00+00:00' }
  const inbound = { ...RUN, run_id: 'r3', direction: 'inbound' }
  const latest = latestByDirection([older, RUN, inbound])
  assert.equal(latest.outbound.run_id, 'r2')
  assert.equal(latest.inbound.run_id, 'r3')
  assert.deepEqual(directionCards({ outbound: true, inbound: false, runs: [] }), [{ direction: 'outbound', run: null }])
  assert.deepEqual(directionCards({ outbound: true, inbound: false, runs: [inbound] }).map(c => c.direction), ['outbound', 'inbound'])
  assert.match(truncatedNote({ truncated: true }), /more runs/)
  assert.equal(truncatedNote({ truncated: false }), '')
  assert.match(windowText(RUN), /10:00 → 10:15/)
})

test('discrepancyRows: largest first, unpriced last, class labels', () => {
  const rows = discrepancyRows([{ ...RUN, discrepancies: [
    { cc_request_id: 'a', gw_id: 'g1', class: 'price_mismatch', cc_micros: 1000, gw_micros: 900 },
    { cc_request_id: 'b', gw_id: 'g2', class: 'unpriced', cc_micros: null, gw_micros: 5000 },
    { cc_request_id: 'c', gw_id: 'g3', class: 'token_mismatch', cc_micros: 9000, gw_micros: 100 }] }])
  assert.deepEqual(rows.map(r => r.requestId), ['c', 'a', 'b'])
  assert.equal(rows[2].ccUsd, '—')
  assert.equal(rows[0].label, 'Tokens differ')
  assert.deepEqual(discrepancyRows(null), [])
  assert.equal(classCounts(null).length, 5)
})

test('jobText and reconcileError', () => {
  assert.match(jobText({ status: 'running' }), /Reconciling/)
  assert.match(jobText({ status: 'busy' }), /lock/)
  assert.match(jobText({ status: 'failed', error: 'reconcile_failed' }), /failed \(reconcile_failed\)/)
  assert.equal(jobText({ status: 'done', runs: [{ direction: 'outbound', verdict: 'ok' }, { direction: 'inbound', verdict: 'unknown', error: 'auth' }] }),
    'outbound: ok; inbound: unknown (auth)')
  assert.match(jobText({ status: 'done', runs: [] }), /no window was due/)
  assert.match(reconcileError({ status: 409, message: 'gateway_not_reconciled' }), /Turn on a direction/)
  assert.match(reconcileError({ status: 409, message: 'reconcile_running' }), /already running/)
  assert.match(reconcileError({ status: 503 }), /not available/)
})
