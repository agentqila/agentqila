// Stuck alerts (pure helpers) and a render test of the alert list and the settings panel (react-dom/server over an
// esbuild bundle, like overviewLayout.test.js): stories, links, honest wording, empty / failed / disabled states,
// settings validation (only tighten).
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { cleanSpan, spanFocus, spanRowId } from './timelineFocus.js'
import { checkWarning, suppressedNote, stuckUrl, minutesText, stuckLinks, stuckStory, stuckAdvice, stuckRows, stuckAttention, stuckEmptyText, parseMap, parseList, draftFrom, validateDraft, settingsSummary } from './stuckAlerts.js'

const R1 = 'aaaaaaaa-0000-0000-0000-000000000001'
const C1 = 'cccccccc-0000-0000-0000-000000000003'
const S1 = 'dddddddd-0000-0000-0000-000000000004'
const TOOL = { key: 'stuck:tool:s', detector: 'tool', root_run_id: R1, run_id: C1, span_id: S1, tool: 'build', agent_type: 'Explore', age_s: 840, threshold_min: 5, severity: 'critical', client: 'claude-code', client_label: 'Claude Code', workspace_id: 'ws_fin' }
const AGENT = { key: 'stuck:agent:r', detector: 'agent', root_run_id: R1, run_id: R1, tool: 'Bash', age_s: 660, threshold_min: 10, severity: 'warn', client: '' }
const VIEW = { install: { enabled: true, notify: false, agent_min: 10, tool_min: 5, model_min: 10, tools: { cargo: 20 } }, override: {}, effective: { enabled: true, notify: false, agent_min: 10, tool_min: 5, model_min: 10, notify_per_hour: 10 }, limits: { min: 1, max: 25 }, notify_channel: false }

test('url, minutes and story wording', () => {
  assert.equal(stuckUrl(), '/api/alerts/stuck?state=open&days=7')
  assert.equal(stuckUrl('resolved', 99, 'codex'), '/api/alerts/stuck?state=resolved&days=30&clients=codex')
  assert.equal(minutesText(840), '14 min')
  assert.equal(minutesText(30), 'under a minute')
  assert.equal(minutesText(null), '—')
  assert.equal(stuckStory(AGENT), 'Run aaaaaaaa has had no activity for 11 min; last tool: Bash')
  assert.equal(stuckStory(TOOL), 'Run aaaaaaaa (agent type Explore) has a tool call (build) open with no result for 14 min')
  assert.match(stuckStory({ ...AGENT, detector: 'model' }), /no model reply for 11 min/)
  assert.match(stuckAdvice(AGENT), /check the client.*cannot tell a finished run from a crashed one/)
  for (const a of [AGENT, TOOL]) assert.ok(!/dead|died|killed/i.test(stuckStory(a) + stuckAdvice(a)))
  assert.equal(stuckStory({ ...TOOL, tool: '<script>', agent_type: 'a b' }), 'Run aaaaaaaa has a tool call open with no result for 14 min')
})

test('links: run, sub-agent and tool call, with the workspace prefix', () => {
  const l = stuckLinks(TOOL, x => '/w/ws_fin' + x)
  assert.deepEqual(l.map(x => x.id), ['run', 'subagent', 'tool'])
  assert.equal(l[0].to, `/w/ws_fin/runs/${R1}`)
  assert.equal(l[1].to, `/w/ws_fin/runs/${C1}`)
  assert.equal(l[2].to, `/w/ws_fin/runs/${C1}?tab=turns&span=${S1}&view=events`)
  assert.deepEqual(stuckLinks(AGENT).map(x => x.id), ['run'])
})

test('rows and Needs attention items', () => {
  const rows = stuckRows({ alerts: [TOOL, { ...AGENT, resolved_at: '2026-11-08T00:00:00Z', resolve_reason: 'reaped', quiet_s: 1800 }] }, x => x, { workspaceLabel: true })
  assert.equal(rows[0].workspace, 'ws_fin')
  assert.equal(rows[0].client, 'Claude Code')
  assert.equal(rows[1].client, 'Unknown')
  assert.match(rows[1].resolved, /reaped while quiet.*30 min/)
  assert.equal(stuckRows({ alerts: [TOOL] })[0].workspace, '')
  const items = stuckAttention({ alerts: [TOOL, AGENT] })
  assert.equal(items[0].severity, 'high')
  assert.equal(items[1].severity, 'low', 'low until critical')
  assert.equal(items[0].id, `stuck:tool:${S1}`)
  assert.equal(items[1].id, `stuck:agent:${R1}`)
  assert.equal(stuckAttention({ alerts: [{ ...AGENT, quiet_since: '2026-11-08T10:00:00+00:00' }] })[0].evidence, '2026-11-08T10:00:00+00:00')
  assert.equal(items[0].action.to, `/runs/${C1}?tab=turns&span=${S1}&view=events`)
  assert.deepEqual(stuckAttention(null), [])
})

test('empty, failed, disabled and timed-out states are said', () => {
  assert.match(stuckEmptyText(null, 'HTTP 503'), /not available \(HTTP 503\)/)
  assert.match(stuckEmptyText({ available: false, reason: 'took too long' }, ''), /took too long/)
  assert.match(stuckEmptyText({ enabled: false, alerts: [] }, ''), /switched off/)
  assert.match(stuckEmptyText({ enabled: true, alerts: [] }, ''), /No agent, tool call or model call is stuck/)
  assert.equal(stuckEmptyText({ alerts: [AGENT] }, ''), '')
  assert.match(stuckEmptyText(null, ''), /Loading/)
})

test('the check health and the suppression note', () => {
  assert.equal(checkWarning({ alerts: [], check: { fail_count: 0 }, available: true }), '')
  assert.match(checkWarning({ alerts: [], check: { fail_count: 3, last_error: 'timeout', last_ok_at: 'T' }, available: true }), /failing \(3 in a row: a query timed out.*Last good check: T/)
  assert.match(checkWarning({ alerts: [], available: false }), /not available.*core/)
  assert.equal(checkWarning(null), '')
  assert.equal(suppressedNote({ suppressed: [{ workspace_id: 'ws_a', ignore_entries: 2, disabled: false }] }), 'ws_a: suppressed by workspace override: 2 ignore entries')
  assert.equal(suppressedNote({}), '')
})

test('timeline span focus', () => {
  assert.equal(cleanSpan(S1.toUpperCase()), S1)
  assert.equal(cleanSpan('x'), '')
  const turns = [{ turn_seq: 1, events: [{ span_id: 'eeeeeeee-0000-0000-0000-000000000005' }] }, { turn_seq: 2, events: [{ span_id: S1 }] }]
  assert.deepEqual(spanFocus(turns, S1), { span: S1, turnSeq: 2, found: true })
  assert.equal(spanFocus(turns, 'ffffffff-0000-0000-0000-000000000006').found, false)
  assert.equal(spanRowId(S1), `tl-span-${S1}`)
})

test('settings: parse, draft and only-tighten validation', () => {
  assert.deepEqual(parseMap('cargo=20, npm=6').value, { cargo: 20, npm: 6 })
  assert.ok(parseMap('bad name=3').error)
  assert.deepEqual(parseList('a, b').value, ['a', 'b'])
  assert.ok(parseList('x y').error)
  const d = draftFrom({ override: { agent_min: 7, tools: { cargo: 15 }, ignore_tools: ['sleep'] } })
  assert.equal(d.agent_min, 7); assert.equal(d.tools, 'cargo=15'); assert.equal(d.ignore_tools, 'sleep')
  const ok = validateDraft({ ...draftFrom(VIEW), agent_min: '7', tools: 'cargo=15, npm=4' }, VIEW)
  assert.deepEqual(ok.errors, {})
  assert.deepEqual(ok.body, { agent_min: 7, tools: { cargo: 15, npm: 4 } })
  const bad = validateDraft({ ...draftFrom(VIEW), agent_min: '11', tool_min: '0', tools: 'cargo=21', notify: 'on' }, VIEW)
  assert.deepEqual(Object.keys(bad.errors).sort(), ['agent_min', 'notify', 'tool_min', 'tools'])
  assert.match(settingsSummary(VIEW), /Agent quiet 10 min, tool call 5 min, model reply 10 min.*Notifications off/)
  assert.equal(settingsSummary({ effective: { enabled: false } }), 'Detection off for this workspace.')
})

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const p = (...a) => JSON.stringify(join(DASH, 'src', ...a).split(String.fromCharCode(92)).join('/'))
const ENTRY = `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { StuckAlertList, StuckSettingsView } from ${p('components', 'ds', 'StuckAlerts.jsx')}
import { StuckCheckNotes } from ${p('components', 'ds', 'StuckAlerts.jsx')}
import { EventRow } from ${p('components', 'run', 'RunTimelineTab.jsx')}
import { stuckRows, stuckEmptyText, draftFrom } from ${p('ds', 'stuckAlerts.js')}
const R = (el) => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const TOOL = ${JSON.stringify(TOOL)}
const VIEW = ${JSON.stringify(VIEW)}
const rows = stuckRows({ alerts: [TOOL] }, (x) => '/w/ws_fin' + x, { workspaceLabel: true })
const out = {
  list: R(<StuckAlertList rows={rows} empty="" testid="stuck-open" />),
  empty: R(<StuckAlertList rows={[]} empty={stuckEmptyText({ enabled: true, alerts: [] }, '', 'open')} testid="stuck-open" />),
  failed: R(<StuckAlertList rows={[]} empty={stuckEmptyText(null, 'HTTP 503', 'open')} testid="stuck-open" />),
  settings: R(<StuckSettingsView view={VIEW} error="" draft={draftFrom(VIEW)} setDraft={() => {}} errors={{ agent_min: 'A workspace can only tighten: at most 10 min here' }} onSave={() => {}} canEdit={true} />),
  denied: R(<StuckSettingsView view={VIEW} error="" draft={draftFrom(VIEW)} setDraft={() => {}} onSave={() => {}} canEdit={false} denyReason="Needs the manage privilege" />),
  settingsFailed: R(<StuckSettingsView view={null} error="HTTP 403" draft={null} setDraft={() => {}} onSave={() => {}} canEdit={false} />),
  notes: R(<StuckCheckNotes data={{ alerts: [], check: { fail_count: 2, last_error: 'budget' }, available: true, suppressed: [{ workspace_id: 'ws_a', ignore_entries: 1 }] }} />),
  notesOk: R(<StuckCheckNotes data={{ alerts: [], check: { fail_count: 0 }, available: true }} />),
  rowFocused: R(<EventRow ev={{ kind: 'tool', name: 'build', span_id: TOOL.span_id, time: '2026-11-08T11:00:00Z' }} runId={TOOL.run_id} turnStart={0} maxDur={0} isLast={true} focused={true} />),
  rowPlain: R(<EventRow ev={{ kind: 'tool', name: 'build', span_id: TOOL.span_id, time: '2026-11-08T11:00:00Z' }} runId={TOOL.run_id} turnStart={0} maxDur={0} isLast={true} />),
  settingsLoading: R(<StuckSettingsView view={null} error="" draft={null} setDraft={() => {}} onSave={() => {}} canEdit={false} />),
}
console.log('@@' + JSON.stringify(out))
`

let out
test('render the stuck alert list and the settings panel', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-stk-'))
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
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'], maxBuffer: 1 << 26 })
    out = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).replace(/<!-- -->/g, ''))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
  const h = out.list
  assert.ok(h.includes('data-testid="stuck-open"') && h.includes('Critical') && h.includes('Tool call open'))
  assert.ok(h.includes('has a tool call (build) open with no result for 14 min'))
  assert.ok(h.includes(`href="/w/ws_fin/runs/${R1}"`) && h.includes(`href="/w/ws_fin/runs/${C1}"`) && h.includes('tab=turns'))
  assert.ok(h.includes('workspace ws_fin') && h.includes('cannot tell a finished run from a crashed one'))
  assert.ok(!/undefined|NaN|\bnull\b|dead/.test(h))
  assert.ok(out.empty.includes('stuck-open-empty') && out.empty.includes('No agent, tool call or model call is stuck'))
  assert.ok(out.failed.includes('not available (HTTP 503)'))
  assert.ok(out.settings.includes('data-testid="stuck-settings"') && out.settings.includes('install: 10') && out.settings.includes('only tighten'))
  assert.ok(out.settings.includes('role="alert"') && out.settings.includes('No channel configured'))
  assert.ok(out.denied.includes('Needs the manage privilege') && /<button[^>]*disabled/.test(out.denied))
  assert.ok(out.settingsFailed.includes('not available (HTTP 403)'))
  assert.ok(out.settingsLoading.includes('Loading stuck-alert settings'))
  assert.ok(out.settings.includes('CC_STUCK_ALLOW_WS_DISABLE'), 'the forbidden switch says why')
  assert.ok(out.notes.includes('stuck-check-warning') && out.notes.includes('ran over its 8 s budget') && out.notes.includes('1 ignore entries'))
  assert.equal(out.notesOk, '')
  assert.ok(out.rowFocused.includes('aria-current="true"') && out.rowFocused.includes(`id="tl-span-${S1}"`) && out.rowFocused.includes('ring-cyan-400'))
  assert.ok(!out.rowPlain.includes('aria-current'))
})
