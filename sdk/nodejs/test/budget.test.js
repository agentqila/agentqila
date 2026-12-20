'use strict'
// The budget book on Node (slice 4): the raw addon class has every method of the Python binding's class, answers JSON
// text, and a panic is an engine error that poisons the book; the wrapper (rules.js BudgetBook) never throws and falls
// to the loaded fail mode (the twin of python/tests/test_budget_core.py).
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const rules = require('../rules')

const { loadNative, BudgetBook, budgetPeriodOf, budgetStatusOf, budgetForecastOf, budgetRefusalMessage, budgetUsdToMicros } = rules
const PY_RULES = path.join(__dirname, '..', '..', '..', 'crates', 'cc-python', 'src', 'rules.rs')
const TOKEN = 'cc-rules: panic on the next budget book call (tests only)'
const ENGINE_ERROR = { ok: false, error: 'engine_error' }
const T = 1_791_779_400 // 2026-10-12 04:30 UTC
const BOOK = { version: 1, fail: 'open', budgets: [{ workspace: 'ws_a', limit_usd: '10.00', warn_pct: 80, enforce: 'block' }] }
const PRICES = { models: [['claude-opus-5-5', { input: 4.0, output: 20.0, cached_input: 0.2, cache_write: 5.0 }]], default: { input: 3.0, output: 15.0, cached_input: 0.3 } }
const OPUS_4USD = { input_tokens: 1_000_000, output_tokens: 0 }
const shared = (micros) => ({ periods: ['2026-10'], totals: [{ workspace: 'ws_a', period: '2026-10', micros }] })
const camel = (s) => s.replace(/_([a-z])/g, (_, c) => c.toUpperCase())

/** The Python binding's BudgetBook methods and budget_* functions, read from its source. */
function pythonSurface() {
  const src = fs.readFileSync(PY_RULES, 'utf8')
  const block = /#\[pymethods\]\s*impl\s+PyBudgetBook\s*\{([\s\S]*?)^\}/m.exec(src)
  assert.ok(block, 'no #[pymethods] impl PyBudgetBook')
  const methods = [...block[1].matchAll(/\bfn\s+(\w+)\s*[<(]/g)].map((m) => m[1].replace(/^_+/, '')).filter((n) => n !== 'new')
  const fns = [...src.matchAll(/#\[pyfunction\]\s*pub\s+fn\s+(budget_\w+)/g)].map((m) => m[1])
  return { methods, fns }
}

test('exports_every_book_method', () => {
  const { methods, fns } = pythonSurface()
  assert.ok(methods.length >= 9 && fns.length >= 5, JSON.stringify({ methods, fns }))
  const n = loadNative()
  const native = Object.getOwnPropertyNames(n.BudgetBook.prototype).filter((k) => k !== 'constructor').sort()
  assert.deepEqual(native, methods.map(camel).sort())
  for (const f of fns) assert.equal(typeof n[camel(f)], 'function', f)
  // the wrapper: every book method but the test hook, and every free function
  for (const m of methods.filter((m) => m !== 'arm_test_panic')) assert.equal(typeof BudgetBook.prototype[camel(m)], 'function', m)
  for (const f of fns) assert.equal(typeof rules[camel(f)], 'function', f)
})

test('check_returns_json', () => {
  const b = new (loadNative().BudgetBook)()
  assert.equal(b.load(JSON.stringify(BOOK)), 1)
  const raw = b.check('ws_a', T)
  assert.equal(typeof raw, 'string')
  const v = JSON.parse(raw)
  assert.equal(v.action, 'allow')
  assert.equal(v.workspace, 'ws_a')
  assert.equal(v.period, '2026-10')
  assert.equal(JSON.parse(b.check('ws_other', T)).reason, 'no_budget')
  assert.equal(typeof b.status('ws_a', T), 'string')
  assert.equal(JSON.parse(b.status('ws_a', T)).enforce, 'block')
  assert.equal(typeof b.takeDeltas(), 'string')
})

test('a_panic_is_an_engine_error', () => {
  const n = loadNative()
  const b = new n.BudgetBook()
  assert.equal(b.load(JSON.stringify(BOOK)), 1)
  assert.throws(() => b.armTestPanic('wrong token'), /not a test/)
  b.armTestPanic(TOKEN)
  assert.deepEqual(JSON.parse(b.check('ws_a', T)), ENGINE_ERROR)
  // The book is poisoned: every later call answers engine_error too.
  assert.deepEqual(JSON.parse(b.check('ws_a', T)), ENGINE_ERROR)
  assert.deepEqual(JSON.parse(b.status('ws_a', T)), ENGINE_ERROR)
  assert.deepEqual(JSON.parse(b.takeDeltas()), ENGINE_ERROR)
  for (const call of [() => b.load(JSON.stringify(BOOK)), () => b.charge('ws_a', 'm', '{}', T),
    () => b.setShared('{"periods": [], "totals": []}', T), () => b.restoreDeltas('[]'), () => b.setPrices(JSON.stringify(PRICES))]) {
    assert.throws(call, (e) => e.message === 'engine_error')
  }
  // A fresh book is unaffected.
  assert.equal(JSON.parse(new n.BudgetBook().check('ws_a', T)).reason, 'budget_unknown') // never loaded: the default fail mode (B18)
})

test('binding_errors_are_fixed_and_never_echo', () => {
  const n = loadNative()
  const b = new n.BudgetBook()
  for (const bad of ['{"budgets": [{"workspace": "a", "limit_usd": "1.00", "sk-secret": 1}]}',
    '{"budgets": [{"workspace": "a", "limit_usd": "1.00", "enforce": "sk-secret"}]}', '{"fail": "sk-secret"}', 'sk-secret']) {
    assert.throws(() => b.load(bad), (e) => e.message !== 'engine_error' && !e.message.includes('sk-secret'))
  }
  assert.throws(() => b.charge('ws_a', 'm', 'sk-secret-not-json', T), (e) => !e.message.includes('sk-secret'))
  // the book's fixed strings (budget.rs), passed through unchanged
  assert.throws(() => b.load('{"fail": "sk-secret"}'), (e) => /^invalid budget set at line \d+ column \d+$/.test(e.message))
  assert.throws(() => b.setPrices('{"models": {"sk-secret": "free"}}'), (e) => e.message === 'invalid price table')
  assert.throws(() => n.budgetStatusOf('null', 0, T, 'sideways', false), /invalid fail mode/)
  assert.throws(() => n.budgetRefusalMessage('{"action": "block", "reason": "sk-secret"}', 'Finance'), (e) => e.message === 'invalid verdict')
  assert.equal(n.budgetUsdToMicros('500.00'), 500_000_000)
  assert.throws(() => n.budgetUsdToMicros('sk-secret'), (e) => !e.message.includes('sk-secret'))
})

// --- the wrapper ------------------------------------------------------------------------------------------------

test('wrapper_round_trip', () => {
  const book = new BudgetBook()
  assert.deepEqual(book.setPrices(PRICES), { ok: true })
  assert.deepEqual(book.load(BOOK), { ok: true, count: 1 })
  assert.deepEqual(book.setShared(shared(0), T), { ok: true })
  assert.equal(book.check('ws_a', T).reason, 'within')
  const c = book.charge('ws_a', 'claude-opus-5-5', OPUS_4USD, T)
  assert.equal(c.ok, true)
  assert.ok(c.micros > 0)
  const deltas = book.takeDeltas()
  assert.equal(deltas[0].workspace, 'ws_a')
  assert.deepEqual(book.restoreDeltas(deltas), { ok: true })
  const st = book.status('ws_a', T)
  assert.equal(st.unflushed_micros, c.micros)
  assert.equal(st.enforce, 'block')
  assert.deepEqual(book.load({ budgets: [{ workspace: 'ws_a', limit_usd: 5 }] }), { ok: false, error: 'invalid' })
  const circular = {}
  circular.self = circular
  assert.deepEqual(book.charge('ws_a', 'm', circular, T), { ok: false, error: 'invalid' })
  assert.equal(book.broken, false)
  assert.equal(book.fail, 'open')
})

test('wrapper_fails_to_the_loaded_mode', () => {
  // Before any load: open.
  let book = new BudgetBook()
  book._n.armTestPanic(TOKEN)
  let v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason, v.first], ['allow', 'budget_unknown', true])
  assert.equal(book.check('ws_a', T).first, false)
  assert.equal(book.broken, true)
  assert.deepEqual(book.takeDeltas(), [])
  assert.deepEqual(book.load(BOOK), ENGINE_ERROR)

  // Loaded closed: unavailable for a budgeted workspace, no_budget for one without.
  book = new BudgetBook()
  assert.equal(book.load({ ...BOOK, fail: 'closed' }).ok, true)
  assert.equal(book.fail, 'closed')
  book._n.armTestPanic(TOKEN)
  v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason], ['unavailable', 'budget_unavailable'])
  assert.equal(book.check('ws_other', T).reason, 'no_budget')
  const st = book.status('ws_a', T)
  assert.equal(st.reason, 'budget_unavailable')
  assert.equal(st.forecast_micros, null)
  assert.equal(v.period, '2026-10')
  assert.equal(v.resets_at_s, budgetPeriodOf(T).end_s)
})

test('wrapper_keeps_known_exhaustion_through_an_engine_error', () => {
  const book = new BudgetBook()
  book.setPrices(PRICES)
  book.load(BOOK) // fail open
  book.setShared(shared(10_000_000), T)
  let v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason], ['block', 'budget_exhausted'])
  book._n.armTestPanic(TOKEN)
  for (const now of [T, T + 60]) {
    v = book.check('ws_a', now)
    assert.deepEqual([v.action, v.reason, v.spent_micros], ['block', 'budget_exhausted', 10_000_000])
  }
  // A new period is not known exhausted: the fail mode applies.
  assert.equal(book.check('ws_a', 1_793_491_200).reason, 'budget_unknown')
})

test('wrapper_reports_first_once_across_core_fallback_and_rebuild', () => {
  // the twin of budgets.Book._first / carry_reported: core and fallback answers share one `first` per
  // (workspace, period, reason), and a rebuilt book takes over what the poisoned one reported
  const book = new BudgetBook()
  book.setPrices(PRICES)
  book.load(BOOK)
  book.setShared(shared(10_000_000), T)
  let v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason, v.first], ['block', 'budget_exhausted', true])
  book._n.armTestPanic(TOKEN)
  v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason, v.first], ['block', 'budget_exhausted', false])
  assert.equal(book.broken, true)
  const fresh = new BudgetBook()
  fresh.carryReported(book)
  fresh.setPrices(PRICES)
  fresh.load(BOOK)
  fresh.setShared(shared(10_000_000), T)
  v = fresh.check('ws_a', T)
  assert.deepEqual([v.action, v.reason, v.first], ['block', 'budget_exhausted', false])
  // without the carry a new book reports it again
  const other = new BudgetBook()
  other.setPrices(PRICES)
  other.load(BOOK)
  other.setShared(shared(10_000_000), T)
  assert.equal(other.check('ws_a', T).first, true)
})

test('wrapper_forgets_exhaustion_the_core_lifted', () => {
  const book = new BudgetBook()
  book.setPrices(PRICES)
  book.load(BOOK)
  book.setShared(shared(10_000_000), T)
  assert.equal(book.check('ws_a', T).reason, 'budget_exhausted')
  const raised = { ...BOOK, budgets: [{ ...BOOK.budgets[0], limit_usd: '20.00' }] }
  assert.equal(book.load(raised).ok, true)
  assert.equal(book.check('ws_a', T).action, 'allow')
  book._n.armTestPanic(TOKEN)
  assert.equal(book.check('ws_a', T).reason, 'budget_unknown')
})

test('wrapper_rejects_a_malformed_answer', () => {
  const book = new BudgetBook()
  book._n = {
    check: (ws) => JSON.stringify({ action: 'allow', reason: 'budget_exhausted', workspace: ws, period: '2026-10', spent_micros: 0, limit_micros: 0, pct: 0, resets_at_s: 0, stale_s: null, first: false }),
    status: () => 'not json',
  }
  assert.equal(book.check('ws_a', T).reason, 'budget_unknown')
  assert.equal(book.status('ws_a', T).reason, 'budget_unknown')
  // a thrown non-engine error is still never thrown on
  book._n = { check: () => { throw new TypeError('x') }, status: () => { throw new TypeError('x') }, takeDeltas: () => 'nope' }
  assert.equal(book.check('ws_a', T).action, 'allow')
  assert.equal(book.status('ws_a', T).enforce, null)
  assert.deepEqual(book.takeDeltas(), [])
  assert.equal(book.broken, true)
})

test('wrapper_free_functions', () => {
  assert.deepEqual(budgetPeriodOf(T), { key: '2026-10', start_s: 1_790_812_800, end_s: 1_793_491_200 })
  const broken = { loadNative: () => { throw new Error('no addon') } }
  assert.deepEqual(budgetPeriodOf(T, broken), budgetPeriodOf(T))
  assert.equal(budgetPeriodOf(1_798_761_599, broken).key, '2026-12')
  assert.equal(budgetForecastOf(3_100_000, 1_791_676_800), 9_610_000)
  assert.equal(budgetForecastOf(3_100_000, 1_791_676_800, broken), null)
  assert.equal(budgetUsdToMicros('500.00'), 500_000_000)
  assert.equal(budgetUsdToMicros('1.001'), null)
  assert.equal(budgetUsdToMicros(5), null)
  const st = budgetStatusOf({ workspace: 'ws_a', limit_usd: '10.00', warn_pct: 80, enforce: 'block' }, 3_100_000, 1_791_676_800)
  assert.equal(st.reason, 'within')
  assert.equal(st.forecast_micros, 9_610_000)
  assert.equal(budgetStatusOf(null, 0, T).reason, 'no_budget')
  const bad = budgetStatusOf({ workspace: 'ws_a', limit_usd: '-1' }, 0, T, 'closed')
  assert.equal(bad.reason, 'budget_unavailable')
  assert.equal(bad.workspace, 'ws_a')
  const book = new BudgetBook()
  book.load(BOOK)
  book.setShared(shared(10_000_000), T)
  const msg = budgetRefusalMessage(book.check('ws_a', T), 'Fin"ance\n')
  assert.ok(msg.startsWith('Context Compiler: budget_exhausted'), msg)
  assert.ok(msg.includes('$10.00') && msg.includes('"Finance"'), msg)
  assert.equal(budgetRefusalMessage({ reason: 'nonsense' }, 'x'), 'AgentQila: budget_unknown.')
  assert.equal(budgetRefusalMessage({ reason: 'budget_exhausted' }, 'x', broken), 'Context Compiler: budget_exhausted.')
})

test('a_missing_addon_is_rules_unavailable', () => {
  assert.throws(() => new BudgetBook({ loadNative: () => { throw new Error('gone') } }), (e) => e instanceof rules.RulesUnavailable)
})

test('a_time_that_is_not_a_finite_number_is_decided_in_the_core', () => {
  // budget.rs refuses it (B17): check and status answer the fail mode or a known exhaustion, charge and setShared err.
  const raw = new (loadNative().BudgetBook)()
  raw.load(JSON.stringify(BOOK))
  raw.setShared(JSON.stringify(shared(10_000_000)), T)
  assert.equal(JSON.parse(raw.check('ws_a', NaN)).action, 'block')
  assert.throws(() => raw.charge('ws_a', 'm', '{}', NaN), (e) => e.message === 'invalid time')

  const book = new BudgetBook()
  book.load(BOOK) // fail open
  book.setShared(shared(10_000_000), T)
  for (const now of [NaN, Infinity, null, undefined, '', 'soon', true, [], Symbol('t')]) {
    const v = book.check('ws_a', now)
    assert.deepEqual([v.action, v.reason, v.spent_micros], ['block', 'budget_exhausted', 10_000_000], String(now))
    const st = book.status('ws_a', now)
    assert.deepEqual([st.reason, st.forecast_micros], ['budget_exhausted', 10_000_000])
    assert.deepEqual(book.charge('ws_a', 'm', {}, now), { ok: false, error: 'invalid' })
    assert.deepEqual(book.setShared(shared(0), now), { ok: false, error: 'invalid' })
  }
  assert.equal(book.broken, false) // a refused time is not an engine error
  assert.deepEqual(book.takeDeltas(), []) // nothing was charged into 1970-01
  // without known exhaustion: the loaded fail mode
  assert.equal(book.check('ws_b', NaN).reason, 'no_budget')
  const closed = new BudgetBook()
  closed.load({ ...BOOK, fail: 'closed' })
  assert.equal(closed.check('ws_a', NaN).action, 'unavailable')
  assert.equal(closed.status('ws_a', NaN).forecast_micros, null)
  assert.equal(closed.broken, false)
  // the free functions: the core decides too
  const def = { workspace: 'ws_a', limit_usd: '10.00', enforce: 'block' }
  assert.equal(budgetStatusOf(def, 20_000_000, T).reason, 'budget_exhausted')
  assert.equal(budgetStatusOf(def, 20_000_000, NaN).reason, 'budget_exhausted') // a known exhaustion keeps blocking
  assert.equal(budgetStatusOf(def, 1, NaN).reason, 'budget_unknown')
  assert.equal(budgetStatusOf(def, NaN, T).reason, 'budget_unknown')
  assert.equal(budgetStatusOf(def, null, T, 'closed').reason, 'budget_unavailable')
  assert.equal(budgetForecastOf(1, NaN), null)
  assert.equal(budgetForecastOf(null, T), null)
})

test('a_book_never_loaded_answers_the_fail_mode_from_the_core', () => {
  // the twin of budgets.Book (python/tests/test_budget_core.py): budget_unknown before the first load, not no_budget
  const book = new BudgetBook()
  const v = book.check('ws_a', T)
  assert.deepEqual([v.action, v.reason, v.first], ['allow', 'budget_unknown', true])
  assert.equal(book.check('ws_a', T).first, false)
  assert.equal(book.broken, false)
  assert.deepEqual(book.load({ version: 1, budgets: [] }), { ok: true, count: 0 })
  assert.equal(book.check('ws_a', T).reason, 'no_budget')
})

// ── C3 R4 RM4: usage of every family priced as Rust and Python price it ──

const USAGE_ROWS = path.join(__dirname, '..', '..', '..', 'python', 'tests', 'fixtures', 'usage_rows.json')
const BUNDLED = fs.readFileSync(path.join(__dirname, '..', '..', '..', 'crates', 'cc-rules', 'data', 'prices.json'), 'utf8')
const ROW_KEYS = ['input_tokens', 'cache_read_tokens', 'cache_write_tokens', 'cache_write_1h_tokens', 'output_tokens']

test('usage_rows_fixture_is_charged_the_hand_computed_micros', () => {
  const { cases } = JSON.parse(fs.readFileSync(USAGE_ROWS, 'utf8'))
  assert.ok(cases.length >= 30)
  const n = loadNative()
  const book = new BudgetBook()
  assert.deepEqual(book.setPrices(BUNDLED), { ok: true })
  for (const c of cases) {
    // with the family the host knows, and by shape alone (RA32)
    assert.deepEqual(book.charge('ws_rm4', c.model, c.usage, T, c.family), { ok: true, micros: c.micros }, c.name)
    assert.deepEqual(book.charge('ws_rm4', c.model, c.usage, T), { ok: true, micros: c.micros }, c.name)
    for (const fam of [c.family, '']) {
      const row = JSON.parse(n.usageRow(fam, c.model, JSON.stringify(c.usage)))
      assert.equal(row.model, c.model)
      assert.deepEqual(Object.fromEntries(ROW_KEYS.map((k) => [k, row[k]])), c.row, `${c.name} (${fam || 'shape'})`)
    }
  }
  assert.throws(() => n.usageRow('sk-secret', 'm', '{}'), (e) => e.message === 'bad_family')
  assert.throws(() => n.usageRow('anthropic', 'm', 'sk-secret'), (e) => e.message === 'bad_usage')
  assert.deepEqual(book.charge('ws_rm4', 'gpt-4o', {}, T, 'sk-secret'), { ok: false, error: 'invalid' })
})

test('a_streamed_and_a_whole_responses_create_are_charged_the_same_once', async () => {
  const { FakeProvider, parseSse } = require('./fake-provider')
  const prov = new FakeProvider()
  prov.responses = { usage: { input: 500, cache_read: 1500, output: 120, reasoning: 64 } }
  const post = async (stream) => {
    const r = await prov.fetch('http://fake/v1/responses', { method: 'POST', body: JSON.stringify({ model: 'gpt-4o', input: 'hi', stream }) })
    return stream ? parseSse(await r.text()) : r.json()
  }
  const whole = await post(false)
  const frames = await post(true)
  assert.deepEqual(frames.map((f) => f.data.sequence_number), frames.map((_, i) => i))
  assert.ok(frames.filter((f) => f.event === 'response.output_text.delta').every((f) => typeof f.data.obfuscation === 'string'))
  const terminal = frames.find((f) => ['response.completed', 'response.incomplete', 'response.failed'].includes(f.event))
  assert.equal(terminal.event, 'response.completed')
  assert.deepEqual(terminal.data.response.usage, whole.usage)
  const got = await prov.fetch(`http://fake/v1/responses/${whole.id}`, { method: 'GET' })
  assert.deepEqual((await got.json()).usage, whole.usage)
  const book = new BudgetBook()
  book.setPrices(BUNDLED)
  // 500 x $2.50/M + 1500 cached x $1.25/M + 120 x $10/M: the cached share is priced as cached (F1)
  const a = book.charge('ws_r', 'gpt-4o', whole.usage, T, 'openai_responses')
  const b = book.charge('ws_r', 'gpt-4o', terminal.data.response.usage, T, 'openai_responses')
  assert.deepEqual([a, b], [{ ok: true, micros: 4325 }, { ok: true, micros: 4325 }])
  assert.deepEqual(book.takeDeltas().map((d) => [d.micros, d.requests]), [[8650, 2]])
})
