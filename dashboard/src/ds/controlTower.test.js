import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { drillTargets, pickWorkspace, groupSignals, verdictLine, spendText, deltaText, savingsTile, causeRows, platformRows,
  changeFeed, alertTarget, compactNumber } from './controlTower.js'

const here = dirname(fileURLToPath(import.meta.url))
const read = (rel) => readFileSync(join(here, '..', rel), 'utf8')

// ---- the registered routes, parsed from App.jsx (so a dead link fails this test) ----------------------------------------
const app = read('App.jsx')
const section = (from, to) => app.slice(app.indexOf(from), to ? app.indexOf(to) : undefined)
const listOf = (name) => {
  const body = app.slice(app.indexOf(`const ${name} = [`)); const end = body.indexOf('\n]\n')
  return [...body.slice(0, end).matchAll(/\['([^']*)'/g)].map((m) => m[1])
}
const routePaths = (src) => [...src.matchAll(/<Route\s+(?:key="[^"]*"\s+)?path="([^"]+)"/g)].map((m) => m[1]).filter((p) => p !== '*' && !p.endsWith('/*'))
const PAGES = listOf('PAGE_ROUTES')
const ADMIN = listOf('ADMIN_ROUTES')
const join2 = (prefix, p) => (`${prefix}/${p}`.replace(/\/+/g, '/').replace(/\/$/, '') || '/')
const LOCAL = new Set(['/', ...PAGES.map((p) => `/${p}`), ...routePaths(section('function LegacyApp', 'function areaTabs')).filter((p) => p.startsWith('/')),
  ...ADMIN.map((p) => join2('/admin', p))])
const WORKSPACE = new Set([...PAGES.map((p) => join2('/w/:ws', p)), ...routePaths(section('function WorkspaceArea', 'function AccountArea')).filter((p) => !p.startsWith('/')).map((p) => join2('/w/:ws', p))])
const ACCOUNT = new Set([...routePaths(section('function AccountArea', 'function LegacyToWorkspace')).filter((p) => !p.startsWith('/') && p !== 'users' || p === 'users').map((p) => join2('/account', p)),
  ...ADMIN.filter((p) => p !== 'users').map((p) => join2('/admin', p))])
const matches = (set, path) => {
  const segs = path.split('?')[0].split('/')
  return [...set].some((pat) => { const ps = pat.split('/'); return ps.length === segs.length && ps.every((s, i) => s.startsWith(':') ? segs[i] !== '' : s === segs[i]) })
}

test('the route parser sees the pages it must (guards the dead-link test itself)', () => {
  for (const p of ['/runs', '/guard', '/settings/privacy', '/settings/audit/changes', '/admin/budgets', '/admin/users', '/connect/applications', '/quality', '/cost/savings', '/settings/configuration', '/settings/telemetry', '/settings/privacy/custody']) assert.ok(LOCAL.has(p), p)
  for (const p of ['/w/:ws/runs', '/w/:ws/guard', '/w/:ws/connect/applications', '/w/:ws/quality']) assert.ok(WORKSPACE.has(p), p)
  for (const p of ['/account/cost', '/account/users', '/account/audit', '/account/agents', '/account/settings', '/account/workspaces']) assert.ok(ACCOUNT.has(p), p)
})

test('every local drill target is a registered local route; none is a shared-only page', () => {
  for (const win of ['24h', '7d', '30d']) {
    const t = drillTargets({ mode: 'local', win })
    for (const [key, path] of Object.entries(t)) {
      assert.ok(path.startsWith('/'), key)
      assert.ok(matches(LOCAL, path), `${key} -> ${path} is not a local route`)
      assert.ok(!/^\/(account|w)\//.test(path), `${key} -> ${path} is a shared-only page`)
    }
  }
})

test('every shared drill target is a registered workspace or account route; none is a root page of local mode', () => {
  for (const ws of [null, 'ws_alpha']) for (const win of ['24h', '7d', '30d']) {
    const t = drillTargets({ mode: 'shared', win, ws })
    for (const [key, path] of Object.entries(t)) {
      assert.ok(matches(WORKSPACE, path) || matches(ACCOUNT, path), `${key} -> ${path} is not a shared route`)
      assert.ok(/^\/(account|w|admin)\//.test(path), `${key} -> ${path} is a local-only page`)
    }
  }
})

test('alert targets and cause links are registered routes in their mode', () => {
  const alerts = ['application_stale', 'budget_threshold', 'capability_degraded', 'repeated_would_deny', 'credential_expiring', 'evaluation_gate_failed', 'privacy_mode_changed', 'delegated_admin_changed']
  for (const [mode, set] of [['local', LOCAL], ['shared', null]]) {
    const t = drillTargets({ mode, ws: 'ws_a' })
    for (const rule of alerts) for (const kind of ['org', 'application', 'workspace', 'department']) {
      const to = alertTarget({ rule, subject: { kind, id: 'x1' } }, t, mode)
      assert.ok(to, `${mode} ${rule} ${kind}`)
      if (mode === 'local') assert.ok(matches(set, to), `${rule}/${kind} -> ${to}`)
      else assert.ok(matches(WORKSPACE, to) || matches(ACCOUNT, to) || /^\/w\/[^/]+\/monitor$/.test(to) || /^\/account\/departments\/[^/]+\/monitor$/.test(to), `${rule}/${kind} -> ${to}`)
    }
  }
  const local = drillTargets({ mode: 'local' })
  const c = causeRows({ failed: [{ client: 'codex', model: 'gpt', runs: 2, errors: 4 }], denied: [{ run_id: 'b9d17b67-eb98-577e-9a9e-7a41783454d5', client: 'codex', denied: 290 }], denied_total: 397, denied_runs: 3 }, local)
  for (const r of [...c.failed, ...c.denied]) assert.ok(matches(LOCAL, r.to), r.to)
  assert.match(c.failed[0].to, /outcome=failed.*client=codex/)
  const sh = drillTargets({ mode: 'shared', ws: 'ws_a' })
  const cs = causeRows({ failed: [], denied: [{ run_id: 'b9d17b67-eb98-577e-9a9e-7a41783454d5', client: 'x', denied: 1 }], denied_total: 1, denied_runs: 1 }, sh, 'shared')
  assert.equal(cs.denied[0].to, '/w/ws_a/runs/b9d17b67-eb98-577e-9a9e-7a41783454d5'); assert.ok(matches(WORKSPACE, cs.denied[0].to))
})

test('every platform row and change-feed link is a registered local route', () => {
  const t = drillTargets({ mode: 'local' })
  const bad = platformRows({ proxy: { reachable: true, core_build_match: false }, policy: { state: 'stale', rules_loaded: true, load_failures: 1 },
    upstreams: { rows: [{ id: 'anthropic', enabled: true, key_configured: true, circuit: 'open' }] }, telemetry: { export_enabled: true, export_available: false },
    checkpoint: { enabled: true, flush_errors: 2, load_errors: 0, dirty: 0 }, recording: { state: 'stale', errors: true }, notices: 2 }, t)
  assert.equal(bad.bad, 7)
  for (const r of bad.rows.filter((x) => x.to)) assert.ok(matches(LOCAL, r.to), r.to)
  for (const f of changeFeed([{ id: 1, actor: 'a', action: 'user_update', subject: 'bob', when: new Date().toISOString() }], t)) assert.ok(matches(LOCAL, f.to))
  for (const g of Object.values(groupSignals(LIVE, t))) for (const x of g) if (x.to) assert.ok(matches(LOCAL, x.to), x.to)
})

test('the pages the links open understand the params the links carry', () => {
  const runs = read('pages/Runs.jsx')
  assert.match(runs, /params\.get\('outcome'\)/); assert.match(runs, /params\.get\('window'\)/); assert.match(runs, /params\.get\('client'\)/)
  const users = read('pages/account/UsersConsole.jsx')
  for (const key of ['role', 'status', 'mfaText', 'signedIn']) assert.ok(users.includes(`key: '${key}'`), key)
  const table = read('components/ds/DataTable.jsx')
  assert.match(table, /table\.\$\{testid/)
  const t = drillTargets({ mode: 'local' })
  for (const u of [t.usersAdmins, t.usersNoMfa, t.usersNever, t.usersDisabledKeys]) {
    const q = new URLSearchParams(u.split('?')[1])
    assert.doesNotThrow(() => JSON.parse(q.get('table.users.filters')))
  }
  const { RUN_WINDOWS } = { RUN_WINDOWS: [...read('runsShared.js').matchAll(/id: '(24h|7d|30d)'/g)].map((m) => m[1]) }
  assert.deepEqual([...new Set(RUN_WINDOWS)].sort(), ['24h', '30d', '7d'])
})

// ---- the live case (7-day window of the owner's install) -------------------------------------------------------------------
const sig = (status, reason, explanation, configured = true) => ({ status, reason, explanation, configured })
const LIVE = {
  status: 'red', reason: 'failure_rate_high', explanation: '5 of 16 runs failed (31.2%).', local: true,
  signals: {
    budget: sig('green', 'budget_unset', 'No budget is set; spend is tracked but not limited.', false),
    runs: sig('red', 'failure_rate_high', '5 of 16 runs failed (31.2%).'),
    applications: sig('green', 'apps_none', 'No applications are registered.', false),
    agents: sig('green', 'agents_none_expected', 'No registered agents; 0 instances reporting.', false),
    policy: sig('amber', 'policy_denied', '397 denied, 0 would be denied, 0 prohibited evaluation attempts.'),
    evaluation: sig('green', 'evaluation_none', 'No evaluation runs in this window.', false),
    privacy: sig('amber', 'privacy_mode_changed', 'The telemetry mode changed 1 times in this window.'),
    identity: sig('green', 'identity_ok', '0 credentials expiring soon, 0 disabled identities, 0 delegated admin changes.'),
  },
  figures: { runs: 16, failed_runs: 5, denied: 397, would_deny: 0 }, workspaces: [],
}

test('the live case: three honest groups, never green for nothing-set-up', () => {
  const t = drillTargets({ mode: 'local', win: '7d' })
  const g = groupSignals(LIVE, t)
  assert.deepEqual(g.attention.map((a) => a.key), ['runs', 'policy', 'privacy'])
  assert.deepEqual(g.notSetUp.map((a) => a.key), ['budget', 'applications', 'agents', 'evaluation'])
  assert.deepEqual(g.healthy.map((a) => a.key), ['identity'])
  assert.equal(g.attention[0].action, 'See the 5 failed runs'); assert.equal(g.attention[0].to, '/runs?outcome=failed&window=7d')
  assert.equal(g.attention[1].action, 'See the 397 denied calls'); assert.equal(g.attention[1].to, '/runs?outcome=blocked&window=7d')
  assert.equal(g.attention[2].to, '/settings/privacy')
  assert.equal(g.notSetUp[0].to, '/admin/budgets'); assert.match(g.notSetUp[0].gain, /warning/)
  const v = verdictLine(LIVE, g)
  assert.equal(v.title, '3 things need attention'); assert.equal(v.tone, 'red'); assert.match(v.sub, /4 areas are not set up/)
})

test('without the server field nothing is guessed: a green signal stays healthy', () => {
  const view = { status: 'green', signals: { budget: { status: 'green', reason: 'budget_unset', explanation: 'No budget is set' } } }
  const g = groupSignals(view, drillTargets({}))
  assert.equal(g.healthy.length, 1); assert.equal(g.notSetUp.length, 0)
})

test('all clear, not-set-up counted, unknown and singular wording', () => {
  const clear = { status: 'green', signals: { runs: sig('green', 'runs_ok', 'fine'), budget: sig('green', 'budget_unset', 'x', false) } }
  const v = verdictLine(clear, groupSignals(clear, drillTargets({})))
  assert.equal(v.title, 'All clear'); assert.match(v.sub, /1 area is not set up/); assert.equal(v.tone, 'green')
  const one = { status: 'amber', signals: { privacy: sig('amber', 'privacy_mode_changed', 'x') } }
  assert.equal(verdictLine(one, groupSignals(one, drillTargets({})), 0).title, '1 thing needs attention')
  assert.equal(verdictLine(clear, groupSignals(clear, drillTargets({})), 1).title, '1 thing needs attention')
  assert.equal(verdictLine({ status: 'unknown', signals: {} }, { attention: [], notSetUp: [], healthy: [] }).title, 'Health is not known')
  assert.equal(groupSignals({ status: 'unknown', signals: { runs: { status: 'unknown', reason: 'facts_missing', explanation: '' } } }, {}).attention[0].id, 'unknown')
})

test('shared mode opens the worst workspace', () => {
  assert.equal(pickWorkspace({ workspaces: [{ id: 'a', status: 'green' }, { id: 'b', status: 'red' }, { id: 'c', status: 'amber' }] }), 'b')
  assert.equal(pickWorkspace({}), null)
  assert.equal(drillTargets({ mode: 'shared', ws: 'b', win: '24h' }).runsFailed, '/w/b/runs?outcome=failed&window=24h')
  assert.equal(drillTargets({ mode: 'shared' }).runsFailed, '/account/workspaces')
})

test('money, deltas and savings read plainly', () => {
  assert.equal(spendText(null), '—'); assert.equal(spendText(0), '$0.00'); assert.equal(spendText(4_000), '< $0.01'); assert.equal(spendText(12_340_000), '$12.34')
  assert.deepEqual(deltaText(5, 2, '7d'), { text: '+3 vs the previous 7 days', tone: 'worse' })
  assert.equal(deltaText(1, 4, '24h').tone, 'better'); assert.equal(deltaText(4, 4).tone, 'flat'); assert.equal(deltaText(null, 4), null)
  assert.equal(compactNumber(3_156_630), '3.2M'); assert.equal(compactNumber(950), '950')
  assert.equal(savingsTile({ tokens_saved: 0, usd_saved: 0, input_tokens: 5 }).none, true)
  assert.match(savingsTile({ tokens_saved: 0, usd_saved: 0 }).sub, /passing requests through/)
  const s = savingsTile({ tokens_saved: 3_156_630, usd_saved: 1.0206, input_tokens: 646_654_110 })
  assert.equal(s.value, '$1.02'); assert.match(s.sub, /3\.2M tokens saved · 0\.5% of input/)
  assert.equal(savingsTile(null).none, true)
})

test('causes name the dominant run and say what is not recorded', () => {
  const c = causeRows({ failed: [], denied: [{ run_id: 'b9d17b67-eb98-577e-9a9e-7a41783454d5', client: 'codex', denied: 290 }], denied_total: 397, denied_runs: 3 }, drillTargets({}))
  assert.match(c.deniedNote, /290 of the 397 denied calls came from one run; 3 runs had any/)
  assert.equal(causeRows(null, {}).deniedNote, '')
})

test('platform health: unreachable is bad, healthy proxy is all ok, switched-off is neither', () => {
  const t = drillTargets({})
  const down = platformRows({ proxy: { reachable: false }, policy: { state: 'unavailable' } }, t)
  assert.equal(down.bad, 1); assert.equal(down.reachable, false); assert.match(down.rows[0].text, /did not answer/)
  const ok = platformRows({ proxy: { reachable: true, core_build_match: true }, policy: { state: 'measured', rules_loaded: true, loaded_age_s: 30 },
    upstreams: { rows: [{ id: 'anthropic', enabled: true, key_configured: true, circuit: 'closed' }] }, telemetry: { export_enabled: false, breaker: 'closed' },
    checkpoint: { enabled: true, dirty: 0, flush_errors: 0, load_errors: 0 }, recording: { state: 'measured', backlog: 0 }, notices: 0 }, t)
  assert.equal(ok.bad, 0); assert.equal(ok.rows.find((r) => r.id === 'telemetry').state, 'off'); assert.equal(ok.rows.find((r) => r.id === 'upstreams').state, 'ok')
  assert.equal(platformRows(null, t).rows.length, 0)
  assert.equal(platformRows({ proxy: { reachable: true }, execution_mode: 'embedded' }, t).bad, 0)
  const one = platformRows({ proxy: { reachable: true, core_build_match: true }, policy: { state: 'measured', rules_loaded: true },
    upstreams: { rows: [{ id: 'openai', enabled: true, key_configured: true, circuit: 'open' }] } }, t)
  assert.equal(one.bad, 1); assert.match(one.rows.find((r) => r.state === 'bad').text, /openai has a tripped circuit breaker/)
})

test('the change feed is whitelisted sentences (access hygiene left the page: its counts are the Admin > Users strip)', () => {
  const now = Date.parse('2026-11-18T12:00:00Z')
  const f = changeFeed([{ id: 7, actor: 'alice', action: 'user_update', subject: 'bob', when: '2026-11-18T11:30:00Z', detail: { secret: 'x' } }], { changes: '/settings/audit/changes' }, now)
  assert.deepEqual(f, [{ key: '7', text: 'alice changed an account: bob', when: '30 min ago', to: '/settings/audit/changes' }])
  assert.equal(changeFeed(Array.from({ length: 20 }, (_, i) => ({ id: i })), {}).length, 8)
})

test('rollupReads: headline every load; insights only on a full load; the people list is no longer read', async () => {
  const { rollupReads, isFullLoad, FULL_EVERY } = await import('./controlTower.js')
  const keys = (o) => rollupReads(o).map((r) => r.key)
  assert.deepEqual(keys({ win: '7d', full: false }), ['view', 'platform'])
  assert.deepEqual(keys({ win: '7d', full: true }), ['view', 'platform', 'insights'], 'nobody reads /api/admin/users from this page')
  assert.equal(rollupReads({ win: '24h', full: true })[0].path, '/api/monitor/org?window=24h')
  assert.equal(isFullLoad(0, false), true); assert.equal(isFullLoad(1, false), false)
  assert.equal(isFullLoad(2, true), true, 'a manual Refresh is full'); assert.equal(isFullLoad(FULL_EVERY, false), true)
})

test('the org route in local mode redirects to /control-tower', () => {
  const app = read('App.jsx')
  assert.match(app, /path="monitor" element=\{local \? <Navigate to="\/control-tower" replace \/> : <AccountControlTower \/>\}/)
})
