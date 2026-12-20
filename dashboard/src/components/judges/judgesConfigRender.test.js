// Server-render test of the judge definition editor and the governance panel: every fixed set is a dropdown or checkbox group built
// from the schema's `config` (zz values prove nothing is hard-coded), unavailable actions are shown disabled with their reason, a
// model-free kind hides the prompt and model, and stage buttons follow the stage, permissions and the author-cannot-approve rule.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import JudgeConfigFields from ${P('components', 'judges', 'JudgeConfigFields.jsx')}
import { JudgeGovernance, JudgeDryRun, JudgeForecast } from ${P('components', 'judges', 'JudgeTools.jsx')}
import JudgePolicyPanel from ${P('components', 'judges', 'JudgePolicyPanel.jsx')}
import { JudgeFields } from ${P('components', 'judges', 'JudgesPage.jsx')}
import { blankConfig, configFromBody } from ${P('components', 'judges', 'judgesConfigLogic.js')}
import { SCHEMA } from ${P('components', 'judges', 'judgesFixture.js')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const S = { ...SCHEMA, config: { kinds: ['llm', 'zz_kind'], check_types: ['zz_check'], check_targets: ['zz_target'], contains_operators: ['any'], length_units: ['chars'], regex_musts: ['match'],
  run_modes: ['live'], result_storage: ['zz_store'], failure_policies: ['zz_policy'], actions: [{ id: 'flag', available: true, reason: '' }, { id: 'zz_block', available: false, reason: 'no inline path yet' }],
  modes: [{ id: 'async', available: true, reason: '' }, { id: 'zz_sync', available: false, reason: 'nope' }], models: [{ provider: 'anthropic', model: 'zz-model', price_in_per_mtok: 1, price_out_per_mtok: 5 }],
  defaults: { pass_threshold: 0.5, timeout_ms: 30000, retries: 2 }, limits: {} } }
const cfg = (kind) => ({ ...blankConfig(S), kind })
const v = (n, stage, extra) => ({ version: n, state: stage === 'draft' || stage === 'in_review' ? 'draft' : 'published', stage, created_by: 'alice', edited_by: 'alice', body_hash: 'abcdef012345', ...extra })
const J = { judge_id: 'j_1', slug: 'helpful', scope_kind: 'workspace', active_version: 1 }
const out = {
  llm: R(<JudgeConfigFields schema={S} cfg={cfg('llm')} setCfg={noop} />),
  check: R(<JudgeConfigFields schema={S} cfg={cfg('deterministic')} setCfg={noop} />),
  webhook: R(<JudgeConfigFields schema={S} cfg={cfg('webhook')} setCfg={noop} />),
  legacy: R(<JudgeConfigFields schema={S} cfg={configFromBody({ prompt: 'x' }, S)} setCfg={noop} />),
  readonly: R(<JudgeConfigFields schema={S} cfg={cfg('llm')} setCfg={noop} disabled />),
  fieldsLlm: R(<JudgeFields schema={{ ...S, providers: ['default'], scales: ['binary'], evidence: ['input'] }} form={{ prompt: 'p', evidence: [], provider: 'default', model: '', scale: 'binary', labels: [], price_in: '', price_out: '', cfg: cfg('llm') }} setForm={noop} />),
  fieldsCheck: R(<JudgeFields schema={{ ...S, providers: ['default'], scales: ['binary'], evidence: ['input'] }} form={{ prompt: '', evidence: [], provider: 'default', model: '', scale: 'binary', labels: [], price_in: '', price_out: '', cfg: cfg('deterministic') }} setForm={noop} />),
  govReview: R(<JudgeGovernance judge={J} versions={[v(2, 'in_review'), v(1, 'active', { approved_by: 'bob' })]} you={{ canAuthor: true, canApprove: true, you: 'alice' }} onChanged={noop} />),
  govOther: R(<JudgeGovernance judge={J} versions={[v(2, 'in_review')]} you={{ canAuthor: false, canApprove: true, you: 'bob' }} onChanged={noop} />),
  govViewer: R(<JudgeGovernance judge={J} versions={[v(2, 'in_review'), v(1, 'retired', { approved_by: 'bob' })]} you={{}} onChanged={noop} />),
  govSystem: R(<JudgeGovernance judge={{ ...J, scope_kind: 'system' }} versions={[v(1, 'active')]} you={{ canAuthor: true, canApprove: true, you: 'x' }} onChanged={noop} />),
  govRollback: R(<JudgeGovernance judge={J} versions={[v(2, 'active'), v(1, 'retired', { approved_by: 'bob' })]} you={{ canApprove: true, you: 'carol' }} onChanged={noop} />),
  dryLlm: R(<JudgeDryRun judge={J} version={1} kind="llm" />),
  dryCheck: R(<JudgeDryRun judge={J} version={1} kind="deterministic" />),
  forecast: R(<JudgeForecast judge={J} version={1} />),
  policy: R(<JudgePolicyPanel schema={S} />),
}
console.log('@@' + JSON.stringify(out))
`

test('the judge editor and governance panel render from the schema', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-judges-cfg-'))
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    const has = (html, ...needles) => needles.forEach((n) => assert.ok(html.includes(n), `missing ${JSON.stringify(n)}`))
    const lacks = (html, ...needles) => needles.forEach((n) => assert.ok(!html.includes(n), `unexpected ${JSON.stringify(n)}`))

    // every fixed set comes from the schema
    has(h.llm, '<option value="zz_kind">zz kind</option>', 'id="cfg-kind"', 'id="cfg-failure"', '<option value="zz_policy">zz policy</option>', '<option value="zz_store">zz store</option>')
    // the model is never picked here: a fallback is the Judge role's, and a breach goes through alert connectors
    has(h.llm, 'data-testid="cfg-fallback-note"')
    lacks(h.llm, 'id="cfg-fallback"', 'id="judge-model"', 'id="judge-provider"')
    // an unavailable action stays visible, disabled, with its reason; an unavailable mode is not offered
    has(h.llm, 'zz block<!-- --> (not available)')
    has(h.llm, 'title="no inline path yet"')
    lacks(h.llm, 'zz_sync', 'zz sync')
    // kinds: a check shows its builder, a webhook its URL; a model kind shows neither
    has(h.check, 'data-testid="judge-check-fields"', 'id="check-type"', '<option value="zz_check">zz check</option>', '<option value="zz_target">zz target</option>')
    lacks(h.llm, 'judge-check-fields', 'judge-webhook-fields'); lacks(h.check, 'judge-webhook-fields')
    has(h.webhook, 'data-testid="judge-webhook-fields"', 'id="cfg-webhook-url"', 'The NAME of an environment variable')
    // a model-free kind has no daily-cap box or fallback model
    assert.ok(/id="cfg-cap"[^>]*disabled/.test(h.check))
    lacks(h.check, 'cfg-fallback-note')
    // a judge saved before configuration says so
    has(h.legacy, 'keeps its old behaviour')
    // a read-only editor disables the controls
    assert.ok(/<select[^>]*id="cfg-kind"[^>]*disabled/.test(h.readonly) || /<select[^>]*disabled[^>]*id="cfg-kind"/.test(h.readonly))
    // the prompt and model fields only for model kinds; secrets are never an option
    has(h.fieldsLlm, 'id="judge-prompt"', 'id="judge-scale"'); lacks(h.fieldsCheck, 'id="judge-prompt"', 'id="judge-provider"'); has(h.fieldsCheck, 'id="cfg-kind"')
    has(h.llm, 'Secrets are always removed'); lacks(h.llm, 'remove secrets')
    // governance: an author is told why they cannot approve; another approver can; viewers see no buttons; built-ins none; rollback only to an approved version
    has(h.govReview, 'data-testid="judge-governance"', 'data-testid="judge-history"', 'pinned', 'data-testid="judge-stage-withdraw"')
    assert.ok(/data-testid="judge-stage-approve"/.test(h.govReview) && /<button[^>]*disabled[^>]*data-testid="judge-stage-approve"|<button[^>]*data-testid="judge-stage-approve"[^>]*disabled/.test(h.govReview) && /You wrote this version/.test(h.govReview))
    assert.ok(/data-testid="judge-stage-approve"/.test(h.govOther) && !/You wrote this version/.test(h.govOther))
    lacks(h.govOther, 'judge-stage-withdraw')
    lacks(h.govViewer, 'data-testid="judge-stage-'); lacks(h.govSystem, 'data-testid="judge-stage-')
    has(h.govRollback, 'data-testid="judge-stage-rollback"', 'data-testid="judge-stage-retire"')
    // dry run and forecast are reads: a dry run says it costs nothing; a check says it runs for real
    has(h.dryLlm, 'Dry run (no model call, no cost)', 'id="dry-reply"'); has(h.dryCheck, 'runs for real'); lacks(h.dryCheck, 'id="dry-reply"')
    has(h.forecast, 'data-testid="judge-forecast"', 'id="fc-pct"')
    // the policy panel draws nothing until its data arrives
    assert.equal(h.policy, '')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
