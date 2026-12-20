// Admin console > Model connections, server-rendered for every state: loading, error with retry, no roles, the six role cards (in force today
// vs stored, Recommended, Explain), no connection yet, a connection with its Test verdict, the guided setup (three doors, local discovery, the
// Rust refusal of a pasted secret, saved + Test), the bind check (refused with the reason), the small-model helper, and a read-only viewer.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { SCHEMA, BINDINGS } from './modelConnectionsFixtures.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

const CONNECTIONS = { connections: [
  { connection_id: 'mc_1', name: 'Local Ollama', provider: 'ollama', endpoint: 'http://localhost:11434', credential_ref: '', data_class: 'local', content_allowed: 'none', models: ['qwen2.5:3b'], cost_table: {}, enabled: true, last_test: { ok: true } },
  { connection_id: 'mc_2', name: 'Claude', provider: 'anthropic', endpoint: 'https://api.anthropic.com', credential_ref: 'env:ANTHROPIC_API_KEY', credential_resolves: false, data_class: 'third_party', content_allowed: 'none', models: ['claude-sonnet-5-5'], cost_table: {}, enabled: true, last_test: null },
], from_settings: [] }
const EXPLAINS = { judge: { recommendation: { tier: 'recommended', recommended: true, reason: 'A stronger model judges more reliably.' }, in_force: ['Judge: Scores sessions.', 'May be sent: metadata only (no content for a third party).'] },
  classifier: { recommendation: { tier: 'recommended', recommended: true, reason: 'A small model on your own hardware.' }, in_force: ['Classifier: kind of content.'] },
  compressor: { recommendation: { tier: 'n/a' }, in_force: ['Compressor: not bound. The deterministic path is used.'] } }
const COSTS = { judge: { known: false }, classifier: { known: true, reason: 'local_free', usd_per_day: 0 } }
const TRAFFIC = { requests_per_day: '100', avg_in_tokens: '1000', avg_out_tokens: '200' }

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { useStore } from ${P('store.js')}
import AccountModelConnections, { ModelConnectionsView } from ${P('pages', 'account', 'ModelConnections.jsx')}
import { SetupForm } from ${P('pages', 'account', 'models', 'ModelSetup.jsx')}
import { BindForm } from ${P('pages', 'account', 'models', 'ModelBind.jsx')}
import { SlmView, blankCost, blankFacts } from ${P('pages', 'account', 'models', 'ModelSlm.jsx')}
import { blankForm } from ${P('ds', 'modelConnections.js')}
Object.assign(useStore.getState(), { user: { username: 'bob', role: 'admin' }, catalogContext: { mode: 'local', role: 'admin', workspace_ui: true } })
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const J = ${JSON.stringify(JSON.stringify({ SCHEMA, BINDINGS, CONNECTIONS, EXPLAINS, COSTS, TRAFFIC }))}
const { SCHEMA, BINDINGS, CONNECTIONS, EXPLAINS, COSTS, TRAFFIC } = JSON.parse(J)
const full = { schema: SCHEMA, bindings: BINDINGS, connections: CONNECTIONS }
const base = { data: null, err: '', explains: EXPLAINS, costs: COSTS, traffic: TRAFFIC, setTraffic: noop, onUpdateCosts: noop, costBusy: false, onRetry: noop, bindRole: '', onBind: noop, reload: noop }
const V = over => R(<ModelConnectionsView {...base} {...over} />)
const prov = id => SCHEMA.providers.find(p => p.id === id)
const sf = (id, over = {}) => R(<SetupForm schema={SCHEMA} provider={prov(id)} form={blankForm(prov(id))} setForm={noop} discovery={null} errors={[]} saved={null} testResult={null} busy={false} canWrite
  onDiscoverLocal={noop} onSave={noop} onTest={noop} onDiscoverSaved={noop} {...over} />)
const conns = CONNECTIONS.connections.map(c => ({ value: c.connection_id, label: c.name + ' (' + c.data_class + ')', models: c.models }))
const bf = over => R(<BindForm schema={SCHEMA} choices={conns} form={{ role: 'judge', connection_id: 'mc_2', model: 'claude-sonnet-5-5', handling: '', spend_cap_usd_day: '', fallback_connection_id: '', fallback_model: '' }} setForm={noop}
  verdict={null} errors={[]} notice="" busy={false} canWrite onCheck={noop} onSave={noop} {...over} />)
const slm = over => R(<SlmView choices={conns} cost={blankCost()} setCost={noop} costResult={null} facts={blankFacts()} setFacts={noop} verdict={null} errors={[]} busy={false} onCost={noop} onAsk={noop} {...over} />)
const out = {
  page: R(<AccountModelConnections />),
  loading: V({}),
  error: V({ err: 'Model connections could not be read.' }),
  noRoles: V({ data: { ...full, schema: { ...SCHEMA, roles: [] } } }),
  full: V({ data: full }),
  noConns: V({ data: { ...full, connections: { connections: [] } } }),
  viewer: V({ data: { ...full, schema: { ...SCHEMA, can_write: false } } }),
  bindFor: V({ data: full, bindRole: 'compressor' }),
  results: V({ data: full, initial: { results: { mc_1: { ok: true, message: 'The connection works.', latency_bucket: 'fast' }, mc_2: { ok: false, message: 'The provider refused the key. Check the environment variable or file the credential points at.' } } } }),
  doors: V({ data: full, initial: { setup: { door: 'hosted_api' } } }),
  local: sf('ollama', { discovery: { models: [{ id: 'qwen2.5:3b', size_bytes: 1900000000, params_b: 3 }] } }),
  localNone: sf('ollama', { discovery: { models: [] } }),
  hosted: sf('anthropic'),
  hostedRefused: sf('anthropic', { errors: ['credential: That looks like a secret value. Store the key in an environment variable and enter env:NAME.'] }),
  bedrock: sf('bedrock'),
  own: sf('vllm'),
  saved: sf('ollama', { saved: { name: 'Local Ollama', connection_id: 'mc_1' }, testResult: { ok: true, message: 'The connection works.', latency_bucket: 'fast' } }),
  savedFail: sf('anthropic', { saved: { name: 'Claude', connection_id: 'mc_2' }, testResult: { ok: false, message: 'Could not connect. Check the endpoint and that the server is running.' } }),
  readOnlySetup: sf('anthropic', { canWrite: false }),
  bindRefused: bf({ verdict: { allow: false, code: 'third_party_no_content', reason: 'A third party model gets no content unless the connection allows it.' } }),
  bindAllowed: bf({ verdict: { allow: true, handling: 'redacted', warnings: [{ message: 'No daily spend cap is set for a third party model.' }] } }),
  bindStored: bf({ notice: 'Stored. Stored: recorded here, and applies when roles are switched on (coming).' }),
  bindFallback: bf({ form: { role: 'judge', connection_id: 'mc_2', model: 'claude-sonnet-5-5', handling: '', spend_cap_usd_day: '', fallback_connection_id: 'mc_1', fallback_model: '' } }),
  slmBlank: slm({}),
  slmKeep: slm({ verdict: { verdict: 'keep', reason: 'It saves more than it costs.', net_usd_per_use: 0.004 } }),
  slmNo: slm({ verdict: { verdict: 'not_worth_it', reason: 'Answers got worse with the small model.', net_usd_per_use: null } }),
  costKnown: slm({ costResult: { known: true, reason: 'priced', usd_per_day: 2.5 } }),
  costUnknown: slm({ costResult: { known: false } }),
}
console.log('@@' + JSON.stringify(out))
`

test('render: every state of Model connections', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-model-conn-'))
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
    const text = html => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/&amp;/g, '&').replace(/\s+/g, ' ').trim()
    const tag = (html, testid) => (html.match(new RegExp(`<[^>]*data-testid="${testid}"[^>]*>`)) || [''])[0]

    // loading, error with retry, no roles
    assert.match(h.page, /data-testid="models-loading"/)
    assert.match(h.loading, /aria-busy="true"/)
    assert.match(h.error, /data-testid="models-error"/); assert.match(h.error, /data-testid="models-retry"/)
    assert.match(text(h.error), /Model connections could not be read/)
    assert.doesNotMatch(h.error, /models-loading/)
    assert.match(h.noRoles, /data-testid="models-empty"/)

    // the six cards, in the schema order, with the in-force note and the stored note kept apart
    const ids = [...h.full.matchAll(/data-testid="role-card-([a-z]+)"/g)].map(m => m[1])
    assert.deepEqual(ids, ['upstream', 'judge', 'compressor', 'classifier', 'router', 'embedder'])
    assert.match(text(h.full), /In force today: the model each role uses right now/)
    assert.match(text(h.full), /Model in force claude-sonnet-5-5 on Judge \(from settings\)/)
    assert.match(text(h.full), /Decided by the settings CC_EVAL_JUDGE_MODEL, CC_EVAL_JUDGE_PROVIDER/)
    assert.match(text(h.full), /Data class third party/)
    assert.match(text(h.full), /May be sent Redacted: Text with secrets removed\./)
    assert.match(text(h.full), /Cost unknown: no price is set for this model/)
    assert.match(text(h.full), /Cost Free: runs on this machine/)
    assert.match(text(h.full), /Falls back to qwen2\.5:1\.5b/)
    assert.match(text(h.full), /Content not allowed/)
    assert.match(text(h.full), /A third party model gets no content unless the connection allows it\./)
    assert.match(tag(h.full, 'role-badge-judge'), /<span/); assert.match(text(h.full), /Judge In force|Judge Content not allowed Recommended/)
    assert.doesNotMatch(h.full, /data-testid="role-badge-compressor"/, 'n/a recommendation shows no badge')
    assert.match(h.full, /data-testid="role-unbound-compressor"/)
    assert.match(text(h.full), /Off until you turn it on; the plain path is used\./)
    assert.match(h.full, /data-testid="role-stored-compressor"/)
    assert.match(text(h.full), /Stored: recorded here, and applies when roles are switched on \(coming\)/)
    assert.doesNotMatch(h.full, /data-testid="role-stored-judge"/)
    // Explain in plain words
    assert.match(h.full, /<details[^>]*data-testid="role-explain-judge"/)
    assert.match(text(h.full), /Explain.*Judge: Scores sessions\..*May be sent: metadata only/)
    // the cost lines are an assumption the admin sets
    assert.match(h.full, /data-testid="traffic-requests_per_day"/)
    assert.match(text(h.full), /An assumption you set, not measured traffic/)
    // plain statement of what is and is not applied
    assert.match(text(h.full), /do not follow a stored binding yet/)

    // connections: empty state, rows with their Test button and verdict, never a key value
    assert.match(h.noConns, /data-testid="connections-empty"/)
    assert.match(text(h.noConns), /every role keeps following the settings that already exist/)
    assert.match(h.full, /data-testid="connection-test-mc_1"/)
    assert.match(text(h.full), /Credential: env:ANTHROPIC_API_KEY \(not set on this server\)/)
    assert.match(text(h.results), /Works: The connection works\. \(fast\)/)
    assert.match(text(h.results), /Did not work: The provider refused the key/)
    assert.match(h.results, /data-tone="ok"[^>]*data-testid="connection-result-mc_1"|data-testid="connection-result-mc_1"[^>]*data-tone="ok"/)

    // guided setup: three doors from the schema; nothing is chosen until one is picked
    const doors = [...h.full.matchAll(/data-testid="setup-door-([a-z_]+)"/g)].map(m => m[1])
    assert.deepEqual(doors, ['local_slm', 'hosted_api', 'own_endpoint'])
    assert.match(h.full, /role="radiogroup"/); assert.match(h.full, /data-testid="setup-pick"/)
    assert.match(tag(h.doors, 'setup-door-hosted_api'), /aria-checked="true"/)
    assert.match(h.doors, /data-testid="setup-provider"/)
    // local door: no credential field, endpoint prefilled, discovery button, model dropdown from the discovery
    assert.doesNotMatch(h.local, /setup-credential/)
    assert.match(h.local, /value="http:\/\/localhost:11434"/)
    assert.match(h.local, /data-testid="setup-discover-local"/)
    assert.match(h.local, /<select[^>]*id="setup-model"/); assert.match(text(h.local), /qwen2\.5:3b \(3B, 1\.9 GB\)/); assert.match(text(h.local), /Found 1 model\./)
    assert.match(text(h.localNone), /Nothing found\. Is the local server running\?/)
    assert.doesNotMatch(h.local, /setup-price-in/, 'a local model has no price fields')
    // hosted door: a credential REFERENCE field (never a secret), data class and content dropdowns from the schema
    assert.match(h.hosted, /<input[^>]*id="setup-credential"[^>]*placeholder="env:ANTHROPIC_API_KEY"/)
    assert.match(text(h.hosted), /A reference to where the key lives: env:NAME or file:\/path\. Never the key itself/)
    assert.match(h.hosted, /<select[^>]*id="setup-data-class"/); assert.match(h.hosted, /<select[^>]*id="setup-content-allowed"/)
    assert.match(text(h.hosted), /none: No content\./); assert.match(text(h.hosted), /redacted: Secrets removed\./); assert.match(text(h.hosted), /full: As it is\./)
    assert.deepEqual([...h.hosted.matchAll(/<option value="([a-z_]+)"[^>]*>third party/g)].map(m => m[1]), ['third_party'], 'a hosted provider offers only third party')
    assert.doesNotMatch(h.hosted.match(/<select[^>]*id="setup-data-class"[\s\S]*?<\/select>/)[0], /value="local"/)
    assert.match(h.hosted, /data-testid="setup-price-in"/)
    assert.match(text(h.hosted), /shown as unknown, never as zero/)
    assert.match(text(h.hostedRefused), /Not saved credential: That looks like a secret value\. Store the key in an environment variable and enter env:NAME\./)
    assert.match(h.hostedRefused, /data-testid="setup-errors"/)
    assert.match(h.bedrock, /data-testid="setup-extra-region"/)
    assert.match(h.own, /<input[^>]*id="setup-credential"/); assert.match(text(h.own), /Credential reference \(optional\)/)
    assert.match(h.own, /<option value="self_hosted" selected/)
    // save then Test: a visible words-only verdict
    assert.match(h.saved, /data-testid="setup-test"/); assert.match(text(h.saved), /Works: The connection works\. \(fast\)/)
    assert.match(text(h.saved), /No content and no key is shown/)
    assert.match(text(h.savedFail), /Did not work: Could not connect/)
    assert.match(tag(h.savedFail, 'setup-test-result'), /data-tone="error"/)
    assert.doesNotMatch(h.hosted, /data-testid="setup-test"/, 'Test appears once the connection is saved')
    // a viewer cannot save
    assert.match(tag(h.readOnlySetup, 'setup-save'), /disabled=""/); assert.match(text(h.readOnlySetup), /Only an administrator can save/)
    assert.doesNotMatch(h.viewer, /data-testid="role-bind-/)

    // bind a role
    assert.match(h.full, /data-testid="role-bind-judge"/)
    assert.match(h.bindFor, /<select[^>]*id="bind-role"[^>]*>[\s\S]*?<option value="compressor" selected/)
    assert.match(text(h.full), /Check first: nothing is written until you store/)
    assert.match(h.bindRefused, /data-tone="error"/)
    assert.match(text(h.bindRefused), /Refused: A third party model gets no content unless the connection allows it\./)
    assert.match(h.bindAllowed, /data-tone="ok"/)
    assert.match(text(h.bindAllowed), /Allowed\. The model may be sent: redacted\./); assert.match(text(h.bindAllowed), /No daily spend cap is set for a third party model\./)
    assert.match(text(h.bindStored), /applies when roles are switched on \(coming\)/)
    assert.match(h.bindFor, /data-testid="bind-check"/); assert.match(h.bindFor, /data-testid="bind-cap"/)
    assert.match(h.bindFallback, /<select[^>]*id="bind-fallback-model"|id="bind-fallback-model"/)
    assert.match(text(h.bindFallback), /Used when the first one fails\. It must pass the same data-handling check\./)
    assert.match(h.full, /data-testid="bind-stored"/); assert.match(text(h.full), /compressor: qwen2\.5:3b on mc_1/)

    // the small-model helper
    assert.match(h.slmBlank, /data-testid="cost-form"/); assert.match(h.slmBlank, /data-testid="slm-form"/)
    assert.match(text(h.slmBlank), /Leave a box blank when you do not know/)
    assert.match(text(h.slmKeep), /Keep it: it is worth it on this traffic\. It saves more than it costs\. Net < \$0\.01 per use\./)
    assert.match(text(h.slmNo), /Not worth it on your traffic\. Answers got worse with the small model\./)
    assert.match(text(h.costKnown), /About \$2\.50 a day at the traffic you entered/)
    assert.match(text(h.costUnknown), /Cost unknown: no price is set for this model/)

    // accessibility: every form control has a label tied by id; buttons that act on one row name it
    for (const html of [h.hosted, h.local, h.bindFor, h.slmBlank]) {
      for (const m of html.matchAll(/<(?:input|select)[^>]*\sid="([^"]+)"/g)) assert.match(html, new RegExp(`<label[^>]*for="${m[1]}"`), `no label for ${m[1]}`)
    }
    assert.match(h.full, /aria-label="Test Local Ollama"/)
    assert.doesNotMatch(h.full, /sk-ant|api[_-]?key=/i)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
