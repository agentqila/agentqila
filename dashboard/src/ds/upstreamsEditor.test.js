// Models of the upstreams editor (docs/handoff/upstreams-editor): form round trip, table edits, issue sentences, the
// restart-required state, the test result's meaning.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  formFromRow, rowFromForm, withRow, withoutRow, rowList, diffView, saveBlock, issueSentence, idProblem, proxyState,
  testView, uncoveredFamilies, sendError, familyRows, defaultForRows, timeoutKeys, rowSuggestions,
} from './upstreamsEditor.js'
// What GET /api/connect/upstreams/config sends as `options` (from cc-policy upstreams::field_options).
const OPTS = { family: ['anthropic', 'openai_responses', 'openai_chat'], default_for: ['anthropic', 'openai_responses', 'openai_chat'],
  wire: { anthropic: 'anthropic', openai_responses: 'openai', openai_chat: 'openai' }, timeouts: ['connect', 'header', 'idle', 'overall'],
  timeout_max: 86400, key_env: { anthropic: 'ANTHROPIC_API_KEY', openai_responses: 'OPENAI_API_KEY', openai_chat: 'OPENAI_API_KEY' },
  bases: [{ base: 'https://api.anthropic.com', family: 'anthropic', provider: 'anthropic' }, { base: 'https://api.openai.com/v1', family: 'openai_chat', provider: 'openai' }] }

const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic', default_for: ['anthropic'] }
const O = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses', default_for: ['openai_responses'], key: { env: 'OPENAI_API_KEY' }, timeouts: { connect: 5 } }

test('a row survives the form unchanged', () => {
  for (const r of [A, O, { ...A, enabled: false, refs: { team: { env: 'TEAM_KEY' } } }]) assert.deepEqual(rowFromForm(formFromRow(r)), r)
})

test('a file reference is kept as written (so the validator refuses it), never silently dropped', () => {
  const r = { ...A, key: { file: 'C:/k.txt' }, refs: { t: { file: 'C:/t.txt' } } }
  assert.deepEqual(rowFromForm(formFromRow(r)), r)
})

test('table edits: replace, append, delete, last row removes the table', () => {
  const t = { upstreams: [A] }
  assert.deepEqual(withRow(t, 'openai', O).upstreams.map((r) => r.id), ['anthropic', 'openai'])
  assert.equal(withRow(t, 'anthropic', { ...A, enabled: false }).upstreams[0].enabled, false)
  assert.deepEqual(withoutRow({ upstreams: [A, O] }, 'anthropic'), { upstreams: [O] })
  assert.equal(withoutRow(t, 'anthropic'), null)
  assert.equal(withRow(null, 'a', A).upstreams.length, 1)
  assert.equal(t.upstreams.length, 1)
})

test('list, diff, save reasons, ids, uncovered families', () => {
  const rows = rowList({ content: { upstreams: [A, O] }, rows: [{ id: 'anthropic', host: 'api.anthropic.com', refusal: null }, { id: 'openai', host: 'api.openai.com', refusal: 'provider_excluded' }] })
  assert.equal(rows[1].key, 'env OPENAI_API_KEY')
  assert.equal(rows[1].refusal, 'provider_excluded')
  assert.equal(rows[0].key, 'by family')
  assert.equal(diffView({ upstreams: [A] }, { upstreams: [A] }, 'anthropic').changed, false)
  assert.equal(diffView({ upstreams: [A] }, { upstreams: [A, O] }, 'openai').old, '(none)')
  assert.equal(saveBlock({ canConfig: true, envFileInUse: false, validation: { ok: true }, saving: false, changed: true }), '')
  assert.match(saveBlock({ canConfig: true, envFileInUse: true, validation: null, saving: false, changed: true }), /CC_UPSTREAMS_FILE/)
  assert.equal(idProblem('default', []), 'default is reserved')
  assert.equal(idProblem('openai', ['openai']), 'That id is already used')
  assert.deepEqual(uncoveredFamilies({ upstreams: [A, O] }, OPTS.default_for), ['openai_chat'])
  assert.deepEqual(uncoveredFamilies({ upstreams: [A, O] }), [])  // no list from the API: nothing claimed
})

// ---- enumerated inputs (plan 2026-11-12): lists from the API, unknown values kept and flagged ----
test('family and default_for come from the API; other-wire families are disabled; unknown values are kept', () => {
  assert.deepEqual(familyRows(OPTS, 'anthropic').map((r) => r.value), ['anthropic', 'openai_responses', 'openai_chat'])
  const odd = formFromRow({ ...A, family: 'gemini_x', default_for: ['gemini_x'] }, OPTS)
  assert.equal(odd.family, 'gemini_x')
  assert.ok(familyRows(OPTS, odd.family).find((r) => r.value === 'gemini_x').unknown)
  assert.deepEqual(rowFromForm(odd), { ...A, family: 'gemini_x', default_for: ['gemini_x'] })
  const d = defaultForRows(OPTS, 'anthropic', ['anthropic', 'gemini_x'])
  assert.equal(d.find((r) => r.value === 'openai_chat').reason, 'another wire API than anthropic')
  assert.ok(!d.find((r) => r.value === 'anthropic').reason)
  assert.ok(d.find((r) => r.value === 'gemini_x').unknown && d.find((r) => r.value === 'gemini_x').checked)
  assert.equal(formFromRow({ id: 'n' }, OPTS).family, 'anthropic')
  assert.deepEqual(timeoutKeys(OPTS), ['connect', 'header', 'idle', 'overall'])
  const t = { ...A, timeouts: { connect: 5, warmup: 2 } }
  assert.deepEqual(rowFromForm(formFromRow(t, OPTS)), t)  // an unknown timeout key survives
  assert.deepEqual(rowSuggestions({ suggest: 'bases' }, OPTS, 'anthropic'), ['https://api.anthropic.com'])
  assert.deepEqual(rowSuggestions({ suggest: 'key_env' }, OPTS, 'openai_chat'), ['OPENAI_API_KEY'])
})

test('a row prompt round-trips and an empty one is left out', () => {
  const p = { ...A, prompt: 'greeter@production' }
  assert.equal(formFromRow(p, OPTS).prompt, 'greeter@production')
  assert.deepEqual(rowFromForm(formFromRow(p, OPTS)), p)
  assert.deepEqual(rowFromForm({ ...formFromRow(p, OPTS), prompt: '  ' }), A)
  assert.equal(formFromRow(A, OPTS).prompt, '')
  assert.match(issueSentence({ code: 'bad_prompt', index: 0 }, [A]), /^Row anthropic has a registry prompt that is not name@label/)
})

test('issue sentences name the row', () => {
  assert.match(issueSentence({ code: 'private_host', index: 1 }, [A, O]), /^Row openai points at a private/)
  assert.match(issueSentence({ code: 'no_upstreams', index: null }), /^The table has no rows/)
  assert.match(issueSentence({ code: 'zzz', index: 0 }, []), /refused \(zzz\)/)
  assert.match(sendError(422, { error: 'row_refused', refusal: 'unsupported_provider' }), /not a known provider/)
  assert.match(issueSentence({ code: 'env_ref_not_allowed', index: 0 }, [A]), /could expose an internal secret: use a provider key variable such as OPENAI_API_KEY/)
  assert.match(sendError(429, { error: 'row_rate_limited' }), /10 seconds/)
})

test('restart required: saved table not yet in the proxy, routed mode stated plainly', () => {
  assert.equal(proxyState({ exists: false, proxy: { mode: 'single' } }).restart, false)
  assert.match(proxyState({ exists: false, proxy: { mode: 'single' } }).text, /Routed mode is OFF/)
  assert.equal(proxyState({ exists: true, proxy: { mode: 'single' } }).restart, true)
  assert.equal(proxyState({ exists: true, proxy: { mode: 'routed', applied: false } }).restart, true)
  assert.equal(proxyState({ exists: true, proxy: { mode: 'routed', applied: true } }).restart, false)
  assert.equal(proxyState({ exists: false, proxy: { mode: 'routed' } }).restart, true)
  assert.equal(proxyState({ exists: true, proxy: { mode: 'unknown' } }).restart, false)
  assert.equal(proxyState({ env_file_in_use: true, proxy: { mode: 'routed' } }).restart, false)
})

test('test result rows explain each field', () => {
  const v = testView({ reachable: true, tls: 'ok', http_status_class: '4xx', latency_ms: 120, error_class: null })
  assert.deepEqual(v.map((r) => r[0]), ['Reachable', 'TLS', 'HTTP status', 'Latency'])
  assert.match(v[2][2], /normal without credentials/)
  const w = testView({ reachable: false, tls: 'failed', http_status_class: null, latency_ms: 3, error_class: 'refused_address' })
  assert.match(w[0][2], /not contacted/)
  assert.equal(w[4][1], 'refused_address')
})

test('providers: one merged row per provider with Running / Saved, applies at next restart / Not running', async () => {
  const m = await import('./upstreamsEditor.js')
  const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic', default_for: ['anthropic'] }
  const O = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses' }
  const N = { id: 'newone', base: 'https://api.openai.com', family: 'openai_responses' }
  const B = { id: 'bad', base: 'https://x.example', family: 'openai_responses' }
  const cfg = { exists: true, content: { upstreams: [A, { ...O, enabled: false }, N, B] }, proxy: { mode: 'routed', applied: false },
    rows: [{ id: 'anthropic', host: 'api.anthropic.com' }, { id: 'openai', host: 'api.openai.com' }, { id: 'newone', host: 'api.openai.com' },
      { id: 'bad', host: 'x.example', refusal: 'unsupported_provider' }] }
  const routing = { mode: 'routed', upstreams: [
    { id: 'anthropic', family: 'anthropic', host: 'api.anthropic.com', enabled: true, circuit: 'closed' },
    { id: 'openai', family: 'openai_responses', host: 'api.openai.com', enabled: true, circuit: 'open', last_error_class: 'timeout' },
    { id: 'gone', family: 'openai_chat', host: 'api.openai.com', enabled: true, circuit: 'closed' }] }
  const clients = [{ id: 'claude_code', upstream: 'anthropic' }, { id: 'codex', upstream: 'openai' }]
  const rows = m.providerRows({ cfg, routing, clients })
  const by = Object.fromEntries(rows.map((r) => [r.id, r]))
  assert.deepEqual(rows.map((r) => r.id), ['anthropic', 'openai', 'newone', 'bad', 'gone'])
  assert.equal(by.anthropic.state.text, 'Running'); assert.equal(by.anthropic.status, 'On · healthy')
  assert.equal(by.anthropic.usedBy, 'claude_code, default for anthropic')
  assert.equal(by.openai.state.text, 'Saved, applies at next restart')  // disabled in the file, still running
  assert.equal(by.openai.status, 'On · failing (last error: timeout)'); assert.equal(by.openai.usedBy, 'codex')
  assert.equal(by.newone.state.key, 'pending')  // new
  assert.equal(by.bad.state.key, 'not_running'); assert.match(by.bad.state.text, /^Not running: the host is not a known provider/)
  assert.equal(by.gone.state.text, 'Saved, applies at next restart: removed from the saved table, still running')
  assert.equal(m.pendingLine(rows), m.PENDING_LINE)
  // absent although the proxy runs the saved table: not running
  const applied = m.providerRows({ cfg: { ...cfg, content: { upstreams: [A, N] }, proxy: { mode: 'routed', applied: true } }, routing: { mode: 'routed', upstreams: [routing.upstreams[0]] } })
  assert.equal(applied[1].state.text, 'Not running: the proxy did not load it')
  // the proxy refused a row it reports
  const refused = m.providerRows({ cfg: { ...cfg, content: { upstreams: [A] } }, routing: { mode: 'routed', upstreams: [{ ...routing.upstreams[0], refusal: 'provider_excluded' }] } })
  assert.equal(refused[0].state.text, 'Not running: the install switched this provider off')
})

test('providers: nothing pending shows no line; viewer sees the running rows; proxy down is not known', async () => {
  const m = await import('./upstreamsEditor.js')
  const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic' }
  const routing = { mode: 'routed', upstreams: [{ id: 'anthropic', family: 'anthropic', host: 'api.anthropic.com', enabled: true, circuit: 'closed' }] }
  const same = m.providerRows({ cfg: { exists: true, content: { upstreams: [A] }, rows: [{ id: 'anthropic', host: 'api.anthropic.com' }], proxy: { mode: 'routed', applied: true } }, routing })
  assert.equal(same[0].state.key, 'running'); assert.equal(m.pendingLine(same), '')
  const viewer = m.providerRows({ cfg: null, routing })
  assert.equal(viewer.length, 1); assert.equal(viewer[0].state.text, 'Running'); assert.equal(m.pendingLine(viewer), '')
  const down = m.providerRows({ cfg: { exists: true, content: { upstreams: [A] }, rows: [] }, routing: { mode: 'unknown' } })
  assert.equal(down[0].state.key, 'unknown'); assert.equal(m.pendingLine(down), '')
  // single mode with a saved table: every saved row waits for the restart
  const single = m.providerRows({ cfg: { exists: true, content: { upstreams: [A] }, rows: [] }, routing: { mode: 'single' } })
  assert.equal(single[0].state.key, 'pending')
})

test('Sends to cell: healthy, pending restart, refused, failing with last error, default', async () => {
  const m = await import('./upstreamsEditor.js')
  const A = { id: 'anthropic', base: 'https://api.anthropic.com', family: 'anthropic', default_for: ['anthropic'] }
  const O = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses', default_for: ['openai_responses'] }
  const C = { id: 'chatgpt', base: 'https://chatgpt.com/backend-api/codex', family: 'openai_responses', enabled: false }
  const B = { id: 'bad', base: 'https://x.example', family: 'openai_responses' }
  const cfg = { exists: true, content: { upstreams: [A, O, C, B] }, proxy: { mode: 'routed', applied: false },
    rows: [{ id: 'anthropic', host: 'api.anthropic.com' }, { id: 'openai', host: 'api.openai.com' }, { id: 'chatgpt', host: 'chatgpt.com' }, { id: 'bad', host: 'x.example', refusal: 'unsupported_provider' }] }
  const routing = { mode: 'routed', upstreams: [
    { id: 'anthropic', family: 'anthropic', host: 'api.anthropic.com', enabled: true, circuit: 'closed' },
    { id: 'openai', family: 'openai_responses', host: 'api.openai.com', enabled: true, circuit: 'open', last_error_class: 'timeout' },
    { id: 'chatgpt', family: 'openai_responses', host: 'chatgpt.com', enabled: true, circuit: 'closed' }] }
  const p = m.providerRows({ cfg, routing })
  assert.deepEqual(m.sendsTo('anthropic', p), { text: 'anthropic · api.anthropic.com · healthy', badge: '', title: '', tone: 'plain' })
  const o = m.sendsTo('openai', p)
  assert.equal(o.text, 'openai · api.openai.com · failing'); assert.equal(o.title, 'Last error: timeout'); assert.equal(o.tone, 'bad')
  const c = m.sendsTo('chatgpt', p)  // disabled in the file, still running
  assert.equal(c.text, 'chatgpt · chatgpt.com · healthy'); assert.equal(c.badge, 'applies at restart')
  const b = m.sendsTo('bad', p)
  assert.match(b.text, /^bad · x\.example · not running: the host is not a known provider/); assert.equal(b.tone, 'bad')
  assert.equal(m.sendsTo('', p).text, 'default (anthropic: anthropic; openai_responses: openai)')
  assert.equal(m.sendsTo(null, []).text, 'default')
})

test('allowed paths: the closed list comes from the options; set paths round-trip; empty keeps the built-in list', async () => {
  const m = await import('./upstreamsEditor.js')
  const options = { paths: ['/v1/responses', '/v1/responses/compact', '/v1/alpha/search'] }
  assert.ok(m.ROW_FIELDS.some((f) => f.key === 'paths' && f.opt === 'paths' && f.accountOnly))
  assert.deepEqual(m.pathsRows(options, ['/v1/alpha/search']).map((r) => r.value ?? r.id ?? r.label).length, 3)
  const row = { id: 'chatgpt', base: 'https://chatgpt.com/backend-api/codex', family: 'openai_responses', paths: ['/v1/responses'] }
  assert.deepEqual(m.rowFromForm(m.formFromRow(row, options)).paths, ['/v1/responses'])
  assert.equal('paths' in m.rowFromForm(m.formFromRow({ ...row, paths: undefined }, options)), false)
})
