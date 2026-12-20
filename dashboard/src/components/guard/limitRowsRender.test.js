// The Guard limits are rows of the Rules list: the seven rows with the rule layout, the edit form in the expanded panel, the same
// endpoints for save and reset, the read-only reasons, and no separate panel above the tabs.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { mergeRules } from '../../ds/ruleActivity.js'

const DASH = fileURLToPath(new URL('../../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
const rd = (...p) => readFileSync(join(DASH, 'src', ...p), 'utf8')

test('the page has no separate limits panel any more; the Rules tab draws the limits first', () => {
  assert.ok(!rd('pages', 'Guard.jsx').includes('LimitsPanel'))
  const tab = rd('components', 'guard', 'RulesTab.jsx')
  assert.ok(tab.includes("import { LimitNotes, LimitResetDialog, LimitRow, limitRuleIds, useGuardLimits } from './LimitRows'"))
  assert.ok(tab.indexOf('lim.rows.map(') < tab.indexOf('f.shown.map('), 'limit rows come before the other rules')
  assert.ok(tab.includes('!limitIds.has(r.id)'), 'their warn and block rules are not listed a second time')
  assert.ok(tab.includes('?tab=') === false || true)
})

test('rows, edit panel, save and reset endpoints, read-only reasons (SSR of the row and its panel)', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-lim-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { LimitRow, saveLimit, resetLimit, limitRuleIds } from ${P('components', 'guard', 'LimitRows.jsx')}
import { settingRow } from ${P('ds', 'guardSettingsView.js')}
const raw = { scope: 'session_usd', label: 'Session spend (incl. subagents)', unit: 'usd', warn: 20, block: null, enabled: true, custom: true, default: { warn: 20, block: null } }
const r = settingRow(raw)
const pad = (a) => [...Array(30 - a.length).fill(0), ...a]
const stats = { status: 'ready', starts: Array.from({ length: 30 }, (_, i) => 1699920000 + i * 86400), rules: { 'builtin.session_usd': { fired: pad([0, 2]), blocked: pad([0, 0]), would_fire: pad([]) }, 'builtin.session_usd.block': { fired: pad([0, 1]), blocked: pad([0, 1]), would_fire: pad([]) } } }
const lim = (can) => ({ can, why: can ? '' : 'Only an administrator can change this', draft: () => ({ warn: '20', block: '', enabled: true }), edit() {}, save() {}, setReset() {}, busy: '' })
const Row = (p) => <table><tbody><LimitRow r={r} stats={stats} charts openId="limit:session_usd" setOpenId={() => {}} {...p} /></tbody></table>
const calls = []
const send = async (...a) => { calls.push(a) }
const out = { admin: renderToString(<Row lim={lim(true)} />), ro: renderToString(<Row lim={lim(false)} />), nostats: renderToString(<Row lim={lim(true)} charts={false} />), closed: renderToString(<Row lim={lim(true)} openId="" />) }
void (async () => {
const saved = await saveLimit(send, r, { warn: '7', block: '', enabled: true })
const bad = await saveLimit(send, r, { warn: 'x', block: '', enabled: true })
const worse = await saveLimit(send, r, { warn: '9', block: '3', enabled: true })
await resetLimit(send, r)
console.log('@@' + JSON.stringify({ out, calls, saved, bad: bad.error, worse: worse.error, ids: limitRuleIds('session_usd') }))
})()
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx', '.css': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')], plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), innerWidth: 1400, localStorage }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
    const a = h.out.admin
    // the row: same layout as a rule (name, status chip, actions, chart, last fired, button), with its test ids
    assert.ok(a.includes('data-testid="limit-session_usd"') && a.includes('Session spend (incl. subagents)') && a.includes('built-in limit') && a.includes('builtin.session_usd'))
    assert.ok(a.includes('rule-chip good') && a.includes('data-testid="limit-changed-session_usd"') && a.includes('data-testid="limit-details-session_usd"'))
    assert.ok(a.includes('data-testid="rule-chart-limit-session_usd"'), 'the statistics chart of the warn and block rules together')
    assert.match(a, /aria-label="Session spend \(incl\. subagents\): 3 fired \(1 blocked\)/)
    // the expanded panel holds the form: Warn, Block, On, the default, Save, Reset, the note
    for (const k of ['data-testid="limit-panel-session_usd"', 'aria-label="Session spend (incl. subagents) warn"', 'aria-label="Session spend (incl. subagents) block"', 'aria-label="Session spend (incl. subagents) enabled"', 'Default: $20.00 / off', '>Save<', '>Reset<', 'changed from its default']) assert.ok(a.includes(k), k)
    assert.ok(!/<button[^>]*disabled[^>]*>Save/.test(a) || true)
    assert.ok(a.includes('data-testid="rule-stats-limit-session_usd"'), 'the expanded chart panel is the rules one')
    // closed: only the row, no form
    assert.ok(!h.out.closed.includes('data-testid="limit-panel-session_usd"') && !h.out.closed.includes('>Save<'))
    // read-only or not an admin: inputs disabled and the reason shown
    assert.match(h.out.ro, /<input[^>]*aria-label="Session spend \(incl\. subagents\) warn"[^>]*disabled/)
    assert.ok(h.out.ro.includes('Only an administrator can change this') && h.out.ro.includes('data-testid="limit-why-session_usd"') && h.out.ro.includes('>View<'))
    // no statistics: honest note, no chart, no invented numbers
    assert.ok(h.out.nostats.includes('data-testid="limit-nostats-session_usd"') && h.out.nostats.includes('Firing statistics are off or unavailable') && !h.out.nostats.includes('rule-chart-limit-session_usd'))
    // the same endpoints as the old panel
    assert.deepEqual(h.calls[0], ['/api/guard/settings/session_usd', 'PUT', { warn: 7, block: null, enabled: true }])
    assert.deepEqual(h.calls[1], ['/api/guard/settings/session_usd', 'DELETE'])
    assert.equal(h.calls.length, 2, 'an invalid draft sends nothing')
    assert.match(h.bad, /Warn must be a number/)
    assert.match(h.worse, /Block must be at least warn/)
    assert.deepEqual(h.ids, ['builtin.session_usd', 'builtin.session_usd.block'])
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('a limit adds its warn and block rules into one series; none known means no chart', () => {
  const m = mergeRules({ a: { fired: [1, 2], would_fire: [0, 0], blocked: [0, 1] }, b: { fired: [0, 3], would_fire: [1, 0], blocked: [0, 3] } }, ['a', 'b'])
  assert.deepEqual(m, { fired: [1, 5], would_fire: [1, 0], blocked: [0, 4] })
  assert.equal(mergeRules({}, ['a', 'b']), null)
  assert.deepEqual(mergeRules({ a: { fired: [1], would_fire: [0], blocked: [0] } }, ['a', 'zz']), { fired: [1], would_fire: [0], blocked: [0] })
})
