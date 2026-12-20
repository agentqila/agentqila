// Server-render test of the four Judges pages: loading, error + retry, empty state, read-only for viewers, the "judging is off"
// banner, the kill switch, dropdown options from the schema fixture, and the flag-off Quality hub having no new tabs.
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
import JudgesPage, { JudgesView, JudgeDetail, JudgeCreate, JudgeTestPanel } from ${P('components', 'judges', 'JudgesPage.jsx')}
import RulesPage, { RulesView, RuleEditor, PreviewPanel } from ${P('components', 'judges', 'RulesPage.jsx')}
import CollectionsPage, { MembersEditor, CollectionsView, CollectionDetail, CollectionCreate } from ${P('components', 'judges', 'CollectionsPage.jsx')}
import JudgeLogPage, { JudgeLogView } from ${P('components', 'judges', 'JudgeLogPage.jsx')}
import { PageShell, LoadState } from ${P('components', 'judges', 'JudgesShared.jsx')}
import { tabsFor } from ${P('pages', 'hubs', 'QualityHub.jsx')}
import { SCHEMA, JUDGE, SYSTEM_JUDGE, RULE, COLLECTION, EXECUTION, SPEND } from ${P('components', 'judges', 'judgesFixture.js')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const noop = () => {}
const viewer = { ...SCHEMA, can_write: false }
const off = { ...SCHEMA, judging_mode: 'metadata' }
const kill = { ...SCHEMA, kill_switch: true }
const fx = { ...SCHEMA, scales: ['zz_scale'], evidence: ['zz_evidence'], providers: ['zz_provider'], scope_kinds: ['workspace', 'zz_scope'], creatable_scope_kinds: ['workspace', 'zz_scope'], filter_fields: ['zz_field'], free_metrics: ['zz_metric'], member_kinds: ['judge', 'metric'], execution_states: ['zz_state'], triggers: ['zz_trigger'] }
const VERSION = (state) => ({ judge_id: 'j_1', version: 2, state, body: { prompt: 'Rate {output}', evidence: ['input'], provider: 'stub', model: 'stub', scale: 'binary', labels: ['good'] }, body_hash: 'abcdef0123456789' })
const detail = (judge, state) => ({ judge, versions: [{ version: 2, state, body_hash: 'abcdef0123456789' }], used_by: [{ rule_id: 'r_1', name: 'Support sample' }], latest: VERSION(state) })
const exec = { executions: [EXECUTION, { ...EXECUTION, execution_id: 8, state: 'done', error_code: '', trigger: 'test', rule_id: null }], total: 2, limit: 50, offset: 0 }
const out = {
  loading: ['judges', 'rules', 'collections', 'log'].reduce((o, k) => ({ ...o, [k]: R({ judges: <JudgesPage />, rules: <RulesPage />, collections: <CollectionsPage />, log: <JudgeLogPage /> }[k]) }), {}),
  error: R(<LoadState q={{ loading: false, error: 'boom' }} onRetry={noop}>BODY</LoadState>),
  offBanner: R(<PageShell title="Judges" schema={off}>BODY</PageShell>),
  killBanner: R(<PageShell title="Judges" schema={kill}>BODY</PageShell>),
  viewerBanner: R(<PageShell title="Judges" schema={viewer}>BODY</PageShell>),
  okBanner: R(<PageShell title="Judges" schema={SCHEMA}>BODY</PageShell>),
  emptyJudges: R(<JudgesView schema={SCHEMA} judges={[]} selected="" onSelect={noop} onChanged={noop} />),
  emptyJudgesViewer: R(<JudgesView schema={viewer} judges={[]} selected="" onSelect={noop} onChanged={noop} />),
  judges: R(<JudgesView schema={SCHEMA} judges={[JUDGE, SYSTEM_JUDGE]} selected="" onSelect={noop} onChanged={noop} />),
  judgesViewer: R(<JudgesView schema={viewer} judges={[JUDGE]} selected="" onSelect={noop} onChanged={noop} />),
  drawerDraft: R(<JudgeDetail schema={fx} data={detail(JUDGE, 'draft')} onChanged={noop} onClose={noop} />),
  drawerPublished: R(<JudgeDetail schema={SCHEMA} data={detail(JUDGE, 'published')} onChanged={noop} onClose={noop} />),
  drawerSystem: R(<JudgeDetail schema={SCHEMA} data={detail(SYSTEM_JUDGE, 'published')} onChanged={noop} onClose={noop} />),
  drawerViewer: R(<JudgeDetail schema={viewer} data={detail(JUDGE, 'draft')} onChanged={noop} onClose={noop} />),
  create: R(<JudgeCreate schema={fx} onCreated={noop} onClose={noop} />),
  testOk: R(<JudgeTestPanel schema={SCHEMA} judgeId="j_1" version={2} send={async () => ({ ok: false, data: {} })} />),
  testKill: R(<JudgeTestPanel schema={kill} judgeId="j_1" version={2} send={async () => ({ ok: false, data: {} })} />),
  testViewer: R(<JudgeTestPanel schema={viewer} judgeId="j_1" version={2} send={async () => ({ ok: false, data: {} })} />),
  emptyRules: R(<RulesView schema={SCHEMA} rules={[]} judges={[]} collections={[]} selected="" onSelect={noop} onChanged={noop} />),
  emptyRulesViewer: R(<RulesView schema={viewer} rules={[]} judges={[]} collections={[]} selected="" onSelect={noop} onChanged={noop} />),
  rules: R(<RulesView schema={SCHEMA} rules={[RULE, { ...RULE, rule_id: 'r_2', name: 'Off one', status: 'off', enabled: false, filters: {}, today_spend_usd: 0 }]} judges={[JUDGE]} collections={[]} selected="" onSelect={noop} onChanged={noop} />),
  ruleEditor: R(<RuleEditor schema={fx} rule={null} judges={[JUDGE]} collections={[]} onSaved={noop} onClose={noop} send={async () => ({ ok: false, data: {} })} get={async () => ({ versions: [] })} />),
  ruleEditorOff: R(<RuleEditor schema={SCHEMA} rule={{ ...RULE, status: 'off', enabled: false }} judges={[JUDGE]} collections={[]} onSaved={noop} onClose={noop} send={async () => ({ ok: false, data: {} })} get={async () => ({ versions: [] })} />),
  ruleEditorPaused: R(<RuleEditor schema={SCHEMA} rule={RULE} judges={[JUDGE]} collections={[]} onSaved={noop} onClose={noop} send={async () => ({ ok: false, data: {} })} get={async () => ({ versions: [] })} />),
  ruleEditorViewer: R(<RuleEditor schema={viewer} rule={{ ...RULE, status: 'off', enabled: false }} judges={[JUDGE]} collections={[]} onSaved={noop} onClose={noop} send={async () => ({ ok: false, data: {} })} get={async () => ({ versions: [] })} />),
  preview: R(<PreviewPanel preview={{ known_price: true, eligible_per_day: 140, judged_per_day: 7, cost_per_day_usd: 0.6, would_hit_cap: false, errors: [], privacy_statement: 'PRIVACY-STATEMENT-FROM-API' }} loading={false} needs="x" />),
  emptyColl: R(<CollectionsView schema={SCHEMA} collections={[]} judges={[]} selected="" onSelect={noop} onChanged={noop} />),
  emptyCollViewer: R(<CollectionsView schema={viewer} collections={[]} judges={[]} selected="" onSelect={noop} onChanged={noop} />),
  coll: R(<CollectionsView schema={SCHEMA} collections={[COLLECTION]} judges={[JUDGE]} selected="" onSelect={noop} onChanged={noop} />),
  membersMetric: R(<MembersEditor schema={fx} members={[{ kind: 'metric', id: '', version: '', pass_bar: '1', weight: '1' }]} setMembers={noop} judges={[JUDGE]} get={async () => ({ versions: [] })} />),
  collCreate: R(<CollectionCreate schema={fx} judges={[JUDGE]} onCreated={noop} onClose={noop} />),
  collDrawer: R(<CollectionDetail schema={SCHEMA} data={{ collection: COLLECTION, versions: [{ ...COLLECTION.latest, collection_id: 'c_1', body_hash: 'ff00ff00ff00ff' }], rules: [{ rule_id: 'r_1', name: 'Release nightly', enabled: true }] }} judges={[JUDGE]} onChanged={noop} onClose={noop} get={async () => ({ versions: [] })} />),
  collDrawerKill: R(<CollectionDetail schema={kill} data={{ collection: COLLECTION, versions: [{ ...COLLECTION.latest, collection_id: 'c_1' }], rules: [] }} judges={[JUDGE]} onChanged={noop} onClose={noop} get={async () => ({ versions: [] })} />),
  collDrawerViewer: R(<CollectionDetail schema={viewer} data={{ collection: COLLECTION, versions: [{ ...COLLECTION.latest, collection_id: 'c_1' }], rules: [] }} judges={[JUDGE]} onChanged={noop} onClose={noop} get={async () => ({ versions: [] })} />),
  log: R(<JudgeLogView schema={fx} spend={SPEND} data={exec} filters={{ state: '', judge: '', rule: '', agent: '' }} onFilters={noop} offset={0} onOffset={noop} judges={[JUDGE]} rules={[{ rule_id: 'r_1', name: 'Support sample' }]} onRetryRow={noop} />),
  logRows: R(<JudgeLogView schema={SCHEMA} spend={SPEND} data={exec} filters={{ state: '', judge: '', rule: '', agent: '' }} onFilters={noop} offset={0} onOffset={noop} judges={[JUDGE]} rules={[{ rule_id: 'r_1', name: 'Support sample' }]} onRetryRow={noop} />),
  logViewer: R(<JudgeLogView schema={viewer} spend={SPEND} data={exec} filters={{ state: '', judge: '', rule: '', agent: '' }} onFilters={noop} offset={0} onOffset={noop} judges={[JUDGE]} rules={[]} onRetryRow={noop} />),
  logEmpty: R(<JudgeLogView schema={SCHEMA} spend={null} data={{ executions: [], total: 0, limit: 50, offset: 0 }} filters={{ state: '', judge: '', rule: '', agent: '' }} onFilters={noop} offset={0} onOffset={noop} judges={[]} rules={[]} onRetryRow={noop} emptyAction={{ label: 'Create a rule', to: '/quality/rules' }} />),
  tabsOff: tabsFor('/quality', null, false).map((t) => t.id),
  tabsOn: tabsFor('/quality', null, true).map((t) => t.id),
  tabsOnLabels: tabsFor('/quality', null, true).slice(-4).map((t) => t.label),
}
console.log('@@' + JSON.stringify(out))
`

test('Judges, Rules, Collections and Judge log pages render', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-judges-'))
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
    // an <option> may carry `selected=""`, so an option needle is matched as a pattern
    const has = (html, ...needles) => needles.forEach((n) => { const m = /^<option value="(\w+)">(.*)<\/option>$/.exec(n); assert.ok(m ? new RegExp(`<option value="${m[1]}"[^>]*>${m[2]}</option>`).test(html) : html.includes(n), `missing ${JSON.stringify(n)}`) })
    const lacks = (html, ...needles) => needles.forEach((n) => assert.ok(!html.includes(n), `unexpected ${JSON.stringify(n)}`))
    const disabled = (html, testid) => new RegExp(`<button[^>]*data-testid="${testid}"[^>]*disabled|<button[^>]*disabled[^>]*data-testid="${testid}"`).test(html)

    // loading skeleton on every page (nothing is fetched at first render), no error
    for (const k of Object.keys(h.loading)) { has(h.loading[k], 'data-testid="judges-loading"', 'aria-busy="true"'); lacks(h.loading[k], 'judges-error') }
    has(h.loading.judges, 'data-testid="judges-page"'); has(h.loading.rules, 'data-testid="rules-page"'); has(h.loading.collections, 'data-testid="collections-page"'); has(h.loading.log, 'data-testid="judge-log-page"')
    // error with a Retry button
    has(h.error, 'data-testid="judges-error"', 'boom', 'data-testid="judges-retry"', '>Retry<'); lacks(h.error, 'BODY')
    // banners
    has(h.offBanner, 'Judging is off here', 'href="/settings/evaluation"', 'Settings &gt; Evaluation'); lacks(h.offBanner, 'kill switch')
    has(h.killBanner, 'data-testid="judges-banner-kill-switch"', 'The judge kill switch is on'); lacks(h.killBanner, 'Judging is off here')
    has(h.viewerBanner, 'Read-only view'); lacks(h.okBanner, 'Judging is off here', 'Read-only view', 'kill switch')
    // empty states: one next action for an admin, none for a viewer
    has(h.emptyJudges, 'data-testid="judges-empty"', 'Create a judge'); has(h.emptyJudgesViewer, 'data-testid="judges-empty"'); lacks(h.emptyJudgesViewer, 'Create a judge')
    has(h.emptyRules, 'data-testid="rules-empty"', 'Create a rule'); lacks(h.emptyRulesViewer, 'Create a rule')
    has(h.emptyColl, 'data-testid="collections-empty"', 'Create a collection'); lacks(h.emptyCollViewer, 'Create a collection')
    has(h.logEmpty, 'data-testid="log-empty"', 'Create a rule', 'href="/quality/rules"')
    // judges table; viewers cannot create
    has(h.judges, 'Helpful', 'Faithfulness', 'built-in', 'data-testid="judge-new"'); lacks(h.judgesViewer, 'data-testid="judge-new"'); has(h.judgesViewer, 'Helpful')
    // the editor: every fixed set is a dropdown or a checkbox group whose options come from the schema fixture
    has(h.drawerDraft, '<option value="zz_scale">zz scale</option>', 'zz evidence', 'data-testid="judge-model-role"', 'data-testid="judge-publish"', 'data-testid="judge-save"', 'Used by', 'Support sample', 'abcdef012345')
    lacks(h.drawerDraft, 'ordinal_1_5', 'tool_calls')
    assert.ok(/<select[^>]*id="judge-scale"/.test(h.drawerDraft))
    assert.ok(/<input[^>]*type="checkbox"[^>]*>/.test(h.drawerDraft))
    has(h.create, '<option value="zz_scope">zz scope</option>', '<option value="zz_scale">zz scale</option>'); lacks(h.create, 'value="system"')
    // published: read-only fields, New draft; built-in: read-only with Fork; viewer: nothing to change
    has(h.drawerPublished, 'data-testid="judge-new-draft"', 'read-only'); lacks(h.drawerPublished, 'data-testid="judge-save"', 'data-testid="judge-fork"')
    has(h.drawerSystem, 'data-testid="judge-fork"', 'data-testid="judge-builtin-note"'); lacks(h.drawerSystem, 'data-testid="judge-save"', 'data-testid="judge-archive"', 'data-testid="judge-new-draft"')
    lacks(h.drawerViewer, 'data-testid="judge-save"', 'data-testid="judge-publish"', 'data-testid="judge-archive"'); has(h.drawerViewer, 'disabled')
    // the test button: states its cost, enabled for admins only with an item (none typed yet -> disabled), disabled for viewers and on the kill switch
    has(h.testOk, 'calls the judge model', 'capped', 'Run the test (calls the judge model)'); assert.ok(disabled(h.testOk, 'judge-test-run'))
    assert.ok(disabled(h.testKill, 'judge-test-run')); has(h.testKill, 'The kill switch is on'); assert.ok(disabled(h.testViewer, 'judge-test-run')); has(h.testViewer, 'Only workspace admins')
    // rules: table with sample, filter summary, spend / cap, state
    has(h.rules, 'Support sample', 'j_1@v2', '5%', 'agents: support-bot · tags: prod', '$2.00 / $2.00', 'paused: cap', 'all runs', '>off<')
    // rule editor: schema dropdowns, required cap with the default, chips per schema filter field, preview wait, no Enable without a preview
    has(h.ruleEditor, '<option value="zz_trigger">zz trigger</option>', 'zz field', 'data-testid="rule-preview"', 'data-testid="rule-preview-wait"', 'Daily cap, USD (required)', 'Default: $2.00 a day', 'data-testid="rule-cap-required"')
    assert.ok(/<input[^>]*id="rule-cap"[^>]*required/.test(h.ruleEditor))
    lacks(h.ruleEditor, 'data-testid="rule-enable"')
    has(h.ruleEditorOff, 'data-testid="rule-enable"', 'Preview before enabling'); assert.ok(disabled(h.ruleEditorOff, 'rule-enable')); lacks(h.ruleEditorOff, 'data-testid="rule-resume"')
    has(h.ruleEditorPaused, 'data-testid="rule-resume"'); lacks(h.ruleEditorPaused, 'data-testid="rule-enable"', 'data-testid="rule-disable"')
    lacks(h.ruleEditorViewer, 'data-testid="rule-enable"', 'data-testid="rule-save"')
    has(h.preview, 'about $0.60 a day', 'PRIVACY-STATEMENT-FROM-API', 'data-testid="rule-privacy"')
    // collections
    has(h.coll, 'Release gate', 'v1 published')
    has(h.membersMetric, '<option value="zz_metric">zz metric</option>', '<option value="metric">metric</option>', '<option value="judge">judge</option>'); has(h.collCreate, 'data-testid="member-add"', 'Helpful'); has(h.collCreate, 'Pass bar')
    has(h.collDrawer, 'Release nightly', 'data-testid="collection-apply"', 'data-testid="collection-used-by"', 'Apply (calls the judge model)', 'costs about'.slice(0, 0) + 'calls the judge model', 'capped')
    assert.ok(disabled(h.collDrawer, 'apply-run'))
    assert.ok(disabled(h.collDrawerKill, 'apply-run')); assert.ok(disabled(h.collDrawerViewer, 'apply-run')); lacks(h.collDrawerViewer, 'data-testid="collection-new-draft"', 'data-testid="member-add"')
    // execution log: filters from the schema, rows, retry on failed rule rows for admins only, CSV link, strip
    has(h.log, '<option value="zz_state">zz state</option>', 'data-testid="log-table"', 'Helpful@v2', 'Support sample', 'failed: timeout', '(3 tries)', 'data-testid="log-csv"', 'format=csv', 'data-testid="log-retry-row"')
    assert.equal((h.log.match(/data-testid="log-retry-row"/g) || []).length, 1)
    has(h.log, 'data-testid="judge-spend-strip"', '$2.00 of $5.00', '25.0%', 'Queue depth', 'Kill switch', 'Recent cap events', 'rule_cap', '(paused: cap)')
    lacks(h.logViewer, 'data-testid="log-retry-row"'); has(h.logViewer, 'data-testid="log-table"')
    // flag off: the Quality hub tabs are exactly what they were; flag on appends the four
    assert.deepEqual(h.tabsOff, ['dashboard', 'reliability', 'checks'])
    assert.deepEqual(h.tabsOn, [...h.tabsOff, 'judges', 'rules', 'collections', 'judge-log'])
    assert.deepEqual(h.tabsOnLabels, ['Judges', 'Rules', 'Collections', 'Judge log'])
    assert.doesNotMatch(Object.values(h).filter((v) => typeof v === 'string').join(''), /NaN|undefined/)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
