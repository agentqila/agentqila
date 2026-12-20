// Conformance runner for JS hosts (the WASM and Node bindings): drives a raw engine (JSON strings in and out, the
// method names of the wasm-bindgen and napi classes) through every case file and matches outcomes exactly like
// crates/cc-rules/tests/conformance.rs.
//
// Budget fixtures (`../budget/B*.json`, format in the header of crates/cc-rules/tests/budget.rs) run on a binding object
// with a `BudgetBook` class (methods load, setPrices, charge, takeDeltas, restoreDeltas, setShared, check, status) and
// the free functions `budgetPeriodOf`, `budgetStatusOf`, `budgetForecastOf`: JSON-valued args go in as JSON text,
// answers that are JSON text are decoded, and integer answers may be numbers or BigInts.
//
//   node crates/cc-rules/tests/conformance/run.mjs --list    # case and B-file counts
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

export const DIR = dirname(fileURLToPath(import.meta.url))
export const BUDGET_DIR = join(DIR, '..', 'budget')

/** The calls a B-file step may name (tests/budget.rs). */
export const BUDGET_CALLS = ['load', 'set_prices', 'charge', 'take_deltas', 'restore_deltas', 'set_shared', 'check', 'status', 'forecast_of', 'period_of', 'status_of']

export function loadCases() {
  return readdirSync(DIR).filter((f) => f.endsWith('.json')).sort().map((file) => ({ file, ...JSON.parse(readFileSync(join(DIR, file), 'utf8')) }))
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

export function check(want, got, path, errs) {
  const fail = (why) => errs.push(`${path}: ${why}`)
  const show = (v) => JSON.stringify(v)
  if (isObj(want)) {
    if ('$prefix' in want) { if (!(typeof got === 'string' && got.startsWith(want.$prefix))) fail(`want a string starting with ${show(want.$prefix)}, got ${show(got)}`); return }
    if ('$gt' in want) { if (!(typeof got === 'number' && got > want.$gt)) fail(`want > ${want.$gt}, got ${show(got)}`); return }
    if ('$gte' in want) { if (!(typeof got === 'number' && got >= want.$gte)) fail(`want >= ${want.$gte}, got ${show(got)}`); return }
    if ('$contains' in want) {
      const hit = Array.isArray(got) && got.some((g) => { const e = []; check(want.$contains, g, path, e); return e.length === 0 })
      if (!hit) fail(`no element matches ${show(want.$contains)}; got ${show(got)}`)
      return
    }
    if ('$absent' in want) { if (got !== null && got !== undefined) fail(`want absent, got ${show(got)}`); return }
    if (!isObj(got)) { fail(`want an object, got ${show(got)}`); return }
    for (const [k, w] of Object.entries(want)) check(w, k in got ? got[k] : null, `${path}.${k}`, errs)
    return
  }
  if (Array.isArray(want)) {
    if (!Array.isArray(got) || got.length !== want.length) { fail(`want ${show(want)}, got ${show(got)}`); return }
    want.forEach((w, i) => check(w, got[i], `${path}[${i}]`, errs))
    return
  }
  if (typeof want === 'number' && typeof got === 'number') {
    if (Math.abs(want - got) > 1e-9 * Math.max(1, Math.abs(want))) fail(`want ${want}, got ${got}`)
    return
  }
  if (want !== (got === undefined ? null : got)) fail(`want ${show(want)}, got ${show(got)}`)
}

function call(e, name, a) {
  switch (name) {
    case 'before_request': return JSON.parse(e.beforeRequest(JSON.stringify(a.ctx), JSON.stringify(a.body)))
    case 'after_response': return JSON.parse(e.afterResponse(JSON.stringify(a)))
    case 'tool_call': return JSON.parse(e.toolCall(a.run_id, a.tool_use_id, a.name, JSON.stringify(a.input ?? null), a.now))
    case 'tool_result': return JSON.parse(e.toolResult(a.run_id, a.tool_use_id, !!a.is_error, a.now))
    case 'tick': return JSON.parse(e.tick(a.now))
    case 'set_stops': e.setStops(JSON.stringify(a.ids)); return null
    case 'load_rules': return JSON.parse(e.loadRules(JSON.stringify(a.rules)))
    case 'slot_wait': return JSON.parse(e.slotWait(a.run_id, a.root_run_id || a.run_id, a.request_id, a.now))
    case 'request_done': e.requestDone(a.run_id, a.root_run_id || a.run_id, a.request_id); return null
    default: throw new Error(`unknown call ${name}`)
  }
}

export function runCase(makeEngine, c) {
  const e = makeEngine()
  if (c.prices) e.setPrices(JSON.stringify(c.prices))
  e.loadRules(JSON.stringify(c.rules))
  const errs = []
  c.steps.forEach((s, i) => {
    const at = `${c.file} step ${i + 1} (${s.call})`
    let got
    try { got = call(e, s.call, s.args || {}) } catch (err) {
      if (!s.expect_error) errs.push(`${at}: ${err && err.message ? err.message : err}`)
      return
    }
    if (s.expect_error) { errs.push(`${at}: expected an error`); return }
    if (s.expect) check(s.expect, got, at, errs)
  })
  return errs
}

export function loadBudgetFixtures() {
  return readdirSync(BUDGET_DIR).filter((f) => f.endsWith('.json')).sort().map((file) => ({ file, ...JSON.parse(readFileSync(join(BUDGET_DIR, file), 'utf8')) }))
}

/** JSON text decoded; any other answer as is (a value a binding already decoded). */
const decode = (v) => (typeof v === 'string' ? JSON.parse(v) : v === undefined ? null : v)
/** An integer answer (number or BigInt) as a number. */
const int = (v) => (typeof v === 'bigint' ? Number(v) : v)

/** JSON text for a JSON-valued arg: a missing arg goes in as `null`, like tests/budget.rs (`a["book"].to_string()`). */
const text = (v) => JSON.stringify(v ?? null)
/** Missing string and number args default like tests/budget.rs: "" and 0. */
const str = (v) => (typeof v === 'string' ? v : '')
const num = (v) => (typeof v === 'number' ? v : 0)
/** A step's `now`: a number, or "NaN" / "Infinity" / "-Infinity" (JSON has no such numbers; tests/budget.rs). */
const NON_FINITE = { NaN: NaN, Infinity: Infinity, '-Infinity': -Infinity }
const time = (v) => {
  if (typeof v !== 'string') return num(v)
  if (!Object.hasOwn(NON_FINITE, v)) throw new Error(`unknown now ${JSON.stringify(v)}`)
  return NON_FINITE[v]
}

function budgetCall(binding, b, name, a) {
  switch (name) {
    case 'load': return int(b.load(text(a.book)))
    case 'set_prices': b.setPrices(text(a.prices)); return null
    case 'charge': return int(b.charge(str(a.workspace), str(a.model), text(a.usage), time(a.now)))
    case 'take_deltas': return decode(b.takeDeltas())
    case 'restore_deltas': b.restoreDeltas(text(a.deltas)); return null
    case 'set_shared': b.setShared(text(a.shared), time(a.now)); return null
    case 'check': return decode(b.check(str(a.workspace), time(a.now)))
    case 'status': return decode(b.status(str(a.workspace), time(a.now)))
    case 'forecast_of': return int(binding.budgetForecastOf(num(a.spent_micros), time(a.now)))
    case 'period_of': return decode(binding.budgetPeriodOf(time(a.now)))
    // tests/budget.rs: any fail other than "closed" is open; stale only when true
    case 'status_of': return decode(binding.budgetStatusOf(text(a.def), num(a.spent_micros), time(a.now), a.fail === 'closed' ? 'closed' : 'open', a.stale === true))
    default: throw new Error(`unknown call ${name}`)
  }
}

/** Run one B-file on a fresh `binding.BudgetBook()` (prices set, then the book loaded, then the steps); the errors. */
export function runBudget(binding, f) {
  const b = new binding.BudgetBook()
  try {
    if (f.prices) b.setPrices(JSON.stringify(f.prices))
    if (f.book != null) b.load(JSON.stringify(f.book))
  } catch (err) { return [`${f.file}: setup: ${err && err.message ? err.message : err}`] }
  const errs = []
  if (!Array.isArray(f.steps)) return [`${f.file}: no steps`]
  f.steps.forEach((s, i) => {
    const at = `${f.file} step ${i + 1} (${s.call})`
    // an unknown call is a broken fixture, never an expected error (tests/budget.rs panics on it)
    if (!BUDGET_CALLS.includes(s.call)) { errs.push(`${at}: unknown call`); return }
    let got
    try { got = budgetCall(binding, b, s.call, s.args || {}) } catch (err) {
      if (!s.expect_error) errs.push(`${at}: ${err && err.message ? err.message : err}`)
      return
    }
    if (s.expect_error) { errs.push(`${at}: expected an error`); return }
    if (s.expect !== undefined) check(s.expect, got, at, errs)
  })
  return errs
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  if (process.argv.includes('--list')) {
    const cases = loadCases()
    const fixtures = loadBudgetFixtures()
    const errs = []
    for (const f of fixtures) {
      for (const s of f.steps ?? []) if (!BUDGET_CALLS.includes(s.call)) errs.push(`${f.file}: unknown call ${JSON.stringify(s.call)}`)
    }
    console.log(`conformance cases: ${cases.length}`)
    console.log(`budget fixtures: ${fixtures.length}`)
    for (const e of errs) console.error(e)
    process.exit(errs.length || fixtures.length === 0 ? 1 : 0)
  } else {
    console.error('usage: node run.mjs --list   (a binding test imports loadCases, runCase, loadBudgetFixtures, runBudget)')
    process.exit(2)
  }
}
