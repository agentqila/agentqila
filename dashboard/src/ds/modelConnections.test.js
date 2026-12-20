import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ADMIN_PAGES, ADMIN_GROUPS, adminSections } from './adminLayout.js'
import { SCHEMA, BINDINGS } from './modelConnectionsFixtures.js'
import { IN_FORCE_NOTE, STORED_NOTE, bindBody, blankForm, connectionBody, connectionChoices, connectionRow, costBody, costLine, discoveryWords, doorProviders,
  errorLines, fallbackLine, formFields, handlingLine, modelOptions, recommendBadge, roleCards, roleStatus, slmBody, slmWords, sourceLine, testWords, verdictWords } from './modelConnections.js'

// The pure side of Admin > Model connections. The schema below is the shape of GET /api/models/schema (Rust, cc-models presets.rs); the page
// owns no option list, so every dropdown is derived from it.
test('the page is one row of the Admin console group Connections, scoped, in shared and local modes only', () => {
  const g = ADMIN_GROUPS.find(x => x.id === 'connections')   // was Integrations and identity until the 2026-12-13 setup-order regroup
  assert.ok(g.pages.includes('model-connections'))
  const p = ADMIN_PAGES['model-connections']
  assert.equal(p.label, 'Model connections'); assert.equal(p.scope, 'workspace'); assert.equal(p.shared, '/account/models'); assert.equal(p.local, '/account/models'); assert.equal(p.plain, undefined)
  assert.ok(adminSections('shared').flatMap(s => s.items).some(i => i.to === '/account/models' && i.scope === 'Workspace'))
  assert.ok(!adminSections('plain').flatMap(s => s.items).some(i => i.to === '/account/models'))
})

test('the page is registered as a route (Classic and Modern share it), has its purpose text, and the Rust feature map owns its routes', () => {
  const app = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
  assert.match(app, /path="models" element=\{<AccountModelConnections \/>\}/)
  assert.match(readFileSync(new URL('./pageWhy.js', import.meta.url), 'utf8'), /'\/account\/models': P\(/)
  const rs = readFileSync(new URL('../../../crates/cc-policy/src/features.rs', import.meta.url), 'utf8')
  assert.match(rs, /row\("model_connections", "Model connections and roles", "Platform"\)/)
})

test('in force vs stored: the words are fixed and never claim the stored binding applies', () => {
  assert.match(IN_FORCE_NOTE, /In force today/)
  assert.match(STORED_NOTE, /applies when roles are switched on \(coming\)/)
  assert.match(STORED_NOTE, /do not follow a stored binding yet/)
})

test('sourceLine names the deciding setting; handlingLine uses the schema words', () => {
  assert.equal(sourceLine(BINDINGS.in_force[0]), 'Decided by the settings CC_EVAL_JUDGE_MODEL, CC_EVAL_JUDGE_PROVIDER')
  assert.equal(sourceLine(BINDINGS.in_force[2]), 'Decided by the setting CC_UPSTREAM')
  assert.match(sourceLine(BINDINGS.in_force[1]), /built-in default/)
  assert.equal(handlingLine('redacted', SCHEMA), 'Redacted: Text with secrets removed.')
  assert.equal(handlingLine('metadata_only', SCHEMA), 'Metadata only: Counts and ids only.')
})

test('costLine: unknown is unknown, local is free, a price becomes money for the assumed traffic', () => {
  assert.match(costLine({ known: false }), /unknown/)
  assert.match(costLine(null), /not estimated/)
  assert.match(costLine({ known: true, reason: 'local_free', usd_per_day: 0 }), /Free/)
  assert.equal(costLine({ known: true, reason: 'priced', usd_per_day: 1.234 }), 'About $1.23 a day at the traffic you entered')
  assert.match(costLine({ known: true, reason: 'priced', usd_per_day: 0.001 }), /< \$0\.01/)
})

test('costBody: the in-force connection and the traffic the admin entered; blanks become 0', () => {
  const b = costBody({ model: 'm' }, { name: 'c' }, { requests_per_day: '50', avg_in_tokens: '', avg_out_tokens: '10' })
  assert.deepEqual(b, { connection: { name: 'c' }, model: 'm', requests_per_day: 50, avg_in_tokens: 0, avg_out_tokens: 10 })
})

test('fallbackLine and recommendBadge follow the Rust answers', () => {
  assert.equal(fallbackLine({ fallback: { model: 'small' } }, SCHEMA.roles[1]), 'Falls back to small')
  assert.match(fallbackLine(null, SCHEMA.roles[2]), /never blocked/)
  assert.match(fallbackLine(null, SCHEMA.roles[1]), /no score/)
  assert.match(fallbackLine(null, SCHEMA.roles[0]), /sees the error/)
  assert.deepEqual(recommendBadge({ tier: 'recommended', recommended: true, reason: 'r' }), { text: 'Recommended', tone: 'ok', reason: 'r' })
  assert.equal(recommendBadge({ tier: 'not_recommended', recommended: false, reason: 'r' }).text, 'Not recommended')
  assert.equal(recommendBadge({ tier: 'n/a' }), null)
  assert.equal(recommendBadge(null), null)
})

test('roleStatus: bound and allowed, bound but content refused, not bound', () => {
  assert.equal(roleStatus(BINDINGS.in_force[1], SCHEMA.roles[3]).text, 'In force')
  const refused = roleStatus(BINDINGS.in_force[0], SCHEMA.roles[1])
  assert.equal(refused.text, 'Content not allowed'); assert.match(refused.detail, /third party/)
  assert.match(roleStatus(null, SCHEMA.roles[2]).detail, /Off until you turn it on/)
})

test('roleCards: six cards in the schema order; a stored binding is labelled stored and never as in force', () => {
  const cards = roleCards(SCHEMA, BINDINGS, { judge: { recommendation: { tier: 'recommended', recommended: true, reason: 'x' }, in_force: ['Judge: ...'] } }, { judge: { known: false } })
  assert.deepEqual(cards.map(c => c.id), ['upstream', 'judge', 'compressor', 'classifier', 'router', 'embedder'])
  const judge = cards[1]
  assert.equal(judge.model, 'claude-sonnet-5-5'); assert.equal(judge.connectionName, 'Judge (from settings)'); assert.equal(judge.dataClass, 'third party')
  assert.equal(judge.badge.text, 'Recommended'); assert.deepEqual(judge.explain, ['Judge: ...']); assert.match(judge.cost, /unknown/)
  assert.equal(cards[0].model, 'The client chooses the model per request.')
  assert.match(cards[0].cost, /client chooses/)
  const comp = cards[2]
  assert.equal(comp.binding, null); assert.equal(comp.status.text, 'Not bound')
  assert.match(comp.stored.text, /applies when roles are switched on \(coming\)/)
  assert.equal(cards[3].stored, null)
  assert.equal(roleCards(null, null).length, 0)
})

test('doorProviders and the guided form come from the schema', () => {
  assert.deepEqual(doorProviders(SCHEMA, 'hosted_api').map(p => p.id), ['anthropic', 'bedrock'])
  assert.deepEqual(doorProviders(SCHEMA, 'nope'), [])
  const f = blankForm(SCHEMA.providers[2])
  assert.deepEqual(f.extra, { region: '' }); assert.equal(f.data_class, 'third_party'); assert.equal(f.content_allowed, 'none')
  assert.equal(blankForm(SCHEMA.providers[0]).endpoint, 'http://localhost:11434')
  const ff = formFields(SCHEMA.providers[1])
  assert.equal(ff.credential, 'required'); assert.deepEqual(ff.classes, ['third_party']); assert.equal(ff.hosted, true)
  assert.equal(formFields(SCHEMA.providers[0]).credential, 'none')
})

test('connectionBody sends the credential as typed (a reference), omits blanks, and prices every model; the UI never judges the value', () => {
  const form = { ...blankForm(SCHEMA.providers[1]), name: ' Claude ', credential: ' env:ANTHROPIC_API_KEY ', models: ['claude-sonnet-5-5'], price_in: '3', price_out: '15' }
  assert.deepEqual(connectionBody(form), { name: 'Claude', provider: 'anthropic', endpoint: 'https://api.anthropic.com', data_class: 'third_party', content_allowed: 'none',
    models: ['claude-sonnet-5-5'], credential: 'env:ANTHROPIC_API_KEY', cost_table: { 'claude-sonnet-5-5': { price_in: 3, price_out: 15 } } })
  const local = connectionBody({ ...blankForm(SCHEMA.providers[0]), name: 'Local', models: ['qwen2.5:3b'] })
  assert.ok(!('credential' in local)); assert.ok(!('cost_table' in local))
  // a pasted secret is sent unchanged so the Rust core refuses it and the page shows that wording
  assert.equal(connectionBody({ ...form, credential: 'sk-ant-api03-notarealkey' }).credential, 'sk-ant-api03-notarealkey')
  const br = connectionBody({ ...blankForm(SCHEMA.providers[2]), name: 'B', credential: 'env:AWS_PROFILE', extra: { region: 'eu-west-1' } })
  assert.equal(br.region, 'eu-west-1')
})

test('errorLines shows the Rust refusal wording unchanged', () => {
  const r = { error: 'invalid_connection', errors: [{ field: 'credential', code: 'secret_value_not_allowed', message: 'That looks like a secret value. Store the key in an environment variable and enter env:NAME.' }] }
  assert.deepEqual(errorLines(r), ['credential: That looks like a secret value. Store the key in an environment variable and enter env:NAME.'])
  assert.deepEqual(errorLines({ message: 'a connection with that name already exists here' }), ['a connection with that name already exists here'])
  assert.deepEqual(errorLines(null), [])
})

test('testWords: words only, never a reply or a key; failure says what to check', () => {
  assert.deepEqual(testWords({ ok: true, message: 'The connection works.', latency_bucket: 'fast' }), { tone: 'ok', text: 'Works: The connection works. (fast)' })
  const bad = testWords({ ok: false, message: 'The provider refused the key. Check the environment variable or file the credential points at.' })
  assert.equal(bad.tone, 'error'); assert.match(bad.text, /^Did not work: The provider refused the key/)
  assert.equal(testWords(null).text, 'Not tested yet')
})

test('discovery: model dropdown options with sizes, and plain words for found, none and unsupported', () => {
  const d = { models: [{ id: 'qwen2.5:3b', size_bytes: 1900000000, params_b: 3 }, { id: 'llama3.2' }] }
  assert.deepEqual(modelOptions(d), [{ value: 'qwen2.5:3b', label: 'qwen2.5:3b (3B, 1.9 GB)' }, { value: 'llama3.2', label: 'llama3.2' }])
  assert.equal(discoveryWords(d), 'Found 2 models.')
  assert.match(discoveryWords({ models: [] }), /Nothing found.*Nothing is scanned/)
  assert.match(discoveryWords({ models: [], supported: false }), /type the model names/)
  assert.deepEqual(modelOptions(null), [])
})

test('connectionChoices and connectionRow: the credential reference is shown, never a value', () => {
  const list = { connections: [{ connection_id: 'mc_1', name: 'Local', data_class: 'local', models: ['qwen2.5:3b'], provider: 'ollama', credential_ref: '', last_test: { ok: true } },
    { connection_id: 'mc_2', name: 'Claude', data_class: 'third_party', models: [], provider: 'anthropic', credential_ref: 'env:ANTHROPIC_API_KEY', credential_resolves: false, last_test: { ok: false } }] }
  assert.deepEqual(connectionChoices(list).map(c => c.label), ['Local (local)', 'Claude (third party)'])
  const r = connectionRow(list.connections[1], SCHEMA)
  assert.equal(r.credential, 'env:ANTHROPIC_API_KEY (not set on this server)'); assert.equal(r.provider, 'Anthropic'); assert.equal(r.lastTest, 'Last test failed')
  assert.equal(connectionRow(list.connections[0], SCHEMA).credential, 'none needed')
})

test('bind check: the body leaves out blanks; a refusal reads as the reason from the core, an allow lists its warnings', () => {
  const body = bindBody({ role: 'judge', connection_id: 'mc_2', model: 'm', handling: '', spend_cap_usd_day: '5', fallback_connection_id: 'mc_1', fallback_model: 'q' })
  assert.deepEqual(body, { role: 'judge', connection_id: 'mc_2', model: 'm', spend_cap_usd_day: 5, fallback: { connection_id: 'mc_1', model: 'q' } })
  assert.deepEqual(bindBody({ role: 'judge', connection_id: 'a', model: 'b', spend_cap_usd_day: '' }), { role: 'judge', connection_id: 'a', model: 'b' })
  const refused = verdictWords({ allow: false, code: 'third_party_no_content', reason: 'A third party model gets no content unless the connection allows it.' })
  assert.equal(refused.tone, 'error'); assert.match(refused.headline, /^Refused: A third party model gets no content/)
  const ok = verdictWords({ allow: true, handling: 'redacted', warnings: [{ message: 'No daily spend cap is set for a third party model.' }] })
  assert.equal(ok.headline, 'Allowed. The model may be sent: redacted.'); assert.deepEqual(ok.warnings, ['No daily spend cap is set for a third party model.'])
  assert.equal(verdictWords(null), null)
})

test('slm helper: blanks stay out of the body so the core says it needs more; the three verdicts read in plain language', () => {
  assert.deepEqual(slmBody({ samples: '60', saved_tokens: '120', latency_ms: '', cost_usd: '0', quality_delta: '-0.01', upstream_price_in_per_mtok: ' ' }), { samples: 60, saved_tokens: 120, cost_usd: 0, quality_delta: -0.01 })
  assert.match(slmWords({ verdict: 'keep', reason: 'It saves more than it costs.', net_usd_per_use: 0.002 }).text, /^Keep it: it is worth it on this traffic\. It saves more than it costs\. Net < \$0\.01 per use\.$/)
  const no = slmWords({ verdict: 'not_worth_it', reason: 'Answers got worse with the small model.', net_usd_per_use: null })
  assert.equal(no.tone, 'warn'); assert.equal(no.text, 'Not worth it on your traffic. Answers got worse with the small model.')
  assert.match(slmWords({ verdict: 'insufficient_data', reason: 'Not enough sampled uses to judge yet.' }).text, /^Not enough information yet\./)
  assert.equal(slmWords(null), null)
})

test('no second "judge model" setting: the page only ever uses the words Model connection and Model role', () => {
  const src = ['../pages/account/ModelConnections.jsx', '../pages/account/models/RoleCards.jsx', '../pages/account/models/ModelSetup.jsx', '../pages/account/models/ModelBind.jsx',
    '../pages/account/models/ModelSlm.jsx', '../pages/account/models/ConnectionsList.jsx'].map(f => readFileSync(new URL(f, import.meta.url), 'utf8')).join('\n')
  assert.doesNotMatch(src, /judge model|upstream setting|classifier setting|backend/i)
  // no option list is written into the page: fixed sets come from the schema
  assert.doesNotMatch(src, /'third_party'\s*,\s*'self_hosted'|\['none', 'redacted', 'full'\]/)
})
