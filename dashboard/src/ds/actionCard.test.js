import test from 'node:test'
import assert from 'node:assert/strict'
import {
  impactLine, ownerLabel, detectedLabel, factsOf, affectsLabel, checkLine, tabOf, phaseLabel, buttonsFor, stateBody, stateUrl, topActions,
  visibleActions, belowRows, belowText, openCount, severityLabel, severityClass, kindLabel, KINDS, KIND_LABEL, DISMISS_REASONS, TABS,
  previewable, PREVIEW_WINDOWS, previewUrl, previewBody, savesLine, changedLine, replayedLine, qualityLine, rereadLine, confidenceText,
  stateHeadline, dayBars, applyBlock, pilotLabel, applyAllLabel, confidenceTitle, stepsOf, resultRow, belowPill, escalatedFrom, savesMid,
  rankLabel, targetText, pilotUrl, promoteUrl, applyUrl, exampleUrl, pilotBody, promoteBody, applyBody, pilotLine, verdictLine, pilotGates, exampleLines,
} from './actionCard.js'

const A = (o = {}) => ({
  id: 'advisor:cache_loss:cache', kind: 'cache_miss', severity: 'medium', phase: 'open', owner_scope: 'user', escalates_to: 'workspace',
  detected_at: 'run:7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e', impact: { usd_per_week: 3.5, basis: 'run' },
  fix: { type: 'config', target: '/runs/7d1e2f3a?tab=advisor', label: 'Open the fix' }, verify: { metric: 'cache rewrite cost', expected: 'down' },
  instances: [], state: { status: 'open', version: 0 }, ...o,
})

test('the impact line speaks the producers basis: the weeks sum, one runs estimate, time, or nothing priced', () => {
  assert.equal(impactLine(A({ impact: { usd_per_week: 120, basis: 'week' } })), '$120 / week')
  assert.equal(impactLine(A()), '$3.50 on this run')
  assert.equal(impactLine(A({ impact: { usd_per_week: 0.004, basis: 'week' } })), '$0.004 / week')
  assert.equal(impactLine(A({ impact: { usd_per_week: 0, time_lost_s: 900 } })), '15 min lost')
  assert.equal(impactLine(A({ impact: { usd_per_week: 0 } })), 'No $ estimate')
  assert.equal(impactLine(null), 'No $ estimate')
})

test('owner, detected-in and affects pills', () => {
  assert.equal(ownerLabel(A()), 'Owner: Personal')
  assert.equal(ownerLabel(A({ effective_owner: 'department' })), 'Owner: Department')
  assert.equal(detectedLabel(A()), 'Detected in: run 7d1e2f3a')
  assert.equal(detectedLabel(A({ detected_at: 'workspace' })), 'Detected in: workspace')
  assert.equal(affectsLabel(A()), '')
  assert.equal(affectsLabel(A({ instances: [{ link: '/runs/a?tab=advisor' }, { link: '/runs/b?tab=advisor' }] })), 'Affects 2 runs')
  assert.equal(affectsLabel(A({ instances: [{ link: '/runs/a?tab=warnings&turn=3' }] })), 'Affects 1 turn')
})

test('the closing-loop line names the metric, the days and the expected direction', () => {
  assert.equal(checkLine(A(), 7), 'We will check: cache rewrite cost, 7 days after you act. Expected: lower')
  assert.equal(checkLine(A({ verify: { metric: 'quality', expected: 'up' } }), 14), 'We will check: quality, 14 days after you act. Expected: higher')
  assert.equal(checkLine(A({ verify: {} })), '')
})

test('phases group into the three tabs and read as the closing flow', () => {
  assert.deepEqual(['open', 'accepted', 'snoozed', 'done', 'checking', 'verify_due', 'verified', 'dismissed'].map((p) => tabOf({ phase: p })),
    ['open', 'open', 'snoozed', 'done', 'done', 'done', 'done', 'dismissed'])
  assert.deepEqual(TABS.map((t) => t[0]), ['open', 'snoozed', 'done'])
  assert.equal(phaseLabel(A({ phase: 'checking' }), 7), 'Checking 7 days')
  assert.equal(phaseLabel(A({ phase: 'verified', state: { realised_usd: 12.5 } })), 'Verified: saved $12.50')
  assert.equal(phaseLabel(A({ phase: 'verified', state: {} })), 'Verified')
  assert.equal(phaseLabel(A()), 'Open')
})

test('an open card has ONE primary button, then snooze, dismiss (reason required) and escalate', () => {
  const b = buttonsFor(A(), 7)
  assert.deepEqual(b.map((x) => x.id), ['fix', 'snooze', 'dismiss', 'escalate'])
  assert.equal(b.filter((x) => x.kind === 'primary').length, 1)
  assert.equal(b[0].href, '/runs/7d1e2f3a?tab=advisor')
  assert.equal(b[1].label, 'Snooze 7 days')
  assert.equal(b.find((x) => x.id === 'dismiss').reason, true)
})

test('no escalate button without a level above or once escalated; no fix button without a target', () => {
  assert.ok(!buttonsFor(A({ escalates_to: '' })).some((x) => x.id === 'escalate'))
  assert.ok(!buttonsFor(A({ escalated: true })).some((x) => x.id === 'escalate'))
  assert.ok(!buttonsFor(A({ fix: {} })).some((x) => x.id === 'fix'))
})

test('buttons follow the phase: accepted offers done, snoozed or dismissed reopen, checking and verified none', () => {
  assert.deepEqual(buttonsFor(A({ phase: 'accepted' })).map((x) => x.id), ['done', 'fix', 'snooze', 'dismiss', 'escalate'])
  assert.equal(buttonsFor(A({ phase: 'accepted' })).filter((x) => x.kind === 'primary').length, 1)
  assert.deepEqual(buttonsFor(A({ phase: 'snoozed' })).map((x) => x.id), ['reopen'])
  assert.deepEqual(buttonsFor(A({ phase: 'dismissed' })).map((x) => x.id), ['reopen'])
  for (const p of ['checking', 'verify_due', 'verified', 'done']) assert.deepEqual(buttonsFor(A({ phase: p })), [])
})

test('state bodies: the fix button records accept, dismiss carries its reason, the row version guards the write', () => {
  assert.deepEqual(stateBody('fix', A()), { action: 'accept', kind: 'cache_miss' })
  assert.deepEqual(stateBody('dismiss', A({ state: { version: 3 } }), { reason: DISMISS_REASONS[0], runId: 'ABC' }),
    { action: 'dismiss', kind: 'cache_miss', expected_version: 3, run_id: 'abc', reason: 'Not a problem here' })
  assert.equal(stateBody('snooze', A()).reason, undefined)
  assert.equal(stateUrl('advisor:cache_loss:cache'), '/api/actions/advisor%3Acache_loss%3Acache/state')
})

test('the strip shows the servers push set in rank order, at most three', () => {
  const actions = ['a', 'b', 'c', 'd'].map((id) => A({ id }))
  assert.deepEqual(topActions({ actions, push: ['c', 'a', 'b', 'd'] }).map((a) => a.id), ['c', 'a', 'b'])
  assert.deepEqual(topActions({ actions, push: ['zzz', 'b'] }).map((a) => a.id), ['b'])
  assert.deepEqual(topActions(null), [])
})

test('the list filters by tab and kind, below-you is counts only, the sidebar count is the servers', () => {
  const data = { actions: [A({ id: 'a' }), A({ id: 'b', kind: 'safety' }), A({ id: 'c', phase: 'snoozed' }), A({ id: 'd', phase: 'dismissed' })],
    below: { workspace: { actions: 2, usd_per_week: 10, worst: 'high' }, user: { actions: 1, usd_per_week: 0, worst: 'low' } }, yours: { actions: 2 } }
  assert.deepEqual(visibleActions(data).map((a) => a.id), ['a', 'b'])
  assert.deepEqual(visibleActions(data, { kind: 'safety' }).map((a) => a.id), ['b'])
  assert.deepEqual(visibleActions(data, { tab: 'snoozed' }).map((a) => a.id), ['c'])
  assert.deepEqual(belowRows(data).map(belowText), ['Workspace: 2 actions, $10.00 / week', 'Personal: 1 action'])
  assert.equal(openCount(data), 2)
  assert.equal(openCount({}), null)
})

test('severity and kind words exist for every value the server can send; the dropdown set is fixed', () => {
  for (const s of ['info', 'low', 'medium', 'high', 'critical']) assert.ok(severityLabel(s) && severityClass(s))
  assert.equal(severityLabel('nope'), 'Info')
  for (const k of ['safety', 'incident', 'stuck', 'shadow_tool', 'guard_limit', 'enforcement', 'quality', 'tool_failure', 'coverage', 'cost', 'cache_miss', 'latency']) {
    assert.ok(KIND_LABEL[k], k)
  }
  assert.deepEqual(KINDS, Object.keys(KIND_LABEL))
  assert.equal(kindLabel('x'), 'x')
})

// ---- Preview effect ----
const P = (o = {}) => ({
  state: 'ok', replayed: 1840, requests_in_scope: 1900, changed: 612, quality: 'Not measured: the model is not re-run in a preview',
  saves: { low_usd_week: 70, high_usd_week: 110, mid_usd_week: 90 }, reread: { measured: false, note: 'Not measured: x' },
  confidence: { value: 0.724, level: 'high', reason: 'because' }, apply: { allowed: true, reason: '' },
  per_day: [{ day: '2025-11-28', before_usd: 10, after_usd: 5, requests: 100, changed: 40 }, { day: '2025-11-29', before_usd: 5, after_usd: 4, requests: 50, changed: 1 }], ...o,
})

test('only the cache-write action offers a preview; the dropdown windows are a fixed set', () => {
  assert.equal(previewable({ id: 'advisor:cache_write_heavy:session' }), true)
  assert.equal(previewable({ id: 'advisor:cache_loss:cache' }), false)
  assert.equal(previewable(null), false)
  assert.deepEqual(PREVIEW_WINDOWS.map((w) => w[0]), [7, 30])
  assert.equal(previewUrl('advisor:cache_write_heavy:session'), '/api/actions/advisor%3Acache_write_heavy%3Asession/preview')
  assert.deepEqual(previewBody('30', 'agent:a'), { window_days: 30, scope: 'agent:a' })
  assert.deepEqual(previewBody(0, ''), { window_days: 7, scope: 'workspace' })
})

test('the saving is worded as a range and the counts are shown, never hidden', () => {
  assert.equal(savesLine(P()), '$70.00 to $110 per week')
  assert.equal(savesLine(P({ saves: { low_usd_week: 5, high_usd_week: 5 } })), '$5.00 per week')
  assert.equal(savesLine(P({ saves: null })), '')
  assert.equal(changedLine(P()), '612 of 1,840 requests')
  assert.equal(replayedLine(P()), 'Replayed 1,840 of 1,900 recorded requests')
  assert.equal(qualityLine(P()), 'Not measured: the model is not re-run in a preview')
  assert.equal(rereadLine(P()), 'Not measured: x')
  assert.equal(rereadLine(null), 'Not measured')
  assert.deepEqual(confidenceText(P()), { pct: 72, level: 'high', reason: 'because' })
  assert.equal(confidenceText(P({ confidence: null })), null)
})

test('each edge state has its own headline; ok has none', () => {
  assert.equal(stateHeadline(P()), '')
  assert.equal(stateHeadline(P({ state: 'not_enough_data' })), 'Not enough data')
  assert.equal(stateHeadline(P({ state: 'low_confidence' })), 'Low confidence')
  assert.equal(stateHeadline(P({ state: 'cannot_replay' })), 'Cannot be previewed: data not recorded')
  assert.equal(stateHeadline(P({ state: 'blocked' })), 'Blocked by a mandatory rule')
})

test('per-day bars scale to the tallest day and carry a text label', () => {
  const b = dayBars(P())
  assert.deepEqual(b.map((x) => [x.before, x.after]), [[100, 50], [50, 40]])
  assert.ok(b[0].label.includes('2025-11-28') && b[0].label.includes('40 of 100 requests changed'))
  assert.deepEqual(dayBars(P({ per_day: [] })), [])
  assert.deepEqual(dayBars(null), [])
})

test('Apply stays off for a previewable action until a preview ran and the server allows it', () => {
  const a = { id: 'advisor:cache_write_heavy:session' }
  assert.equal(applyBlock(a, null), 'Run a preview first')
  assert.equal(applyBlock(a, P()), '')
  assert.equal(applyBlock(a, P({ apply: { allowed: false, reason: 'Low confidence: x' } })), 'Low confidence: x')
  assert.equal(applyBlock(a, P({ apply: { allowed: false } })), 'This preview does not allow Apply')
  assert.equal(applyBlock({ id: 'advisor:cache_loss:cache' }, null), '', 'other actions are not gated')
})

test('wireframe board 2-4 words: confidence hover, baseline in the check line, closing stepper, result row, below pills, escalated-from', () => {
  assert.equal(confidenceTitle(A({ confidence: 0.724 })), 'Confidence 72%')
  assert.equal(confidenceTitle(A()), '')
  assert.equal(checkLine(A({ state: { baseline: 57 } }), 7), 'We will check: cache rewrite cost, 7 days after you act. Expected: lower (from 57 when you acted)')
  assert.equal(stepsOf(A({ phase: 'snoozed' })), null)
  assert.deepEqual(stepsOf(A({ phase: 'accepted' }), 7).map((x) => x.state), ['done', 'current', 'todo', 'todo', 'todo'])
  assert.deepEqual(stepsOf(A({ phase: 'checking' }), 7).map((x) => x.state), ['done', 'done', 'done', 'current', 'todo'])
  assert.equal(stepsOf(A({ phase: 'checking' }), 14)[3].label, 'Checking · 14 days')
  const v = A({ phase: 'verified', impact: { usd_per_week: 410, basis: 'week' }, state: { realised_usd: 380 } })
  assert.equal(stepsOf(v, 7)[4].label, 'Verified: saved $380')
  assert.deepEqual(resultRow(v), { expected: '$410/wk', measured: '$380/wk', pct: '93% of expected' })
  assert.equal(resultRow(A({ phase: 'checking' })), null)
  assert.equal(resultRow(A({ phase: 'verified', state: { realised_usd: null } })), null)
  assert.equal(belowPill({ label: 'Workspace', actions: 5, worst: 'high', usd: 150 }), 'Workspace · 5 open · ■ High · $150/wk')
  assert.equal(belowPill({ label: 'Personal', actions: 1, worst: '', usd: 0 }), 'Personal · 1 open')
  assert.equal(escalatedFrom([A({ owner_scope: 'user' }), A({ owner_scope: 'user' }), A({ owner_scope: 'workspace' })]), 'Personal, Workspace')
  assert.equal(savesMid({ saves: { mid_usd_week: 92 } }), '$92.00 per week')
  assert.equal(savesMid({ saves: {} }), '')
})

test('detected-in names the leaves the server listed; the pilot buttons are worded from the action', () => {
  const inst = (l) => ({ label: l, link: '/x' })
  assert.equal(detectedLabel(A({ detected_at: 'workspace', instances: [inst('payments-agent')] })), 'Detected in: workspace / payments-agent')
  assert.equal(detectedLabel(A({ detected_at: 'workspace', instances: [inst('a'), inst('b'), inst('c'), inst('d')] })), 'Detected in: workspace / a, b +2')
  assert.equal(pilotLabel([{ value: 'agent:p', label: 'Agent p' }], 'agent:p'), 'Pilot on Agent p, 7 days')
  assert.equal(pilotLabel([], 'workspace'), 'Pilot on this workspace, 7 days')
  assert.equal(applyAllLabel(), 'Apply to all of this workspace')
  assert.equal(applyAllLabel(A({ escalates_to: 'department' })), 'Apply to all of this department')
})

test('detected-in prefers the real asset names the server sent over the leaves', () => {
  const inst = (l) => ({ label: l, link: '/x' })
  assert.equal(detectedLabel(A({ detected_at: 'workspace', detected_assets: ['Bash', 'web_search', 'curl'], instances: [inst('run one')] })), 'Detected in: workspace / Bash, web_search +1')
  assert.equal(detectedLabel(A({ detected_at: 'workspace', detected_assets: ['[SEALED chars=42 h=1d2efb3789ec]'], instances: [inst('[SEALED chars=3]')] })), 'Detected in: workspace')
  assert.equal(detectedLabel(A({ detected_at: 'workspace', detected_assets: ['[SEALED chars=42 h=1d2efb3789ec]', 'Bash', 'null'] })), 'Detected in: workspace / Bash')
  assert.deepEqual(factsOf(A({ detected_at: 'workspace', detected_assets: ['[SEALED chars=1]'] })).find((f) => f.id === 'detected').value, 'workspace')
  assert.deepEqual(factsOf(A({ detected_at: '' })).map((f) => f.id), ['owner'])
  assert.deepEqual(factsOf(A({ verify: { target: { text: 't' } } })).map((f) => f.id), ['owner', 'detected', 'expected'])
  assert.deepEqual(factsOf(A({ verify: { target: { text: 't' } } }), true).map((f) => f.id), ['owner', 'detected'])
  assert.equal(detectedLabel(A({ detected_at: 'workspace', detected_assets: [], instances: [inst('run one')] })), 'Detected in: workspace / run one')
})

test('rank and the stored verify target come from the server and nothing is invented', () => {
  assert.equal(rankLabel(A({ rank: 3 })), '#3')
  assert.equal(rankLabel(A({ rank: null })), '')
  assert.equal(rankLabel(A()), '')
  const t = { text: 'from 57% to under 5%', from: 57, to: 5 }
  assert.equal(targetText(A({ verify: { metric: 'failed calls', expected: 'down', target: t } })), 'from 57% to under 5%')
  assert.equal(targetText(A()), '')
  assert.equal(checkLine(A({ verify: { metric: 'failed calls', expected: 'down', target: t } }), 7), 'We will check: failed calls, 7 days after you act. Expected: from 57% to under 5%')
})

test('pilot, promote, apply and example urls and bodies carry the version the server gave', () => {
  const a = A({ pilot: { status: 'none', version: 4, allowed: ['pilot', 'apply'] } })
  assert.equal(pilotUrl('advisor:x:y'), '/api/actions/advisor%3Ax%3Ay/pilot')
  assert.equal(promoteUrl('a b'), '/api/actions/a%20b/promote')
  assert.equal(applyUrl('k'), '/api/actions/k/apply')
  assert.deepEqual(pilotBody(a, 'agent:payments'), { scope: 'agent:payments', days: 7, expected_version: 4 })
  assert.deepEqual(pilotBody(A(), ''), { scope: 'workspace', days: 7 })
  assert.deepEqual(promoteBody(a), { expected_version: 4 })
  assert.deepEqual(applyBody(a), { scope: 'parent', expected_version: 4 })
  assert.equal(exampleUrl('k', 30, 'agent:p'), '/api/actions/k/example-request?window_days=30&scope=agent%3Ap')
  assert.equal(exampleUrl('k', 14, ''), '/api/actions/k/example-request?window_days=7&scope=workspace')
})

test('the pilot line and the within-range prompt say what the server said', () => {
  assert.equal(pilotLine(A()), '')
  assert.equal(pilotLine(A({ pilot: { status: 'piloting', scope: 'agent:payments', days: 7, days_left: 5 } })), 'Pilot running on agent:payments: 5 days left')
  assert.equal(pilotLine(A({ pilot: { status: 'piloting', scope: 'workspace', days_left: 1 } })), 'Pilot running on workspace: 1 day left')
  assert.equal(pilotLine(A({ pilot: { status: 'pilot_complete', scope: 'workspace', days: 7 } })), 'Pilot on workspace finished (7 days)')
  assert.equal(pilotLine(A({ pilot: { status: 'applied', applied_scope: 'parent:workspace' } })), 'Applied to all of the workspace')
  assert.equal(verdictLine(A()), null)
  const within = { verdict: 'within_range', promote: true, text: 'Measured $4.20 a week, within the expected $3.00 to $6.00 a week.' }
  assert.deepEqual(verdictLine(A({ range_verdict: within, pilot: { allowed: ['promote', 'apply'] } })), { text: `${within.text} Within range, promote?`, promote: true })
  assert.equal(verdictLine(A({ range_verdict: within, pilot: { allowed: ['apply'] } })).promote, false)   // nothing to promote now
  assert.equal(verdictLine(A({ range_verdict: { ...within, promote: false, verdict: 'outside_range' }, pilot: { allowed: ['promote'] } })).promote, false)
})

test('each pilot button says why it is off; the preview must have run and the server gate must allow Apply', () => {
  const none = A({ id: 'advisor:cache_write_heavy:s', pilot: { status: 'none', allowed: ['pilot', 'apply'] } })
  const ok = { saves: { low_usd_week: 1, high_usd_week: 2 }, apply: { allowed: true, reason: '' } }
  assert.deepEqual(pilotGates(none, null), { pilot: 'Run a preview first', promote: 'Not available now', apply: 'Run a preview first' })
  assert.deepEqual(pilotGates(none, ok), { pilot: '', promote: 'Not available now', apply: '' })
  const noNumber = { saves: null, next: 'Only 12 recorded requests in scope.', apply: { allowed: false, reason: 'Run a preview with enough data first' } }
  assert.deepEqual(pilotGates(none, noNumber), { pilot: 'Only 12 recorded requests in scope.', promote: 'Not available now', apply: 'Run a preview with enough data first' })
  const running = A({ id: 'advisor:cache_write_heavy:s', pilot: { status: 'piloting', allowed: ['promote', 'apply'] } })
  assert.deepEqual(pilotGates(running, ok), { pilot: 'A pilot is already running', promote: '', apply: '' })
  const applied = A({ id: 'advisor:cache_write_heavy:s', pilot: { status: 'applied', allowed: [] } })
  assert.deepEqual(pilotGates(applied, ok), { pilot: 'Already applied', promote: 'Already applied', apply: 'Already applied' })
})

test('the example request is worded as sizes and the content note, never text', () => {
  assert.deepEqual(exampleLines(null), [])
  const ex = { tokens_removed: 9970, before: { input_tokens: 20000, tool_tokens: 10020 }, after: { input_tokens: 10030, tool_tokens: 50 },
    content: { mode: 'metadata_only', note: 'Content capture is off, so only sizes and ids are shown.' } }
  assert.deepEqual(exampleLines(ex), ['Before: 20,000 input tokens, 10,020 of them tool results', 'After: 10,030 input tokens, 50 of them tool results',
    'The change removes 9,970 tokens from this request', 'Content capture is off, so only sizes and ids are shown.'])
})
