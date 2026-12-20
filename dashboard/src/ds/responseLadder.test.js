import test from 'node:test'
import assert from 'node:assert/strict'
import { ladderModel, cellText, draftFor, draftBody, isDirty, errorLines, failureText, sourceLabel, NO_AGENT_TIERS } from './responseLadder.js'

const MODES = [{ id: 'off', label: 'Off' }, { id: 'ask_owner', label: 'Ask the owner' }, { id: 'automatic', label: 'Automatic' }]
const TIERS = ['low', 'medium', 'high', 'critical'].map(id => ({ id, label: id[0].toUpperCase() + id.slice(1), who: 'x' }))
const STEPS = [{ id: 'warn', label: 'Warn', modes: ['off', 'automatic'] }, { id: 'pause', label: 'Pause (debug hold)', modes: ['off', 'ask_owner', 'automatic'] }, { id: 'stop', label: 'Stop with checkpoint', modes: ['off', 'ask_owner', 'automatic'] }]
const DEF = {
  low: { warn: ['automatic', 30], pause: ['off', 0], stop: ['off', 0] }, medium: { warn: ['automatic', 10], pause: ['ask_owner', 120], stop: ['off', 0] },
  high: { warn: ['automatic', 0], pause: ['ask_owner', 30], stop: ['ask_owner', 240] }, critical: { warn: ['automatic', 0], pause: ['automatic', 0], stop: ['automatic', 30] },
}
const defaults = Object.fromEntries(Object.entries(DEF).map(([t, r]) => [t, Object.fromEntries(Object.entries(r).map(([s, [mode, after_min]]) => [s, { mode, after_min }]))]))
const view = (over = {}) => ({
  schema: { tiers: TIERS, steps: STEPS, modes, after_min: { min: 0, max: 1440, unit: 'minutes' }, defaults, rules: [] },
  effective: Object.fromEntries(Object.entries(defaults).map(([t, r]) => [t, Object.fromEntries(Object.entries(r).map(([s, c]) => [s, { ...c, source: 'default' }]))])),
  org: { config: {}, version: 0 }, workspace: { config: {}, version: 0 }, can_edit_workspace: true, can_edit_org: false, ...over,
})
const modes = MODES

test('every cell has text and a source; nothing is blank or "Not configured"', () => {
  const m = ladderModel(view())
  assert.equal(m.rows.length, 4)
  for (const r of m.rows) for (const c of r.cells) { assert.ok(c.text && c.text !== 'Not configured'); assert.equal(c.sourceText, 'Default') }
  assert.equal(m.rows[0].cells[1].text, 'Off')
  assert.equal(m.rows[3].cells[2].text, 'Automatic after 30 min')
  assert.equal(m.rows[2].cells[0].text, 'Automatic, at once')
  assert.equal(m.customised, false)
  assert.equal(ladderModel(null), null)
})

test('a customised cell shows its source and the table says it is customised', () => {
  const v = view(); v.effective.high.pause = { mode: 'automatic', after_min: 5, source: 'workspace' }; v.effective.low.warn = { ...v.effective.low.warn, source: 'org' }
  const m = ladderModel(v)
  assert.equal(m.customised, true)
  assert.equal(m.rows[2].cells[1].sourceText, 'Workspace')
  assert.equal(sourceLabel('org'), 'Organization')
})

test('read-only users get the server note and no edit rights', () => {
  const m = ladderModel(view({ can_edit_workspace: false, can_edit_org: false, edit_note: 'Ask an admin.' }))
  assert.equal(m.canEditWorkspace, false); assert.equal(m.note, 'Ask an admin.')
})

test('the draft starts from the inherited value and the body holds only what differs', () => {
  const v = view()
  const d = draftFor(v, 'workspace')
  assert.equal(d.high.pause.own, false)
  assert.deepEqual(draftBody(v, 'workspace', d), {})
  d.high.pause = { mode: 'automatic', after_min: 5, own: true }
  assert.deepEqual(draftBody(v, 'workspace', d), { tiers: { high: { pause: { mode: 'automatic', after_min: 5 } } } })
  assert.equal(isDirty(v, 'workspace', d), true)
  d.high.pause = { mode: 'ask_owner', after_min: 30, own: true }  // back to the inherited value
  assert.deepEqual(draftBody(v, 'workspace', d), {})
  assert.equal(isDirty(v, 'workspace', d), false)
})

test('an off cell is sent with a zero delay; a workspace draft inherits from the organization override', () => {
  const v = view({ org: { config: { tiers: { high: { pause: { mode: 'automatic', after_min: 15 } } } }, version: 2 } })
  const d = draftFor(v, 'workspace')
  assert.deepEqual({ ...d.high.pause }, { mode: 'automatic', after_min: 15, own: false })
  d.low.warn = { mode: 'off', after_min: 30, own: true }
  assert.deepEqual(draftBody(v, 'workspace', d), { tiers: { low: { warn: { mode: 'off', after_min: 0 } } } })
  const o = draftFor(v, 'org')  // the org level inherits the built-in defaults, and shows its own override
  assert.equal(o.high.pause.own, true); assert.equal(o.high.pause.after_min, 15)
  assert.equal(isDirty(v, 'org', o), false)
})

test('server refusals read as sentences naming the tier and step', () => {
  const v = view()
  assert.deepEqual(errorLines(v, [{ field: 'high.pause.after_min', code: 'out_of_range' }, { field: 'critical.stop', code: 'looser_than_lower_tier' }]),
    ['High, Pause (debug hold) delay is outside the allowed range', 'Critical, Stop with checkpoint would be more permissive than the tier below it'])
  assert.match(failureText(422, { errors: [{ field: 'high.pause', code: 'looser_than_organization' }] }, v), /^Not saved: .*organization allows/)
  assert.match(failureText(409, { error: 'version_conflict' }, v), /Someone else changed/)
  assert.match(failureText(409, { error: 'workspace_override_looser', errors: [{ field: 'ws:high.pause', code: 'looser_than_organization' }] }, v), /workspace override/)
  assert.match(failureText(403, {}, v), /cannot change/)
  assert.match(failureText(500, {}, v), /HTTP 500/)
})

test('the empty state names why: agents have no tier yet', () => {
  assert.match(NO_AGENT_TIERS, /No agent has been given a criticality/)
  assert.equal(cellText({ mode: 'off', after_min: 0 }, modes), 'Off')
})
