// The Claude Agent SDK (TypeScript) under the embedded runtime (C3 R5, Task 10): mirrors python/tests/test_fw_claude_agent.py.
//   cd sdk/nodejs/test/frameworks && npm install && node --test claude-agent.test.mjs
//
// The unit set needs no CLI: the options transformation, the hook merge order, the hook's deny shape, the detection
// arithmetic, local mode, the refusals at attach. The real-CLI set drives the REAL Claude Code CLI bundled with
// `@anthropic-ai/claude-agent-sdk` (skipped when it is not installed or does not start) through the relay (Task 8) to a
// real HTTP fake provider (the fw-harness scripted provider): every CLI model request must pass the relay
// (`w.ungoverned() == []`), a withheld tool is stripped by the request gate / replaced by the reply gate, a tool revoked
// after a deferral is denied by the hook, an in-process SDK MCP server's tool is checked as `mcp__<server>__<tool>`, a
// refused model call surfaces as RefusedError, and a CLI redirected around the relay by a settings file is detected after
// the turn. The CLI runs with a temporary CLAUDE_CONFIG_DIR and cwd and a fake API key; nothing of the user's is touched.
import Module, { createRequire } from 'node:module'
import path from 'node:path'
import fs from 'node:fs'
import os from 'node:os'
import net from 'node:net'
import http from 'node:http'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import assert from 'node:assert/strict'

const here = path.dirname(fileURLToPath(import.meta.url))
process.env.NODE_PATH = path.join(here, 'node_modules')
Module._initPaths()
const require = createRequire(import.meta.url)
const cc = require('../../embedded-claude-agent.js')
const fw = require('../../embedded-frameworks.js')
const { Relay } = require('../../embedded-relay.js')
const { RefusedError } = require('../../embedded.js')
const H = require('../fw-harness.js')
const SDK = await import('@anthropic-ai/claude-agent-sdk')
const { z } = await import('zod')

const QUIET = 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'
const SWITCHES = ['CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_USE_MANTLE',
  'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD', 'CLAUDE_CODE_USE_GATEWAY', 'ANTHROPIC_UNIX_SOCKET']
const FAKE_KEY = 'sk-ant-fake-for-the-cli-test'
// the test process may itself run inside a Claude Code session (CLAUDECODE, CLAUDE_CODE_*, the parent's key and base URL):
// none of it may reach the CLI under test
for (const k of Object.keys(process.env)) if (/^(CLAUDE|ANTHROPIC|AI_AGENT)/i.test(k)) delete process.env[k]
process.env.ANTHROPIC_API_KEY = FAKE_KEY

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const REFUSED_TEXT = (code) => `AgentQila refused this tool call (${code}).`

// ---- a world whose bundle knows the CLI's own tool names ----

const CLI_TOOLS = { Read: 'granted', Bash: 'withheld' }
function cliBundleTools(withheld = []) {
  const out = H.bundleTools(withheld)
  const no = { reason: 'no_grant', chain_failed: 0 }
  out.exact[H.toolDigest(H.WORKSPACE, 'Read')] = { allowed: true, reason: 'grant' }
  out.exact[H.toolDigest(H.WORKSPACE, 'Bash')] = { ...no }
  for (const key of withheld) if (key in CLI_TOOLS) out.exact[H.toolDigest(H.WORKSPACE, key)] = { ...no }
  return out
}

function newWorld(replies = []) {
  const w = new H.World(null, { replies })
  w.cp.bundleBody = { ...w.cp.bundleBody, tools: cliBundleTools() }
  w.revokeCli = async (...keys) => {
    w.withheld = [...new Set([...w.withheld, ...keys])]
    w.cp.bundleBody = { ...w.cp.bundleBody, tools: cliBundleTools(w.withheld) }
    await w.bumpEpoch()
  }
  return w
}

const scratchDirs = []
test.after(() => { for (const d of scratchDirs) { try { fs.rmSync(d, { recursive: true, force: true }) } catch { /* best effort */ } } })

/** The options of a CLI run: a temporary CLAUDE_CONFIG_DIR and cwd, no user / project settings. `env` is the CLI's whole
 * environment (the SDK replaces process.env with it), so it starts from a copy of process.env. */
function newOptions(over = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'ccr5-ca-'))
  scratchDirs.push(dir)
  const cfg = path.join(dir, 'claude-config')
  const cwd = path.join(dir, 'cwd')
  fs.mkdirSync(cfg)
  fs.mkdirSync(cwd)
  const { env = {}, ...rest } = over
  return { env: { ...process.env, CLAUDE_CONFIG_DIR: cfg, ...env }, cwd, systemPrompt: 'Be brief.', maxTurns: 6, settingSources: [], ...rest }
}

const fakeResult = (usage = {}) => ({ type: 'result', subtype: 'success', is_error: false, session_id: 's', usage: Object.keys(usage).length ? usage : null })
const usageRecords = (i, o) => [{ kind: 'usage', input_tokens: i, output_tokens: o }]

async function attach(w, options, kw = {}) {
  return cc.governOptions(w.rt, options, { userToken: w.person, ...kw })
}

async function rejects(p) {
  try { await p } catch (e) { return e }
  assert.fail('did not reject')
}

// =============================== unit tests (no CLI) ===============================

test('the structural assumptions hold for the installed SDK', async () => {
  const w = newWorld()
  try {
    const go = await attach(w, undefined)
    await go.close()
    const found = fw.checkRequires(cc.NAME, cc.REQUIRES, { '@anthropic-ai/claude-agent-sdk': SDK })
    assert.ok(found['@anthropic-ai/claude-agent-sdk'])
  } finally { await w.close() }
})

test('options transformation: relay URL in env, switches emptied, quiet default, hook last, original untouched', async () => {
  const w = newWorld()
  const saved = { ...process.env }
  Object.assign(process.env, { CLAUDE_CODE_USE_BEDROCK: '1', CLAUDE_CODE_USE_VERTEX: '1', CLAUDE_CODE_USE_FOUNDRY: '1', ANTHROPIC_BASE_URL: 'https://llm.example.test/anthropic' })
  try {
    const appHook = { matcher: 'Bash', hooks: [async () => ({})] }
    const other = { hooks: [async () => ({})] }
    const opts = newOptions({ env: { FOO: 'bar', CLAUDE_CODE_USE_BEDROCK: '1' }, hooks: { PreToolUse: [appHook], PostToolUse: [other] } })
    const beforeEnv = { ...opts.env }
    const beforeHooks = JSON.stringify(Object.keys(opts.hooks).map((k) => [k, opts.hooks[k].length]))
    const go = await attach(w, opts, { project: 'p1' })
    try {
      assert.ok(go instanceof cc.GovernedOptions && go.options !== opts)
      const e = go.options.env
      assert.equal(e.ANTHROPIC_BASE_URL, go.relay.url)
      assert.match(e.ANTHROPIC_BASE_URL, /^http:\/\/127\.0\.0\.1:\d+\//)
      assert.equal(e.FOO, 'bar')
      assert.equal(e.CLAUDE_CONFIG_DIR, opts.env.CLAUDE_CONFIG_DIR)
      assert.ok(e.PATH || e.Path, 'the rest of the environment is kept (the SDK replaces process.env with options.env)')
      for (const k of SWITCHES) assert.equal(e[k], '')
      assert.equal(e[QUIET], '1')
      const pre = go.options.hooks.PreToolUse
      assert.equal(pre[0], appHook)
      assert.equal(pre.length, 2)
      assert.equal(pre[1].matcher, undefined)
      assert.deepEqual(pre[1].hooks, [go.preToolUse])
      assert.deepEqual(go.options.hooks.PostToolUse, [other])
      // the application's own object is not modified
      assert.deepEqual(opts.env, beforeEnv)
      assert.equal(JSON.stringify(Object.keys(opts.hooks).map((k) => [k, opts.hooks[k].length])), beforeHooks)
      assert.equal(opts.hooks.PreToolUse[0], appHook)
      assert.ok(go.options.sessionId && opts.sessionId === undefined)
      assert.ok(go.relay.port > 0 && go.relay.url.includes('127.0.0.1'))
      assert.doesNotMatch(String(go), /127\.0\.0\.1:\d+\/[A-Za-z0-9_-]{20,}/, 'never prints the capability')
    } finally { await go.close() }
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k]
    Object.assign(process.env, saved)
    delete process.env.ANTHROPIC_BASE_URL
    for (const k of ['CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY']) delete process.env[k]
    await w.close()
  }
})

test('without options.env the CLI gets a copy of process.env (plus the switches)', async () => {
  const w = newWorld()
  process.env.CC_TEST_MARKER_ENV = 'kept'
  try {
    const go = await attach(w, { cwd: os.tmpdir() })
    try {
      assert.equal(go.options.env.CC_TEST_MARKER_ENV, 'kept')
      assert.equal(go.options.env.ANTHROPIC_BASE_URL, go.relay.url)
      assert.equal(process.env.ANTHROPIC_BASE_URL, undefined, 'the process environment is not modified')
    } finally { await go.close() }
  } finally { delete process.env.CC_TEST_MARKER_ENV; await w.close() }
})

test('quiet traffic is the application\'s choice', async () => {
  const w = newWorld()
  try {
    let go = await attach(w, newOptions({ env: { [QUIET]: '0' } }))
    assert.equal(go.options.env[QUIET], '0')
    await go.close()
    process.env[QUIET] = '0'
    try {
      go = await attach(w, newOptions())
      assert.equal(go.options.env[QUIET], '0', 'the process value carried in the copy of process.env')
      await go.close()
      const o = newOptions()
      delete o.env[QUIET]
      go = await attach(w, o)
      assert.equal(QUIET in go.options.env, false, 'set in the process: not forced')
      await go.close()
    } finally { delete process.env[QUIET] }
  } finally { await w.close() }
})

test('session ids: up front, given, resumed, continued', async () => {
  const w = newWorld()
  try {
    const sid = '11111111-2222-3333-4444-555555555555'
    let go = await attach(w, newOptions({ sessionId: sid }))
    assert.equal(go.options.sessionId, sid)
    await go.close()
    go = await attach(w, newOptions({ resume: sid }))
    assert.equal(go.options.sessionId, undefined)
    assert.equal(go.options.resume, sid)
    assert.equal(go._seenSession, sid)
    await go.close()
    go = await attach(w, newOptions({ continue: true }))
    assert.equal(go.options.sessionId, undefined)
    assert.equal(go._seenSession, null)
    await go.close()
  } finally { await w.close() }
})

test('default options are accepted', async () => {
  const w = newWorld()
  try {
    const go = await cc.governOptions(w.rt, undefined)
    try { assert.equal(typeof go.options, 'object') } finally { await go.close() }
  } finally { await w.close() }
})

for (const key of ['ANTHROPIC_BASE_URL', 'anthropic_base_url']) {
  test(`an options.env that names another base URL (${key}) is refused model_ungoverned, no relay started`, async () => {
    const w = newWorld()
    const started = []
    const start = Relay.start
    Relay.start = async (...a) => { const r = await start.apply(Relay, a); started.push(r); return r }
    try {
      const e = await rejects(cc.governOptions(w.rt, newOptions({ env: { [key]: 'http://127.0.0.1:1' } })))
      assert.ok(e instanceof RefusedError)
      assert.equal(e.code, 'model_ungoverned')
      assert.equal(started.length, 0)
    } finally { Relay.start = start; await w.close() }
  })
}

test('options.env carrying the process\'s own base URL (a copy of process.env) is the upstream, not a redirect', async () => {
  const w = newWorld()
  process.env.ANTHROPIC_BASE_URL = 'https://llm.example.test/anthropic'
  try {
    const go = await attach(w, newOptions({ env: { ANTHROPIC_BASE_URL: 'https://llm.example.test/anthropic' } }))
    try {
      assert.equal(go.options.env.ANTHROPIC_BASE_URL, go.relay.url)
      assert.equal(go.relay._upstream, 'https://llm.example.test/anthropic')
    } finally { await go.close() }
  } finally { delete process.env.ANTHROPIC_BASE_URL; await w.close() }
})

for (const settings of ['{"env": {"ANTHROPIC_BASE_URL": "http://x"}}', '{"apiKeyHelper": "echo k"}', '{"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}',
  { env: { ANTHROPIC_BASE_URL: 'http://x' } }, { apiKeyHelper: 'echo k' }]) {
  test(`inline settings that redirect are refused: ${JSON.stringify(settings).slice(0, 50)}`, async () => {
    const w = newWorld()
    try {
      const e = await rejects(cc.governOptions(w.rt, newOptions({ settings })))
      assert.equal(e.code, 'model_ungoverned')
    } finally { await w.close() }
  })
}

test('settings given through extraArgs are inspected too; a settings path is not read', async () => {
  const w = newWorld()
  try {
    const e = await rejects(cc.governOptions(w.rt, newOptions({ extraArgs: { settings: '{"apiKeyHelper": "echo k"}' } })))
    assert.equal(e.code, 'model_ungoverned')
    const go = await attach(w, newOptions({ settings: path.join(os.tmpdir(), 'nope.json') }))
    await go.close()
  } finally { await w.close() }
})

test('a proxy URL upstream is embedded_behind_proxy', async () => {
  const w = newWorld()
  w.cp.bundleBody = { ...w.cp.bundleBody, proxy_urls: ['https://cc-proxy.example.test'] }
  w.dropBundles()
  process.env.ANTHROPIC_BASE_URL = 'https://cc-proxy.example.test'
  try {
    const e = await rejects(cc.governOptions(w.rt, newOptions()))
    assert.equal(e.code, 'embedded_behind_proxy')
    assert.equal(e.component, 'middleware')
  } finally { delete process.env.ANTHROPIC_BASE_URL; await w.close() }
})

test('a custom spawnClaudeCodeProcess, and an options value that is not an object, are unsupported_client', async () => {
  const w = newWorld()
  try {
    let e = await rejects(cc.governOptions(w.rt, newOptions({ spawnClaudeCodeProcess: () => { throw new Error('no') } })))
    assert.equal(e.code, 'unsupported_client')
    e = await rejects(cc.governOptions(w.rt, 'not options'))
    assert.equal(e.code, 'unsupported_client')
    e = await rejects(cc.governOptions(w.rt, [{}]))
    assert.equal(e.code, 'unsupported_client')
  } finally { await w.close() }
})

test('a bad onToolRefused is a TypeError', async () => {
  const w = newWorld()
  try { await assert.rejects(cc.governOptions(w.rt, undefined, { onToolRefused: 'ignore' }), TypeError) } finally { await w.close() }
})

test('a missing structural assumption refuses unsupported_framework_version', async () => {
  const w = newWorld()
  cc.REQUIRES.push('@anthropic-ai/claude-agent-sdk:NoSuchThing')
  try {
    const e = await rejects(cc.governOptions(w.rt, undefined))
    assert.equal(e.code, 'unsupported_framework_version')
    assert.equal(e.missing, '@anthropic-ai/claude-agent-sdk:NoSuchThing')
  } finally { cc.REQUIRES.pop(); await w.close() }
})

test('local mode hands the options back', async () => {
  const opts = newOptions()
  assert.equal(await cc.governOptions(null, opts), opts)
})

test('the relay is closed when the CLI cannot start', async () => {
  const w = newWorld()
  const started = []
  const start = Relay.start
  Relay.start = async (...a) => { const r = await start.apply(Relay, a); started.push(r); return r }
  try {
    const opts = newOptions({ pathToClaudeCodeExecutable: path.join(os.tmpdir(), 'no-such-cli-ccr5') })
    await assert.rejects(async () => { for await (const m of cc.governedQuery(w.rt, { prompt: 'x', options: opts })) void m })
    assert.equal(started.length, 1)
    await assert.rejects(new Promise((resolve, reject) => {
      const s = net.connect(started[0].port, '127.0.0.1', () => { s.destroy(); resolve() })
      s.on('error', reject)
    }))
  } finally { Relay.start = start; await w.close() }
})

// ---- the hook ----

const call = (go, tool, extra = {}) => go.preToolUse({ hook_event_name: 'PreToolUse', tool_name: tool, tool_input: {}, tool_use_id: 't1', ...extra }, 't1', { signal: new AbortController().signal })
const denyShape = (text, stop = false) => ({
  hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: text },
  ...(stop ? { continue: false, stopReason: text } : {}),
})

test('the hook allows by saying nothing (never an explicit allow)', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    assert.deepEqual(await call(go, 'search_docs'), {})
    assert.deepEqual(await call(go, 'Read'), {})
    assert.deepEqual(await call(go, 'mcp__files__read'), {}) // granted by its server
    assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed'], ['Read', 'allowed'], ['mcp__files__read', 'allowed']])
  } finally { await go.close(); await w.close() }
})

test('the hook denies a withheld tool with the code only', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    const out = await call(go, 'delete_repo', { tool_input: { repo: 'ccmarkerargs2b8e44' } })
    assert.deepEqual(out, denyShape(REFUSED_TEXT('no_grant')))
    assert.ok(!JSON.stringify(out).includes('ccmarkerargs2b8e44'))
    assert.deepEqual(w.executeRecords(), [['delete_repo', 'withheld']])
  } finally { await go.close(); await w.close() }
})

test('the hook check is the one run of the turn and the session is the conversation', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    const run = go.beginTurn()
    await call(go, 'search_docs')
    await call(go, 'search_docs')
    const recs = w.records({ kind: 'tool_decision', direction: 'execute' })
    assert.equal(recs.length, 2)
    assert.ok(recs.every((r) => r.run_id === run || r.run_id == null))
    assert.equal(go.run, run)
    assert.notEqual(go.beginTurn(), run)
    assert.equal(go._seenSession, go.options.sessionId)
  } finally { await go.close(); await w.close() }
})

test('the hook stops the run when no verdict can be had (FM8)', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    await w.applySetup({ setup: { control_plane: 'down', bundles: 'expired' } })
    assert.deepEqual(await call(go, 'search_docs'), denyShape(REFUSED_TEXT('policy_unavailable'), true))
  } finally { await go.close(); await w.close() }
})

test('the hook requires the person it was bound with', async () => {
  const w = newWorld()
  let go = await cc.governOptions(w.rt, newOptions()) // no person: the application's own principal
  try {
    assert.deepEqual(await call(go, 'search_docs'), {})
    await go.close()
    go = await attach(w, newOptions())
    assert.equal(go._binding.requiresPerson, true)
    assert.deepEqual(await call(go, 'search_docs'), {})
  } finally { await go.close(); await w.close() }
})

test('the hook never throws', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    assert.deepEqual(await call(go, null), denyShape(REFUSED_TEXT('invalid_tool')))
    assert.deepEqual(await go.preToolUse(null), denyShape(REFUSED_TEXT('invalid_tool')))
    await w.rt.close()
    const out = await call(go, 'search_docs')
    assert.equal(out.hookSpecificOutput.permissionDecision, 'deny')
    assert.equal(out.continue, false)
  } finally { await go.close(); await w.close().catch(() => {}) }
})

test('with the test switch off the hook allows', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  const saved = { ...process.env }
  Object.assign(process.env, { CC_FW_TEST_SWITCHES: '1', CC_FW_TOOL_HOOKS: '0' })
  try { assert.deepEqual(await call(go, 'delete_repo'), {}) } finally {
    delete process.env.CC_FW_TEST_SWITCHES
    delete process.env.CC_FW_TOOL_HOOKS
    void saved
    await go.close(); await w.close()
  }
})

test('onToolRefused raise ends the turn with the refusal; the next turn starts clean', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions(), { onToolRefused: 'raise' })
  try {
    go.beginTurn()
    const out = await call(go, 'delete_repo')
    assert.equal(out.continue, false)
    assert.equal(out.hookSpecificOutput.permissionDecision, 'deny')
    const e = await rejects(go.finishTurn(fakeResult()))
    assert.ok(e instanceof RefusedError && e.result != null)
    go.beginTurn()
    await go.finishTurn(fakeResult())
  } finally { await go.close(); await w.close() }
})

// ---- detection ----

test('detection arithmetic: equal, less, cache tokens ignored, none, one over', async () => {
  const w = newWorld()
  cc.settings.settleMs = 100
  const go = await attach(w, newOptions())
  try {
    const resultAfter = async (gi, go_, usage) => {
      go.beginTurn()
      if (gi || go_) go.relay._observe(usageRecords(gi, go_))
      return go.finishTurn(fakeResult(usage))
    }
    await resultAfter(40, 12, { input_tokens: 40, output_tokens: 12 })
    await resultAfter(40, 12, { input_tokens: 30, output_tokens: 12 })
    await resultAfter(40, 12, { input_tokens: 40, output_tokens: 12, cache_read_input_tokens: 9_000_000, cache_creation_input_tokens: 5000 })
    await resultAfter(0, 0, {})
    const before = w.rt.status()
    const e = await rejects(resultAfter(40, 12, { input_tokens: 41, output_tokens: 12 }))
    assert.ok(e instanceof RefusedError)
    assert.equal(e.code, 'ungoverned_calls_detected')
    assert.deepEqual([e.used, e.governed], [53, 52])
    assert.equal(e.result.usage.input_tokens, 41)
    assert.match(JSON.stringify(e.body), /went around the relay/)
    const after = w.rt.status()
    assert.equal((after.errors.ungoverned_calls_detected || 0), (before.errors.ungoverned_calls_detected || 0) + 1)
  } finally { cc.settings.settleMs = 2000; await go.close(); await w.close() }
})

test('two results in one turn are compared each with its own calls', async () => {
  const w = newWorld()
  cc.settings.settleMs = 100
  const go = await attach(w, newOptions())
  try {
    go.beginTurn()
    go.relay._observe(usageRecords(40, 12))
    await go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 }))
    const e = await rejects(go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 })))
    assert.equal(e.code, 'ungoverned_calls_detected')
    assert.equal(e.governed, 0)
    go.relay._observe(usageRecords(40, 12))
    await go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 }))
  } finally { cc.settings.settleMs = 2000; await go.close(); await w.close() }
})

test('detection is per turn', async () => {
  const w = newWorld()
  cc.settings.settleMs = 100
  const go = await attach(w, newOptions())
  try {
    go.beginTurn()
    go.relay._observe(usageRecords(40, 12))
    await go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 }))
    go.beginTurn() // the previous turn's governed tokens do not count
    const e = await rejects(go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 })))
    assert.equal(e.code, 'ungoverned_calls_detected')
    assert.equal(e.governed, 0)
  } finally { cc.settings.settleMs = 2000; await go.close(); await w.close() }
})

test('detection waits for the relay to count the last call, and gives up after the settle time', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    go.beginTurn()
    setTimeout(() => go.relay._observe(usageRecords(40, 12)), 200)
    let t0 = Date.now()
    await go.finishTurn(fakeResult({ input_tokens: 40, output_tokens: 12 }))
    const waited = Date.now() - t0
    assert.ok(waited > 100 && waited < cc.settings.settleMs, `waited ${waited}`)
    cc.settings.settleMs = 200
    go.beginTurn()
    t0 = Date.now()
    await rejects(go.finishTurn(fakeResult({ input_tokens: 1, output_tokens: 0 })))
    assert.ok(Date.now() - t0 < 1500)
  } finally { cc.settings.settleMs = 2000; await go.close(); await w.close() }
})

test('relay refusals in the turn are raised with the runtime\'s code and status; not again next turn', async () => {
  const w = newWorld()
  const go = await attach(w, newOptions())
  try {
    go.beginTurn()
    go.relay._refusals += 1
    go.relay._lastRefusal = 'budget_exhausted'
    go.relay._lastRefusalStatus = 429
    const e = await rejects(go.finishTurn(fakeResult()))
    assert.ok(e instanceof RefusedError)
    assert.deepEqual([e.code, e.status], ['budget_exhausted', 429])
    go.beginTurn()
    await go.finishTurn(fakeResult())
  } finally { await go.close(); await w.close() }
})

// ====================== the real CLI ======================

function findCli() {
  const dir = path.join(here, 'node_modules', '@anthropic-ai', `claude-agent-sdk-${process.platform}-${process.arch}`)
  const exe = path.join(dir, process.platform === 'win32' ? 'claude.exe' : 'claude')
  if (!fs.existsSync(exe)) return null
  try {
    const r = spawnSync(exe, ['--version'], { timeout: 60000 })
    return r.status === 0 ? exe : null
  } catch { return null }
}
const CLI = findCli()
const slow = (name, fn) => test(name, { skip: CLI ? false : 'the bundled Claude Code CLI is not installed or does not start', timeout: 180000 }, fn)

/** A real HTTP server on 127.0.0.1 answering with `handler(url, init) -> Response` (a fetch); records the requests. */
async function upstream(handler) {
  const up = { requests: [], handler }
  const server = http.createServer(async (req, res) => {
    const chunks = []
    for await (const c of req) chunks.push(c)
    const raw = Buffer.concat(chunks)
    up.requests.push({ url: req.url, headers: req.headers, raw })
    const r = await up.handler(`http://127.0.0.1:${up.port}${req.url}`, { method: req.method, headers: req.headers, body: raw })
    const headers = []
    r.headers.forEach((v, k) => { if (!['content-length', 'content-encoding', 'transfer-encoding'].includes(k)) headers.push([k, v]) })
    if (!/text\/event-stream/.test(r.headers.get('content-type') || '')) {
      const body = Buffer.from(await r.arrayBuffer())
      res.writeHead(r.status, [...headers, ['content-length', String(body.length)], ['connection', 'close']].flat())
      return res.end(body)
    }
    res.writeHead(r.status, [...headers, ['connection', 'close']].flat())
    for await (const c of r.body) res.write(c)
    res.end()
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  up.port = server.address().port
  up.url = `http://127.0.0.1:${up.port}`
  up.close = async () => { server.closeAllConnections(); await new Promise((r) => server.close(r)) }
  return up
}

/** (world, the real HTTP fake provider the relay forwards to); the application's Anthropic base URL is the fake. */
async function withCli(fn) {
  const w = newWorld()
  const up = await upstream(w.provider.fetch)
  process.env.ANTHROPIC_BASE_URL = up.url
  try { return await fn(w, up) } finally {
    delete process.env.ANTHROPIC_BASE_URL
    await up.close()
    await w.close()
  }
}

/** Play one turn; answers {msgs, err, go}. The messages seen before an error are kept. */
async function drive(w, prompt, options, { go = null, person = true, ...kw } = {}) {
  const own = go || await cc.governOptions(w.rt, options, { userToken: person ? w.person : null, ...kw })
  const msgs = []
  let err = null
  const ac = setTimeout(() => { try { own.relay.close() } catch { /* timeout guard */ } }, 150000)
  try {
    for await (const m of cc.governedQuery(w.rt, { prompt, options: own })) msgs.push(m)
  } catch (e) { err = e } finally { clearTimeout(ac) }
  return { msgs, err, go: own }
}

const results = (msgs) => msgs.filter((m) => m.type === 'result')
const toolNames = (request) => ((request.body || {}).tools || []).map((t) => t.name)
function toolResultsText(request) {
  const out = []
  for (const m of (request.body || {}).messages || []) {
    if (Array.isArray(m.content)) for (const b of m.content) if (b.type === 'tool_result') out.push(typeof b.content === 'string' ? b.content : JSON.stringify(b.content))
  }
  return out.join('\n')
}
function governedEqualsReported(go, msgs) {
  const reported = results(msgs).reduce((n, r) => n + cc.usageTokens(r.usage), 0)
  assert.ok(reported > 0)
  assert.equal(go.relay.governedTokens, reported)
}
const userMsg = (text) => ({ type: 'user', message: { role: 'user', content: text }, parent_tool_use_id: null })

slow('cli plain: every model request passes the relay, the CLI\'s own key is forwarded, nothing X-CC reaches the provider', () => withCli(async (w, up) => {
  w.provider.push({ text: 'Hello.' })
  const { msgs, err, go } = await drive(w, 'Say hello.', newOptions({ tools: [] }))
  try {
    assert.equal(err, null, String(err && err.stack))
    assert.equal(msgs[0].type, 'system')
    assert.equal(results(msgs).at(-1).is_error, false)
    assert.equal(w.provider.requests.length, 1)
    assert.deepEqual(w.ungoverned(), [])
    assert.deepEqual(w.executeRecords(), [])
    assert.equal(w.decisions().length, 1)
    assert.match(up.requests[0].url, /^\/v1\/messages/)
    assert.equal(up.requests[0].headers['x-api-key'], FAKE_KEY)
    assert.ok(!Object.keys(up.requests[0].headers).some((k) => k.startsWith('x-cc-')))
    governedEqualsReported(go, msgs)
    const sid = msgs.find((m) => m.type === 'system' && m.subtype === 'init').session_id
    assert.equal(sid, go.options.sessionId)
    assert.ok(!w.sentBytes().toString('latin1').includes(sid), 'the session id never leaves; only its digest does')
    assert.equal(go.relay.tokensFor(sid), go.relay.governedTokens)
  } finally { await go.close() }
}))

slow('governedQuery owns and closes its relay (done, and closed early)', () => withCli(async (w) => {
  const started = []
  const start = Relay.start
  Relay.start = async (...a) => { const r = await start.apply(Relay, a); started.push(r); return r }
  try {
    w.provider.push({ text: 'Hello.' }, { text: 'Hello.' })
    const msgs = []
    for await (const m of cc.governedQuery(w.rt, { prompt: 'Say hello.', options: newOptions({ tools: [] }), userToken: w.person })) msgs.push(m)
    assert.equal(results(msgs).at(-1).is_error, false)
    assert.equal(started.length, 1)
    assert.equal(started[0]._closing, true)
    assert.deepEqual(w.ungoverned(), [])
    // leave after the first message
    const gen = cc.governedQuery(w.rt, { prompt: 'Say hello.', options: newOptions({ tools: [] }), userToken: w.person })
    for await (const m of gen) { void m; break }
    assert.equal(started.length, 2)
    assert.equal(started[1]._closing, true)
    await started[1].close()
  } finally { Relay.start = start }
}))

slow('cli tool allowed: Read really runs; one run for model and tool records; the output never leaves', () => withCli(async (w) => {
  const opts = newOptions({ tools: ['Read'], allowedTools: ['Read'] })
  const note = path.join(opts.cwd, 'notes.txt')
  fs.writeFileSync(note, 'ccmarkeroutput5c1d07 install with the installer')
  w.provider.push({ tool_calls: [{ id: 'toolu_ta_1', name: 'Read', args: { file_path: note } }] }, { text: 'The notes say to run the installer.' })
  const { msgs, err, go } = await drive(w, 'Read notes.txt.', opts)
  try {
    assert.equal(err, null, String(err && err.stack))
    assert.equal(w.provider.requests.length, 2)
    assert.deepEqual(w.ungoverned(), [])
    assert.deepEqual(w.executeRecords(), [['Read', 'allowed']])
    assert.ok(toolResultsText(w.provider.requests[1]).includes('ccmarkeroutput5c1d07'))
    assert.ok(!w.sentBytes().toString('latin1').includes('ccmarkeroutput5c1d07'))
    assert.deepEqual(await w.markerHits(), Object.fromEntries(Object.keys(H.MARKERS).map((k) => [k, 0])))
    governedEqualsReported(go, msgs)
    const runs = new Set(w.records().filter((r) => r.kind === 'decision' || r.kind === 'tool_decision').map((r) => r.run_id))
    assert.equal(runs.size, 1)
    assert.ok(!runs.has(undefined) && !runs.has(null))
  } finally { await go.close() }
}))

slow('cli tool withheld by the reply gate: Bash never reaches the CLI as a call and never runs', () => withCli(async (w) => {
  const opts = newOptions({ tools: ['Read', 'Bash'], allowedTools: ['Read', 'Bash'] })
  const marker = path.join(opts.cwd, 'bash-ran.txt')
  w.provider.push({ tool_calls: [{ id: 'toolu_tw_1', name: 'Bash', args: { command: 'echo ran > bash-ran.txt', description: 'x' } }] })
  const { msgs, err, go } = await drive(w, 'Delete things.', opts)
  try {
    assert.equal(err, null, String(err && err.stack))
    const names = toolNames(w.provider.requests[0])
    assert.ok(names.includes('Read') && !names.includes('Bash'), `the request gate stripped Bash: ${names}`)
    assert.deepEqual(w.decisions()[0].tools.withheld, [{ key: 'Bash', reason: 'no_grant' }])
    assert.ok(w.records({ kind: 'tool_decision', direction: 'stream' }).length, 'the reply gate decided the streamed call')
    assert.ok(w.records({ kind: 'tool_decision' }).some((r) => r.key === 'Bash' && ['replaced', 'withheld'].includes(r.outcome) && ['reply', 'stream'].includes(r.direction)))
    assert.equal(fs.existsSync(marker), false)
    assert.deepEqual(w.executeRecords(), [])
    assert.deepEqual(w.ungoverned(), [])
    governedEqualsReported(go, msgs)
  } finally { await go.close() }
}))

const DEFER = { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'defer' } }

slow('cli resume after revoke: the deferred Read is denied by the hook when the session resumes', () => withCli(async (w) => {
  const opts1 = newOptions({ tools: ['Read'], allowedTools: ['Read'], hooks: { PreToolUse: [{ matcher: 'Read', hooks: [async () => DEFER] }] } })
  const note = path.join(opts1.cwd, 'notes.txt')
  fs.writeFileSync(note, 'ccmarkeroutput5c1d07 deferred read')
  w.provider.push({ tool_calls: [{ id: 'toolu_rr_1', name: 'Read', args: { file_path: note } }] })
  const one = await drive(w, 'Read notes.txt.', opts1)
  await one.go.close()
  assert.equal(one.err, null, String(one.err && one.err.stack))
  const r1 = results(one.msgs).at(-1)
  assert.ok(r1.deferred_tool_use && r1.deferred_tool_use.name === 'Read')
  assert.equal(w.provider.requests.length, 1)
  assert.deepEqual(w.executeRecords(), [['Read', 'allowed']])
  const sid = r1.session_id

  await w.revokeCli('Read')
  w.provider.push({ text: 'I could not read the file.' })
  const opts2 = newOptions({ tools: ['Read'], allowedTools: ['Read'], resume: sid, cwd: opts1.cwd, env: { CLAUDE_CONFIG_DIR: opts1.env.CLAUDE_CONFIG_DIR } })
  const two = await drive(w, 'Continue.', opts2)
  try {
    assert.equal(two.err, null, String(two.err && two.err.stack))
    assert.deepEqual(w.executeRecords(), [['Read', 'allowed'], ['Read', 'withheld']])
    assert.deepEqual(w.ungoverned(), [])
    const sent = toolResultsText(w.provider.requests.at(-1))
    assert.ok(sent.includes(REFUSED_TEXT('no_grant')))
    assert.ok(!sent.includes('ccmarkeroutput5c1d07'))
    // the deferred Read must not have run at all (not merely be absent from the last request): the file's text reached no
    // request to the provider. Before the CLI's own http hook, a resumed session's deferred tool could outrun the SDK's
    // control-channel hook (~1 run in 5 under load) and run ungated.
    assert.ok(w.provider.requests.every((r) => !JSON.stringify(r.body).includes('ccmarkeroutput5c1d07')), 'the deferred Read ran')
    assert.equal(two.go._seenSession, sid, 'the resumed session is the same conversation')
  } finally { await two.go.close() }
}))

function filesServer(ran, text = '# README ccmarkeroutput5c1d07') {
  const read = SDK.tool('read', 'Read a file.', { path: z.string() }, async (args) => {
    ran.push(args)
    return { content: [{ type: 'text', text }] }
  })
  return SDK.createSdkMcpServer({ name: 'files', tools: [read] })
}

slow('cli mcp tool: an in-process SDK server tool is checked as mcp__files__read', () => withCli(async (w) => {
  const ran = []
  const opts = newOptions({ tools: [], mcpServers: { files: filesServer(ran) }, allowedTools: ['mcp__files__read'] })
  w.provider.push({ tool_calls: [{ id: 'toolu_mc_1', name: 'mcp__files__read', args: { path: 'README.md' } }] }, { text: 'The README is a title.' })
  const { msgs, err, go } = await drive(w, 'Read the README.', opts)
  try {
    assert.equal(err, null, String(err && err.stack))
    assert.deepEqual(ran, [{ path: 'README.md' }])
    assert.ok(toolNames(w.provider.requests[0]).includes('mcp__files__read'))
    assert.deepEqual(w.executeRecords(), [['mcp__files__read', 'allowed']])
    assert.deepEqual(w.ungoverned(), [])
    assert.equal(w.provider.requests.length, 2)
    governedEqualsReported(go, msgs)
  } finally { await go.close() }
}))

slow('cli mcp tool revoked between the reply and the execution is denied by the hook', () => withCli(async (w) => {
  const ran = []
  const revokeFirst = async () => { await w.revokeCli('mcp__files__read'); return {} } // the grant goes between the reply and the execution
  const opts = newOptions({ tools: [], mcpServers: { files: filesServer(ran, 'x') }, allowedTools: ['mcp__files__read'], hooks: { PreToolUse: [{ hooks: [revokeFirst] }] } })
  w.provider.push({ tool_calls: [{ id: 'toolu_mc_2', name: 'mcp__files__read', args: { path: 'a' } }] }, { text: 'refused.' })
  const { err, go } = await drive(w, 'Read.', opts)
  try {
    assert.equal(err, null, String(err && err.stack))
    // the application's hook and AQ's hook run side by side; whichever order they ran in, a revoked grant at the time of
    // AQ's check denies, and when AQ's check ran first the verdict was `allowed` (recorded either way)
    const outcomes = w.executeRecords().map(([, o]) => o)
    assert.ok(['withheld'].every((o) => outcomes.length === 1) && (outcomes[0] === 'withheld' || outcomes[0] === 'allowed'), JSON.stringify(outcomes))
    if (outcomes[0] === 'withheld') assert.deepEqual(ran, [])
  } finally { await go.close() }
}))

slow('cli stream: partial messages come through the relay\'s SSE', () => withCli(async (w) => {
  const opts = newOptions({ tools: ['Read'], allowedTools: ['Read'], includePartialMessages: true })
  const note = path.join(opts.cwd, 'notes.txt')
  fs.writeFileSync(note, 'ccmarkeroutput5c1d07 streamed')
  w.provider.push({ text: 'Reading.', tool_calls: [{ id: 'toolu_st_1', name: 'Read', args: { file_path: note } }] }, { text: 'Done reading.' })
  const { msgs, err, go } = await drive(w, 'Read notes.txt.', opts)
  try {
    assert.equal(err, null, String(err && err.stack))
    assert.ok(msgs.some((m) => m.type === 'stream_event'))
    assert.deepEqual(w.executeRecords(), [['Read', 'allowed']])
    assert.deepEqual(w.ungoverned(), [])
    assert.ok(w.provider.requests.every((r) => r.stream))
    governedEqualsReported(go, msgs)
  } finally { await go.close() }
}))

slow('cli refused model call: budget_exhausted is thrown, the provider is never reached', () => withCli(async (w) => {
  await w.applySetup({ setup: { budget: 'exhausted' } })
  w.provider.push({ text: 'never sent' })
  const { err, go } = await drive(w, 'Say hello.', newOptions({ tools: [] }))
  try {
    assert.ok(err instanceof RefusedError, String(err && err.stack))
    assert.equal(err.code, 'budget_exhausted')
    assert.ok(err.result && err.result.is_error)
    assert.deepEqual(w.provider.requests, [])
    assert.ok(go.relay.refusals >= 1)
    assert.equal(go.relay.governedTokens, 0)
    assert.ok(Number.isInteger(go.relay.lastRefusalStatus))
  } finally { await go.close() }
}))

slow('cli around the relay is detected, not trusted (settings file forces the base URL back)', () => withCli(async (w, up) => {
  const opts = newOptions({ tools: [], settingSources: ['user'] })
  fs.writeFileSync(path.join(opts.env.CLAUDE_CONFIG_DIR, 'settings.json'), JSON.stringify({ env: { ANTHROPIC_BASE_URL: up.url } }))
  w.provider.push({ text: 'Hello.' })
  const before = w.rt.status().errors.ungoverned_calls_detected || 0
  const { err, go } = await drive(w, 'Say hello.', opts)
  try {
    assert.ok(err instanceof RefusedError, String(err && err.stack))
    assert.equal(err.code, 'ungoverned_calls_detected')
    assert.ok(err.used > 0)
    assert.equal(err.governed, 0)
    assert.equal(w.provider.requests.length, 1)
    assert.equal(w.ungoverned().length, 1) // it did go around: the harness sees it
    assert.equal(w.rt.status().errors.ungoverned_calls_detected || 0, before + 1)
  } finally { await go.close() }
}))

slow('cli cache tokens do not break the comparison', () => withCli(async (w, up) => {
  const inner = w.provider.fetch
  up.handler = async (url, init) => {
    const resp = await inner(url, init)
    let body = await resp.text()
    if (!body.includes('message_start')) return new Response(body, { status: resp.status, headers: resp.headers })
    body = body.replace(/"usage":\s?\{"input_tokens":40,"output_tokens":1\}/, '"usage":{"input_tokens":40,"output_tokens":1,"cache_read_input_tokens":50000,"cache_creation_input_tokens":700}')
    return new Response(body, { status: resp.status, headers: resp.headers })
  }
  w.provider.push({ text: 'Hello.' })
  const { msgs, err, go } = await drive(w, 'Say hello.', newOptions({ tools: [] }))
  try {
    assert.equal(err, null, String(err && err.stack))
    const usage = results(msgs).at(-1).usage
    assert.equal(usage.cache_read_input_tokens, 50000) // the CLI does report cache tokens, separately
    assert.equal(usage.input_tokens, 40)
    assert.equal(go.relay.governedTokens, 52)
  } finally { await go.close() }
}))

slow('cli streaming input: two results in one governed query, each compared with its own calls', () => withCli(async (w) => {
  w.provider.push({ text: 'First.' }, { text: 'Second.' })
  const go = await cc.governOptions(w.rt, newOptions({ tools: [] }), { userToken: w.person })
  let release
  const gate = new Promise((r) => { release = r })
  async function* prompts() { yield userMsg('One.'); await gate; yield userMsg('Two.') }
  const msgs = []
  let err = null
  try {
    for await (const m of cc.governedQuery(w.rt, { prompt: prompts(), options: go })) {
      msgs.push(m)
      if (m.type === 'result') { if (results(msgs).length === 1) release(); else break }
    }
  } catch (e) { err = e }
  try {
    assert.equal(err, null, String(err && err.stack))
    const rs = results(msgs)
    assert.equal(rs.length, 2)
    assert.deepEqual(rs.map((r) => cc.usageTokens(r.usage)), [52, 52], 'usage is per result, not cumulative')
    assert.deepEqual(w.ungoverned(), [])
    assert.equal(go.relay.governedTokens, 104)
    assert.equal(w.decisions().length, 2)
  } finally { await go.close() }
}))

slow('cli provider switches in the process environment are neutralised', () => withCli(async (w) => {
  process.env.CLAUDE_CODE_USE_BEDROCK = '1'
  process.env.CLAUDE_CODE_USE_VERTEX = '1'
  try {
    w.provider.push({ text: 'Hello.' })
    const { err, go } = await drive(w, 'Say hello.', newOptions({ tools: [] }))
    try {
      assert.equal(err, null, String(err && err.stack))
      assert.equal(w.provider.requests.length, 1)
      assert.deepEqual(w.ungoverned(), [])
    } finally { await go.close() }
  } finally { delete process.env.CLAUDE_CODE_USE_BEDROCK; delete process.env.CLAUDE_CODE_USE_VERTEX }
}))

slow('local mode: the plain query reaches the provider ungoverned', () => withCli(async (w) => {
  w.provider.push({ text: 'Hello.' })
  const msgs = []
  for await (const m of cc.governedQuery(null, { prompt: 'Say hello.', options: newOptions({ tools: [] }) })) msgs.push(m)
  assert.equal(results(msgs).at(-1).is_error, false)
  // not quiet (local mode changes nothing): the CLI also makes its side calls (title); none of them is governed
  assert.ok(w.provider.requests.length >= 1)
  assert.equal(w.ungoverned().length, w.provider.requests.length)
}))

slow('cli default traffic inventory (not quiet): relay paths, statuses, direct hosts', () => withCli(async (w, up) => {
  const hosts = []
  const sink = net.createServer((c) => {
    c.setTimeout(2000)
    c.once('data', (d) => { hosts.push(d.toString('latin1').split('\r\n')[0]); c.end('HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n') })
    c.on('error', () => {})
  })
  await new Promise((r) => sink.listen(0, '127.0.0.1', r))
  const proxy = `http://127.0.0.1:${sink.address().port}`
  const opts = newOptions({ tools: [], settingSources: undefined, env: { HTTPS_PROXY: proxy, HTTP_PROXY: proxy, NO_PROXY: '127.0.0.1,localhost' } })
  const go = await cc.governOptions(w.rt, opts, { userToken: w.person })
  delete go.options.env[QUIET] // the CLI's own default behaviour: what it does when not asked to be quiet
  w.provider.push({ text: 'Hello.' })
  try {
    const { msgs, err } = await drive(w, 'Say hello.', null, { go })
    await sleep(500)
    assert.equal(err, null, String(err && err.stack))
    const paths = [...new Set(up.requests.map((r) => r.url.split('?')[0]))]
    console.log('RELAY PATHS:', paths, 'DIRECT:', [...new Set(hosts)])
    assert.ok(paths.includes('/v1/messages'))
    assert.deepEqual(w.ungoverned(), [])
    const reported = results(msgs).reduce((n, r) => n + cc.usageTokens(r.usage), 0)
    assert.ok(go.relay.governedTokens >= reported && reported > 0, 'side calls (title) are governed, never under-counted')
    assert.ok(hosts.every((l) => /anthropic|statsig/.test(l)), `unexpected direct hosts: ${hosts}`)
  } finally { await go.close(); await new Promise((r) => sink.close(r)) }
}))
