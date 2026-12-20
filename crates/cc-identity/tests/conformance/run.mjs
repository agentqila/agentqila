// Conformance runner for JS hosts (the Node binding of cc-identity): drives the raw addon (JSON text in and out)
// through every case file in this directory (`*.json`, cases 01-…) and matches outcomes exactly like
// crates/cc-identity/tests/conformance.rs.
//
// The binding is the addon object: `identityHandle(json)` answers JSON text.
//
// Cases: `{name, request, expect, also?: [{request, expect}]}`, matched with `contains` (conformance.rs): an object
// matches when every key it names is present with a matching value; arrays and scalars must be equal exactly.
//
//   node crates/cc-identity/tests/conformance/run.mjs --list    # the case count, and a self-check of the matcher
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

export const DIR = dirname(fileURLToPath(import.meta.url))

/** The ops the cases call, per contract (the request goes through `identityHandle` whole; an unknown op is an error). */
export const IDENTITY_OPS = {
  1: ['jwt_validate', 'subject_key', 'scim_filter', 'scim_patch', 'mapped_memberships', 'org_role', 'secret_check'],
  // Contract 2 answers contract 1's ops unchanged, plus the Databricks mirror's decisions.
  2: ['uc_translate_grants', 'mirror_diff'],
  // Contract 3 adds the gateway ops; their cases live in gateway/ (exact match, see the Node gateway test).
  3: ['gateway_outbound', 'gateway_reply_headers', 'gateway_inbound', 'gateway_assert_sign', 'gateway_assert_verify', 'gateway_hop_sign', 'gateway_hop_verify'],
  // Contract 4 adds runtime signing (Ed25519 tokens for embedded bundles and leases); cases in runtime/ (exact match).
  4: ['runtime_keygen', 'runtime_sign', 'runtime_verify'],
  // Contract 5 adds the A2A gateway's identity artefacts (tickets, pairwise ids, the delegation assertion, the card
  // signature); cases in delegation/ (exact match, see the Node identity test).
  5: ['ticket_new', 'ticket_hash', 'ticket_admit', 'pairwise', 'assertion', 'verify_assertion', 'card_sign', 'card_verify', 'a2a_jwk'],
}
const KNOWN_OPS = new Set(Object.values(IDENTITY_OPS).flat())

/** The least count the Rust runner asserts (conformance.rs); a binding test asserts it too. */
export const MIN_CASES = 30

/** Every conformance case file (`NN-….json`) beside this runner. */
export function loadCases() {
  return readdirSync(DIR).filter((f) => f.endsWith('.json')).sort()
    .map((file) => ({ file, ...JSON.parse(readFileSync(join(DIR, file), 'utf8')) }))
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

const deepEqual = (a, b) => {
  if (Array.isArray(a)) return Array.isArray(b) && a.length === b.length && a.every((x, i) => deepEqual(x, b[i]))
  if (isObj(a)) {
    if (!isObj(b)) return false
    const ka = Object.keys(a)
    return ka.length === Object.keys(b).length && ka.every((k) => k in b && deepEqual(a[k], b[k]))
  }
  return a === b
}

/** The case matcher of tests/conformance.rs (`contains`). */
export function contains(got, want) {
  if (isObj(want) && isObj(got)) return Object.entries(want).every(([k, w]) => k in got && contains(got[k], w))
  return deepEqual(got, want)
}

const message = (err) => (err && err.message ? err.message : String(err))

/** Run one conformance case (every `{request, expect}` pair); the errors. Requests with an unknown `op` are still
 * sent when the case expects the binding to refuse them (`unknown_op`). */
export function runCase(binding, c) {
  const errs = []
  const pairs = [{ request: c.request, expect: c.expect }, ...(c.also ?? [])]
  for (const [i, { request, expect }] of pairs.entries()) {
    const at = `${c.file} ${i === 0 ? 'request' : `also ${i}`} (${request && request.op})`
    try {
      const raw = binding.identityHandle(JSON.stringify(request))
      if (typeof raw !== 'string') { errs.push(`${at}: the binding answered ${typeof raw}, not JSON text`); continue }
      let got
      try { got = JSON.parse(raw) } catch { errs.push(`${at}: the answer is not JSON: ${raw}`); continue }
      if (!contains(got, expect)) errs.push(`${at}: ${c.name} got ${JSON.stringify(got)}`)
    } catch (err) { errs.push(`${at}: ${message(err)}`) }
  }
  return errs
}

/** The matcher fails when it should; the errors. */
export function selfCheck() {
  const probes = [
    [!contains({ a: 1 }, { a: null }), true], [!contains({ a: [{ x: 1, y: 2 }] }, { a: [{ x: 1 }] }), true],
    [!contains({ a: { b: 1, c: 2 } }, { a: { b: 1 } }), false], [!contains({ a: 1 }, { a: 1, b: 2 }), true],
  ]
  return probes.flatMap(([got, want], i) => (got === want ? [] : [`matcher probe ${i + 1} failed`]))
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  if (process.argv.includes('--list')) {
    const cases = loadCases()
    const errs = selfCheck()
    for (const c of cases) {
      const ops = [c.request, ...(c.also ?? []).map((a) => a.request)].map((r) => r && r.op)
      if (!KNOWN_OPS.has(ops[0])) errs.push(`${c.file}: unknown op ${JSON.stringify(ops[0])}`)
    }
    console.log(`conformance cases: ${cases.length}`)
    for (const e of errs) console.error(e)
    process.exit(errs.length || cases.length < MIN_CASES ? 1 : 0)
  } else {
    console.error('usage: node run.mjs --list   (a binding test imports loadCases, runCase)')
    process.exit(2)
  }
}
