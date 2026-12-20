// Conformance runner for JS hosts (the Node binding of cc-catalog): drives the raw addon (JSON text in and out, the
// method names of the napi exports) through every case file in this directory (`*.json`, cases 01-…) and every
// tool-gate fixture in `../tool_gate/` (G01-…), and matches outcomes exactly like crates/cc-catalog/tests/
// conformance.rs and crates/cc-catalog/tests/tool_gate.rs.
//
// The binding is the addon object: `catalogHandle(json)`, `CatalogSnapshot.build(mode, nodesJson, version,
// workspacesJson?, toolsJson?, projectsJson?, assetsJson?)` (a Promise or a value) whose instances answer `handle(json)`, and
// `ToolGate.fromVerdicts(shape, verdictsJson)` whose instances answer `filterRequest`, `reply`, `event` and `finish`.
// Every answer is JSON text.
//
// Cases: `{name, request, expect, also?: [{request, expect}]}`, matched with `contains` (conformance.rs). Each request goes through `catalogHandle` and through
// a snapshot built from its `mode` (default "shared"), `nodes`, `{workspaces, bindings}` and, when it names
// `registry` or `unregistered`, `{registry, unregistered}` (version 1) and, when it names `projects`, `{projects}` (the sixth
// build argument, contract 4) and, when it names `assets`, `{assets}` (the seventh, contract 5); those keys are removed
// from the request the snapshot answers. A build the parts refuse (rejected with the error code as its message)
// answers `{"ok": false, "error": <code>}`, as the stateless call does. Both answers must match `expect`.
//
// Gate fixtures (rules copied from the header of tests/tool_gate.rs): `fields`, `body` and `payload` are sent as given
// when they are strings (raw text, possibly malformed), else as their JSON text; before matching, the answer's `body`
// and each `events[].data` (JSON text) are decoded; `raw_contains` must appear verbatim in the raw answer.
//
//   node crates/cc-catalog/tests/conformance/run.mjs --list    # file counts, and a self-check of the matcher
import { readdirSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

export const DIR = dirname(fileURLToPath(import.meta.url))
export const GATE_DIR = join(DIR, '..', 'tool_gate')
export const MCP_DIR = join(DIR, '..', 'mcp_gate')
export const AGENT_DIR = join(DIR, 'agent_decide')

/** The ops the cases call, per contract (the request goes through `catalogHandle` whole; an unknown op is an error). */
export const CATALOG_OPS = {
  1: ['decide', 'visible'],
  2: ['ws_decide', 'token_parse', 'token_check'],
  3: ['tool_filter', 'server_filter'],
  4: ['prj_enter', 'prj_decide', 'projects_of'],
  5: ['asset_decide', 'assets_visible', 'ws_visible', 'tree'],
  6: ['mcp_snapshot', 'mcp_diff'],
  7: ['agent_decide', 'namespace_read_for', 'chain_decide'],
}
const KNOWN_OPS = new Set(Object.values(CATALOG_OPS).flat())

/** The least counts the Rust runners assert (conformance.rs, tool_gate.rs); a binding test asserts them too. */
export const MIN_CASES = 30
export const MIN_FIXTURES = 22

/** The gate shapes the fixtures use. */
export const SHAPES = ['anthropic_messages', 'openai_chat', 'openai_responses']

const load = (dir, keep) =>
  readdirSync(dir).filter((f) => f.endsWith('.json') && keep(f)).sort()
    .map((file) => ({ file, ...JSON.parse(readFileSync(join(dir, file), 'utf8')) }))

/** Every conformance case file (`NN-….json`) beside this runner. */
export function loadCases() {
  return load(DIR, () => true)
}

/** Every tool-gate fixture (`*.json`, G01-…) in `../tool_gate/`, as tests/tool_gate.rs reads them. */
export function loadGateFixtures() {
  return load(GATE_DIR, () => true)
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

// The gate matcher of tests/tool_gate.rs (the cc-rules conventions it uses, nothing more): objects match the keys they
// name (a missing key reads as null), arrays match element by element and length, `$absent` matches a missing or null
// value, `$contains` an array with a matching element, anything else exactly.
export function check(want, got, path, errs) {
  const fail = (why) => errs.push(`${path}: ${why}`)
  const show = (v) => JSON.stringify(v)
  if (isObj(want)) {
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
  if (!deepEqual(want, got === undefined ? null : got)) fail(`want ${show(want)}, got ${show(got)}`)
}

// The case matcher of tests/conformance.rs (`contains`), not the cc-rules one: an object matches when every key it
// names is present (a missing key fails, even against null) with a matching value; arrays and scalars must be equal
// exactly (array elements compared whole, so an extra or missing field inside one fails).
export function contains(got, want) {
  if (isObj(want) && isObj(got)) return Object.entries(want).every(([k, w]) => k in got && contains(got[k], w))
  return deepEqual(got, want)
}

const message = (err) => (err && err.message ? err.message : String(err))

/** Parse an answer that must be JSON text. */
function answer(raw, at, errs) {
  if (typeof raw !== 'string') { errs.push(`${at}: the binding answered ${typeof raw}, not JSON text`); return undefined }
  try { return JSON.parse(raw) } catch { errs.push(`${at}: the answer is not JSON: ${raw}`); return undefined }
}

const SNAPSHOT_KEYS = ['mode', 'nodes', 'workspaces', 'bindings', 'registry', 'unregistered', 'projects', 'assets']

/** The same request against a snapshot built from the request's hierarchy, workspaces and registry. */
async function throughASnapshot(binding, request) {
  const parts = JSON.stringify({ workspaces: request.workspaces ?? [], bindings: request.bindings ?? [] })
  const tools = 'registry' in request || 'unregistered' in request
    ? JSON.stringify({ registry: request.registry ?? [], unregistered: request.unregistered ?? 'allow' })
    : undefined
  const projects = 'projects' in request ? JSON.stringify({ projects: request.projects }) : undefined
  const assets = 'assets' in request ? JSON.stringify({ assets: request.assets }) : undefined
  let snap
  try {
    snap = await binding.CatalogSnapshot.build(request.mode ?? 'shared', JSON.stringify(request.nodes ?? []), 1, parts, tools, projects, assets)
  } catch (err) {
    const code = message(err)
    if (/^[a-z_]+$/.test(code)) return JSON.stringify({ ok: false, error: code })
    throw err
  }
  const rest = Object.fromEntries(Object.entries(request).filter(([k]) => !SNAPSHOT_KEYS.includes(k)))
  return snap.handle(JSON.stringify(rest))
}

/** Run one conformance case (every `{request, expect}` pair, statelessly and through a snapshot); the errors. */
export async function runCase(binding, c) {
  const errs = []
  const pairs = [{ request: c.request, expect: c.expect }, ...(c.also ?? [])]
  for (const [i, { request, expect }] of pairs.entries()) {
    const at = `${c.file} ${i === 0 ? 'request' : `also ${i}`} (${request && request.op})`
    if (!KNOWN_OPS.has(request && request.op)) { errs.push(`${at}: unknown op`); continue }
    try {
      const got = answer(binding.catalogHandle(JSON.stringify(request)), at, errs)
      if (got !== undefined && !contains(got, expect)) errs.push(`${at}: ${c.name} got ${JSON.stringify(got)}`)
    } catch (err) { errs.push(`${at}: ${message(err)}`) }
    try {
      const got = answer(await throughASnapshot(binding, request), `${at} (snapshot)`, errs)
      if (got !== undefined && !contains(got, expect)) errs.push(`${at} (snapshot): ${c.name} got ${JSON.stringify(got)}`)
    } catch (err) { errs.push(`${at} (snapshot): ${message(err)}`) }
  }
  return errs
}

const text = (v) => (typeof v === 'string' ? v : JSON.stringify(v))

/** Decode the JSON-text members of a gate answer (`body`, `events[].data`). */
function decoded(raw, at, errs) {
  const v = answer(raw, at, errs)
  if (!isObj(v)) return v
  try {
    if (typeof v.body === 'string') v.body = JSON.parse(v.body)
    for (const e of Array.isArray(v.events) ? v.events : []) {
      if (isObj(e) && typeof e.data === 'string') e.data = JSON.parse(e.data)
    }
  } catch { errs.push(`${at}: body or event data is not JSON text: ${raw}`) }
  return v
}

/** Run one tool-gate fixture on one gate over its verdicts (request, reply, events, finish, in that order). */
export function runGate(binding, f) {
  const errs = []
  if (!SHAPES.includes(f.shape)) return [`${f.file}: unknown shape ${JSON.stringify(f.shape)}`]
  const verdicts = JSON.stringify({ verdicts: f.verdicts ?? {}, default: f.default ?? null })
  let g
  try { g = binding.ToolGate.fromVerdicts(f.shape, verdicts) } catch (err) { return [`${f.file}: fromVerdicts: ${message(err)}`] }
  const step = (at, call, want) => {
    let raw
    try { raw = call() } catch (err) { errs.push(`${at}: ${message(err)}`); return undefined }
    const got = decoded(raw, at, errs)
    if (got !== undefined) check(want, got, at, errs)
    return raw
  }
  if (f.request) {
    const at = `${f.file} request`
    const raw = step(at, () => g.filterRequest(text(f.request.fields)), f.request.expect)
    if (typeof f.request.raw_contains === 'string' && typeof raw === 'string' && !raw.includes(f.request.raw_contains)) {
      errs.push(`${at}: raw answer lacks ${f.request.raw_contains}: ${raw}`)
    }
  }
  if (f.reply) step(`${f.file} reply`, () => g.reply(text(f.reply.body)), f.reply.expect)
  for (const [i, e] of (f.events ?? []).entries()) step(`${f.file} event ${i + 1}`, () => g.event(text(e.payload)), e.expect)
  if (f.finish) step(`${f.file} finish`, () => g.finish(), f.finish)
  return errs
}

/** Every MCP gate fixture (`M*.json`, `S*.json`) in `../mcp_gate/`, as tests/mcp_gate.rs reads them. */
export function loadMcpFixtures() {
  return load(MCP_DIR, () => true)
}

/** The least count tests/mcp_gate.rs asserts; a binding test asserts it too. */
export const MIN_MCP_FIXTURES = 24

/** Decode the JSON-text members of an MCP gate answer (`message`, `answer`). */
function decodedMcp(raw, at, errs) {
  const v = answer(raw, at, errs)
  if (!isObj(v)) return v
  for (const k of ['message', 'answer']) {
    if (typeof v[k] !== 'string') continue
    try { v[k] = JSON.parse(v[k]) } catch { errs.push(`${at}: ${k} is not JSON text: ${raw}`) }
  }
  return v
}

/** The snapshot a `S*` fixture runs over, built from its `snapshot` part (as tests/mcp_gate.rs `world`). */
async function mcpWorld(binding, w) {
  const parts = JSON.stringify({ workspaces: w.workspaces, bindings: w.bindings })
  const tools = JSON.stringify({ registry: w.registry, unregistered: w.unregistered })
  const assets = JSON.stringify({ assets: w.assets })
  return binding.CatalogSnapshot.build(w.mode, JSON.stringify(w.nodes), 1, parts, tools, undefined, assets)
}

/** Run one MCP gate fixture on one gate (client, server, list and handle-op steps, in order); the errors. */
export async function runMcp(binding, f) {
  const errs = []
  const state = JSON.stringify(f.state)
  let g
  try {
    if (f.snapshot) {
      const snap = await mcpWorld(binding, f.snapshot)
      g = new binding.McpGate(snap, f.workspace, JSON.stringify(f.chain), f.server, state)
    } else {
      const v = JSON.stringify({ verdicts: f.verdicts ?? {}, default: f.default ?? null, servers: f.servers ?? {} })
      g = binding.McpGate.fromVerdicts(v, f.server, state)
    }
  } catch (err) {
    if (typeof f.new_error === 'string') return message(err) === f.new_error ? [] : [`${f.file}: new: want ${f.new_error}, got ${message(err)}`]
    return [`${f.file}: new refused the state: ${message(err)}`]
  }
  if (typeof f.new_error === 'string') return [`${f.file}: new: want ${f.new_error}, got a gate`]
  const empty = await binding.CatalogSnapshot.build('shared', '[]', 1, JSON.stringify({ workspaces: [], bindings: [] }))
  for (const [i, s] of (f.steps ?? []).entries()) {
    const at = `${f.file} step ${i}`
    const input = s.in
    let raw
    try {
      if ('client' in input) raw = g.client(text(input.client))
      else if ('server' in input) raw = g.server(text(input.server))
      else if ('list' in input) raw = g.list(JSON.stringify(input.list.id), input.list.method, text(input.list.snapshot))
      else if ('op' in input) {
        raw = binding.catalogHandle(text(input.op))
        const viaSnapshot = empty.handle(text(input.op))
        if (raw !== viaSnapshot) errs.push(`${at}: handle ${raw} != snapshot ${viaSnapshot}`)
      } else { errs.push(`${at}: unknown input`); continue }
    } catch (err) { errs.push(`${at}: ${message(err)}`); continue }
    const got = decodedMcp(raw, at, errs)
    if (got !== undefined) check(s.out, got, at, errs)
    if (typeof s.raw_lacks === 'string' && typeof raw === 'string' && raw.includes(s.raw_lacks)) errs.push(`${at}: raw answer holds ${s.raw_lacks}: ${raw}`)
    if (typeof s.raw_message === 'string' && isObj(got) && JSON.parse(raw).message !== s.raw_message) errs.push(`${at}: message is not the client's bytes`)
  }
  return errs
}

/** Every contract 7 case (`A*.json`) in `agent_decide/`, as tests/agent_decide.rs reads them. */
export function loadAgentCases() {
  return load(AGENT_DIR, () => true)
}

/** The least count tests/agent_decide.rs asserts; a binding test asserts it too. */
export const MIN_AGENT_CASES = 30

/**
 * Run one contract 7 case (the rules of tests/agent_decide.rs): every pair statelessly and through a snapshot, except
 * that a request expecting `missing_mode` runs only statelessly; a `request_text` case (raw JSON with a repeated key)
 * goes through `catalogHandle` as text and a snapshot of its world answers a repeated-key request. The errors.
 */
export async function runAgentCase(binding, c) {
  const errs = []
  if (typeof c.request_text === 'string') {
    const at = `${c.file} request_text`
    try {
      const got = answer(binding.catalogHandle(c.request_text), at, errs)
      if (got !== undefined && !contains(got, c.expect)) errs.push(`${at}: ${c.name} got ${JSON.stringify(got)}`)
      const dup = '{"v":7,"op":"agent_decide","workspace":"ws_ops","workspace":"ws_ops"}'
      const world = JSON.parse(c.request_text)
      const parts = JSON.stringify({ workspaces: world.workspaces ?? [], bindings: world.bindings ?? [] })
      const assets = 'assets' in world ? JSON.stringify({ assets: world.assets }) : undefined
      const snap = await binding.CatalogSnapshot.build(world.mode ?? 'shared', JSON.stringify(world.nodes ?? []), 1, parts, undefined, undefined, assets)
      const viaSnap = answer(snap.handle(dup), `${at} (snapshot)`, errs)
      if (viaSnap !== undefined && !contains(viaSnap, c.expect)) errs.push(`${at} (snapshot): ${c.name} got ${JSON.stringify(viaSnap)}`)
    } catch (err) { errs.push(`${at}: ${message(err)}`) }
    return errs
  }
  const pairs = [{ request: c.request, expect: c.expect }, ...(c.also ?? [])]
  for (const [i, { request, expect }] of pairs.entries()) {
    const at = `${c.file} ${i === 0 ? 'request' : `also ${i}`} (${request && request.op})`
    if (!KNOWN_OPS.has(request && request.op)) { errs.push(`${at}: unknown op`); continue }
    try {
      const got = answer(binding.catalogHandle(JSON.stringify(request)), at, errs)
      if (got !== undefined && !contains(got, expect)) errs.push(`${at}: ${c.name} got ${JSON.stringify(got)}`)
    } catch (err) { errs.push(`${at}: ${message(err)}`) }
    if (isObj(expect) && expect.error === 'missing_mode') continue
    try {
      const got = answer(await throughASnapshot(binding, request), `${at} (snapshot)`, errs)
      if (got !== undefined && !contains(got, expect)) errs.push(`${at} (snapshot): ${c.name} got ${JSON.stringify(got)}`)
    } catch (err) { errs.push(`${at} (snapshot): ${message(err)}`) }
  }
  return errs
}

/** The matcher fails when it should (the same probes as tests/tool_gate.rs); the errors. */
export function selfCheck() {
  const bad = (w, g) => { const e = []; check(w, g, '$', e); return e.length > 0 }
  const probes = [
    [bad({ a: 1 }, { a: 2 }), true], [bad([1], [1, 2]), true], [bad({ $absent: true }, 1), true],
    [bad({ $contains: { x: 1 } }, [{ x: 2 }]), true], [bad({ a: { $absent: true } }, { b: 1 }), false],
    [bad({ refuse: null }, { ok: true }), false], [bad({ a: { b: 1 } }, { a: { b: 1, c: 2 } }), false],
    // the case matcher (conformance.rs `contains`)
    [!contains({ a: 1 }, { a: null }), true], [!contains({ a: [{ x: 1, y: 2 }] }, { a: [{ x: 1 }] }), true],
    [!contains({ a: { b: 1, c: 2 } }, { a: { b: 1 } }), false], [!contains({ a: 1 }, { a: 1, b: 2 }), true],
  ]
  return probes.flatMap(([got, want], i) => (got === want ? [] : [`matcher probe ${i + 1} failed`]))
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  if (process.argv.includes('--list')) {
    const cases = loadCases()
    const fixtures = loadGateFixtures()
    const errs = selfCheck()
    for (const c of cases) {
      for (const r of [c.request, ...(c.also ?? []).map((a) => a.request)]) {
        if (!KNOWN_OPS.has(r && r.op)) errs.push(`${c.file}: unknown op ${JSON.stringify(r && r.op)}`)
      }
    }
    for (const f of fixtures) if (!SHAPES.includes(f.shape)) errs.push(`${f.file}: unknown shape ${JSON.stringify(f.shape)}`)
    console.log(`conformance cases: ${cases.length}`)
    console.log(`tool-gate fixtures: ${fixtures.length}`)
    for (const e of errs) console.error(e)
    process.exit(errs.length || cases.length < MIN_CASES || fixtures.length < MIN_FIXTURES ? 1 : 0)
  } else {
    console.error('usage: node run.mjs --list   (a binding test imports loadCases, loadGateFixtures, runCase, runGate)')
    process.exit(2)
  }
}
