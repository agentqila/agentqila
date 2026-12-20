import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './telemetryRulesView.js'

// A slice of what GET /api/telemetry/schema/options returns (the Rust list).
const F = (signal, name, kind, cls, allowed, def) => ({ key: `${signal}:${name}`, name, signal, kind, class: cls, level: 'info', default: def, allowed })
const OPTIONS = {
  profile_version: 1, catalog_version: '3', actions: ['redact', 'encrypt', 'pseudonymize', 'mask', 'generalize', 'pass'],
  presets: [{ id: 'standard', label: 'Standard' }, { id: 'pseudonymised', label: 'Pseudonymised (works council)' }, { id: 'strict', label: 'Strict' }],
  epochs: ['none', 'daily', 'weekly', 'monthly', 'quarterly'], time_buckets: ['minute', 'hour', 'day'],
  modes: ['standard', 'record_nothing', 'aggregate_only', 'pseudonymised_controlled'], clients: ['claude_code', 'codex', 'cursor'],
  max_extra_attributes: 16, max_mask_keep: 32, min_group_sizes: [2, 3, 5, 10, 20, 50],
  aggregate_blocked_pages: ['Users and sessions', 'Runs, traces and spans', 'Stored content', 'Handoffs', 'Time use per day', 'Cache misses and context diffs'],
  fields: [
    F('span', 'cc.run.id', 'pseudonym', 'pseudonymized', ['redact', 'encrypt', 'pseudonymize'], 'pseudonymize'),
    F('span', 'enduser.id', 'slug', 'restricted', ['redact', 'encrypt', 'pseudonymize', 'mask'], 'redact'),
    F('span', 'gen_ai.prompt', 'slug', 'local_only', ['redact'], 'redact'),
    F('span', 'gen_ai.usage.input_tokens', 'int', 'public', ['redact', 'generalize', 'pass'], 'pass'),
    F('span', 'cc.client', 'enum', 'public', ['redact', 'encrypt', 'pseudonymize', 'mask', 'pass'], 'pass'),
    F('resource', 'host.name', 'slug', 'restricted', ['redact', 'encrypt', 'pseudonymize', 'mask'], 'redact'),
  ],
}
const P = () => v.newProfile(OPTIONS)

test('fields are grouped by signal then class, identifiers before never-exported', () => {
  const g = v.groupFields(OPTIONS)
  assert.deepEqual(g.map(s => s.signal), ['span', 'resource'])
  assert.deepEqual(g[0].classes.map(c => c.cls), ['public', 'pseudonymized', 'restricted', 'local_only'])
})

test('the switch: off is redact, on picks an allowed action and never invents one', () => {
  let p = v.setInclude(P(), 'span:enduser.id', true, OPTIONS)
  assert.equal(p.fields['span:enduser.id'].action, 'pseudonymize')   // strictest allowed that needs no further setup
  p = v.setInclude(p, 'span:enduser.id', false, OPTIONS)
  assert.deepEqual(p.fields['span:enduser.id'], { action: 'redact', params: {} })
  assert.equal(v.fieldRow(OPTIONS, p, 'span:enduser.id').include, false)
})

test('a floor-forbidden field is disabled with a reason and can never be switched on', () => {
  const row = v.fieldRow(OPTIONS, P(), 'span:gen_ai.prompt')
  assert.equal(row.canInclude, false)
  assert.match(row.reason, /never leaves/i)
  const p = v.setInclude(P(), 'span:gen_ai.prompt', true, OPTIONS)
  assert.deepEqual(p, P())                                          // unchanged
  assert.deepEqual(v.setAction(P(), 'span:gen_ai.prompt', 'pass', OPTIONS), P())
})

test('every field of the Rust list: the action dropdown holds exactly its allowed actions, nothing else is accepted', () => {
  for (const f of OPTIONS.fields) {
    const row = v.fieldRow(OPTIONS, P(), f.key)
    assert.deepEqual(row.actions.map(a => a.value), f.allowed, f.key)
    for (const a of OPTIONS.actions) {
      const next = v.setAction(P(), f.key, a, OPTIONS)
      const got = next.fields[f.key]
      if (f.allowed.includes(a) && !(a === 'encrypt')) assert.ok(got && got.action === a, `${f.key} ${a}`)
      else assert.equal(got, undefined, `${f.key} ${a} must not be set`)
      if (f.class === 'local_only' || f.class === 'restricted') assert.notEqual(got && got.action, 'pass', f.key)
    }
    if (onlyRedactFor(f)) {
      const on = v.setInclude(P(), f.key, true, OPTIONS)
      assert.equal(on.fields[f.key], undefined, f.key)
    }
  }
})
function onlyRedactFor(f) { return f.allowed.every(a => a === 'redact') }

test('parameter selects come from the Rust options', () => {
  let p = v.setAction(P(), 'span:enduser.id', 'mask', OPTIONS)
  let shape = v.fieldRow(OPTIONS, p, 'span:enduser.id').shape
  assert.deepEqual(shape.map(s => s.name), ['keep_first', 'keep_last'])
  assert.equal(shape[0].options.length, 33)                         // 0..max_mask_keep
  p = v.setParam(p, 'span:enduser.id', 'keep_last', '6', OPTIONS)
  assert.equal(p.fields['span:enduser.id'].params.keep_last, 6)
  p = v.setAction(P(), 'span:cc.run.id', 'pseudonymize', OPTIONS)
  shape = v.fieldRow(OPTIONS, p, 'span:cc.run.id').shape
  assert.deepEqual(shape[0].options.map(o => o.value), OPTIONS.epochs)
  p = v.setParam(p, 'span:cc.run.id', 'epoch', 'monthly', OPTIONS)
  assert.equal(p.fields['span:cc.run.id'].params.epoch, 'monthly')
  p = v.setAction(P(), 'span:gen_ai.usage.input_tokens', 'generalize', OPTIONS)
  assert.equal(v.fieldRow(OPTIONS, p, 'span:gen_ai.usage.input_tokens').shape[0].name, 'number_bucket')
})

test('encrypt needs a listed recipient: not offered as a default until one exists', () => {
  assert.deepEqual(v.setAction(P(), 'span:enduser.id', 'encrypt', OPTIONS), P())
  const key = 'A'.repeat(43)
  let p = v.addRecipient(P(), 'works-council', key)
  assert.equal(p.recipients.length, 1)
  p = v.setAction(p, 'span:enduser.id', 'encrypt', OPTIONS)
  assert.equal(p.fields['span:enduser.id'].params.recipient, 'works-council')
  assert.deepEqual(v.fieldRow(OPTIONS, p, 'span:enduser.id').shape[0].options.map(o => o.value), ['works-council'])
})

test('recipients: only a 43 character public key shape is accepted, and the page says so', () => {
  assert.ok(v.recipientProblem('wc', 'short', P()))
  assert.ok(v.recipientProblem('Bad Name', 'A'.repeat(43), P()))
  assert.equal(v.recipientProblem('wc', 'A'.repeat(43), P()), null)
  assert.match(v.KEY_NOTE, /PUBLIC/)
  assert.match(v.KEY_NOTE, /43/)
  assert.deepEqual(v.addRecipient(P(), 'wc', 'x'.repeat(60)), P())
})

test('extra attributes: slug key and value, not a catalogued field name, at most 16', () => {
  assert.ok(v.extraProblem('Team', 'a', P(), OPTIONS))
  assert.ok(v.extraProblem('team', 'Has Space', P(), OPTIONS))
  assert.ok(v.extraProblem('team', 'a'.repeat(65), P(), OPTIONS))
  assert.ok(v.extraProblem('cc.run.id', 'x', P(), OPTIONS))
  assert.equal(v.extraProblem('team', 'platform', P(), OPTIONS), null)
  let p = P()
  for (let i = 0; i < 16; i++) p = v.addExtra(p, `k${i}`, 'v', OPTIONS)
  assert.equal(v.extraList(p).length, 16)
  assert.ok(v.extraProblem('k99', 'v', p, OPTIONS))
  assert.equal(v.extraList(v.addExtra(p, 'k99', 'v', OPTIONS)).length, 16)
  assert.equal(v.extraList(v.removeExtra(p, 'k0')).length, 15)
})

test('client tabs come from the options; a client rule is kept apart from the workspace rule', () => {
  assert.deepEqual(v.clientTabs(OPTIONS).map(t => t.value), ['claude_code', 'codex', 'cursor'])
  let p = v.setAction(P(), 'span:enduser.id', 'pseudonymize', OPTIONS)
  p = v.setAction(p, 'span:enduser.id', 'redact', OPTIONS, { client: 'codex' })
  assert.equal(p.fields['span:enduser.id'].action, 'pseudonymize')
  assert.equal(p.clients.codex['span:enduser.id'].action, 'redact')
  const rows = v.overrideRows(OPTIONS, p, { client: 'codex' })
  assert.equal(rows.length, 1)
  assert.equal(v.fieldRow(OPTIONS, p, 'span:enduser.id', { client: 'cursor' }).action, 'pseudonymize')  // inherits
  p = v.clearRule(p, 'span:enduser.id', { client: 'codex' })
  assert.deepEqual(p.clients, {})
})

test('user override rows are admin-authored and offered only for fields that can leave; a new row starts at the strictest action', () => {
  const scope = { user: 'alice' }
  const choices = v.overrideChoices(OPTIONS, P(), scope).map(c => c.value)
  assert.ok(!choices.includes('span:gen_ai.prompt'))
  assert.ok(choices.includes('span:enduser.id'))
  assert.deepEqual(v.addOverride(P(), 'span:enduser.id', OPTIONS, { user: ' ' }), P())
  const p = v.addOverride(P(), 'span:enduser.id', OPTIONS, scope)
  assert.equal(p.users.alice['span:enduser.id'].action, 'redact')
  assert.deepEqual(v.userNames(p), ['alice'])
})

test('Rust validation errors are shown by field, with a text for a loosening override', () => {
  const by = v.errorsByField([{ field: 'span:enduser.id', code: 'loosens' }, { field: null, code: 'catalog_version' }, { field: 'x', code: 'brand_new' }])
  assert.match(by['span:enduser.id'][0].text, /stricter/)
  assert.ok(by[''].length === 1)
  assert.match(by.x[0].text, /brand_new/)
  assert.deepEqual(v.errorsByField(undefined), {})
  assert.match(v.saveErrors({ errors: [{ field: 'a', code: 'kind' }] }).a[0].text, /kind/i)
})

test('diff of unsaved changes lists workspace, client, user, attribute and recipient changes', () => {
  const saved = v.setAction(P(), 'span:enduser.id', 'mask', OPTIONS)
  let d = v.setAction(saved, 'span:enduser.id', 'pseudonymize', OPTIONS)
  d = v.setAction(d, 'span:enduser.id', 'redact', OPTIONS, { client: 'codex' })
  d = v.addExtra(d, 'team', 'platform', OPTIONS)
  d = v.setMode(d, 'aggregate_only')
  const diff = v.diffProfiles(saved, d)
  assert.deepEqual(new Set(diff.map(x => x.scope)), new Set(['workspace', 'client codex', 'extra attribute']))
  assert.ok(diff.some(x => x.key === 'mode' && x.to === 'Aggregate only'))
  assert.deepEqual(v.diffProfiles(saved, saved), [])
})

test('the pseudonyms-change warning fires when a pseudonymize rule is added or its epoch changes, not on removal', () => {
  const a = v.setAction(P(), 'span:cc.run.id', 'pseudonymize', OPTIONS)
  assert.equal(v.pseudonymsChangeHint(P(), a), true)
  assert.equal(v.pseudonymsChangeHint(a, a), false)
  assert.equal(v.pseudonymsChangeHint(a, v.setParam(a, 'span:cc.run.id', 'epoch', 'daily', OPTIONS)), true)
  assert.equal(v.pseudonymsChangeHint(a, P()), false)
  assert.match(v.PSEUDONYMS_ONCE, /pseudonyms once/)
})

test('presets are the Rust ones; applying one keeps recipients and attributes', () => {
  assert.deepEqual(v.presetOptions(OPTIONS).map(o => o.label), ['Standard', 'Pseudonymised (works council)', 'Strict'])
  let p = v.addExtra(v.addRecipient(P(), 'wc', 'B'.repeat(43)), 'team', 'x', OPTIONS)
  p = v.applyPreset(p, { version: 1, catalog_version: '3', mode: 'pseudonymised_controlled', preset: 'pseudonymised', fields: { 'span:cc.run.id': { action: 'pseudonymize', params: { epoch: 'monthly' } } } })
  assert.equal(p.mode, 'pseudonymised_controlled')
  assert.equal(p.recipients.length, 1)
  assert.equal(p.extra_attributes.team, 'x')
  assert.deepEqual(v.applyPreset(p, null), p)
})

test('load status: a strict fallback is a prominent lock; failures count too; unreported is unknown', () => {
  const ok = v.loadStatus({ proxy: { otel: { profile_failures: 0, profiles: { ws1: 'a'.repeat(64) }, profiles_loaded: 1 } } }, 'ws1')
  assert.equal(ok.locked, false); assert.equal(ok.known, true)
  const fb = v.loadStatus({ proxy: { otel: { profile_failures: 0, profiles: { ws1: 'strict-fallback' } } } }, 'ws1')
  assert.equal(fb.locked, true); assert.match(fb.text, /locked to the Strict preset/)
  assert.equal(v.loadStatus({ proxy: { otel: { profile_failures: 2, profiles: {} } } }, 'ws1').locked, true)
  assert.equal(v.loadStatus({ proxy: { reachable: false } }, 'ws1').known, false)
})

test('the preview body holds a synthetic sample only (no real data) and the chosen client and user', () => {
  const s = v.syntheticSample(OPTIONS, 'span')
  assert.equal(s.signal, 'span')
  assert.ok(!('gen_ai.prompt' in s.attrs) || s.attrs['gen_ai.prompt'] === 'sample-value')
  assert.equal(s.attrs['cc.run.id'], '00000000-0000-4000-8000-000000000001')
  const b = v.previewBody(P(), OPTIONS, { signal: 'span', client: 'codex', user: 'alice' })
  assert.equal(b.client, 'codex'); assert.equal(b.user, 'alice')
  assert.equal(v.previewBody(P(), OPTIONS).client, undefined)
  const rows = v.previewRows({ exported: { a: 'x' }, dropped: [['span', 'enduser.id', 'rule', 1]] })
  assert.equal(rows.exported[0].name, 'a'); assert.equal(rows.dropped[0].reason, 'rule')
  assert.match(v.SYNTHETIC_NOTE, /made-up/)
})

test('copy: pseudonymised data is personal data, never called anonymous', () => {
  const all = [v.GDPR_NOTE, v.KEY_NOTE, v.PSEUDONYMS_ONCE, v.EXTRA_NOTE, v.SYNTHETIC_NOTE, ...Object.values(v.modeOptions(OPTIONS)).map(o => o.label), ...v.groupFields(OPTIONS).map(g => g.label)].join(' ')
  assert.match(v.GDPR_NOTE, /Art\. 4\(5\)/)
  assert.match(v.GDPR_NOTE, /personal data/)
  assert.ok(!/anonym/i.test(all))
  for (const a of OPTIONS.actions) assert.ok(!/anonym/i.test(v.actionLabel(a)))
})

test('audit rows keep only schema changes, newest first', () => {
  const rows = v.auditRows([{ action: 'GET /api/x' }, { action: 'telemetry_schema_change', actor: 'a', timestamp: '2026-11-01', detail: 'abcdef0123456789' }, { action: 'telemetry_schema_change', actor: 'b', timestamp: '2026-11-02', detail: '1' }])
  assert.deepEqual(rows.map(r => r.actor), ['b', 'a'])
  assert.equal(rows[1].digest, 'abcdef012345')
})

test('server errors: the summary lists every error with its scopes, and the generic text when no list is sent', () => {
  let p = v.setAction(P(), 'span:enduser.id', 'pseudonymize', OPTIONS)
  p = v.setAction(p, 'span:enduser.id', 'mask', OPTIONS, { client: 'codex' })
  p = v.addOverride(p, 'span:enduser.id', OPTIONS, { user: 'alice' })
  const errs = [{ field: 'span:enduser.id', code: 'loosens' }, { field: 'resource:host.name', code: 'kind' }, { field: null, code: 'catalog_version' }]
  const s = v.errorSummary(errs, p, 'invalid telemetry schema')
  assert.equal(s.length, 3)
  assert.deepEqual(s[0].where, ['workspace', 'client codex', 'person alice'])
  assert.match(s[0].text, /stricter/)
  assert.equal(s[2].field, 'profile')
  const generic = v.errorSummary([], p, 'send the profile as a JSON object')
  assert.equal(generic.length, 1); assert.match(generic[0].text, /JSON object/)
  assert.deepEqual(v.errorSummary([], p, ''), [])
})

test('editing a field (workspace, client or person rule) clears only its errors', () => {
  const errs = [{ field: 'span:enduser.id', code: 'loosens' }, { field: 'span:cc.run.id', code: 'kind' }]
  const a = v.setAction(P(), 'span:enduser.id', 'pseudonymize', OPTIONS)
  for (const scope of [null, { client: 'codex' }, { user: 'bob' }]) {
    const b = v.setAction(a, 'span:enduser.id', 'mask', OPTIONS, scope)
    const keys = v.changedKeys(a, b)
    assert.ok(keys.has('span:enduser.id'))
    assert.deepEqual(v.dropErrors(errs, keys).map(e => e.field), ['span:cc.run.id'])
  }
  assert.equal(v.changedKeys(a, a).size, 0)
})

test('sections that hold an error are opened', () => {
  assert.deepEqual([...v.signalsWithErrors([{ field: 'log_attr:cc.run.id', code: 'kind' }, { field: null, code: 'x' }])], ['log_attr'])
})

test('switching a field on in an override scope picks the strictest allowed action, not the default', () => {
  for (const scope of [{ client: 'codex' }, { user: 'alice' }]) {
    const p = v.setInclude(P(), 'span:cc.client', true, OPTIONS, scope)
    const rule = (scope.client ? p.clients.codex : p.users.alice)['span:cc.client']
    assert.equal(rule.action, 'pseudonymize')  // strictest settable (encrypt needs a recipient), never the default pass
    assert.notEqual(rule.action, 'pass')
  }
  assert.equal(v.setInclude(P(), 'span:cc.client', true, OPTIONS).fields['span:cc.client'].action, 'pass')
})

test('a stored mask above the maximum shows its real value in the select', () => {
  const p = { ...P(), fields: { 'span:enduser.id': { action: 'mask', params: { keep_first: 50, keep_last: 2 } } } }
  const shape = v.fieldRow(OPTIONS, p, 'span:enduser.id').shape
  assert.ok(shape[0].options.some(o => o.value === 50))
  assert.equal(shape[0].value, 50)
  assert.equal(shape[1].options.length, 33)
})

test('a redact-only restricted field gets fitting text; the post-save text is its own string', () => {
  const f = { ...OPTIONS.fields[2], class: 'restricted' }
  const r = v.forbiddenReason(f)
  assert.ok(!/can leave only after/i.test(r)); assert.match(r, /only "Leave out"/)
  assert.match(v.PSEUDONYMS_CHANGED, /changed pseudonyms once/)
})

test('a section opened by an error stays open after the error is fixed (latch only grows)', () => {
  let open = new Set(['resource', 'span'])
  open = v.latchOpen(open, v.signalsWithErrors([{ field: 'event:cc.decision', code: 'kind' }]))
  assert.ok(open.has('event'))
  open = v.latchOpen(open, v.signalsWithErrors([]))   // error fixed
  assert.ok(open.has('event') && open.has('span'))
  assert.deepEqual([...v.latchOpen(undefined, undefined)], [])
})

test('the summary words the scopes as inferred, and the failure line follows the errors left', () => {
  const p = v.setAction(P(), 'span:enduser.id', 'mask', OPTIONS, { client: 'codex' })
  const s = v.errorSummary([{ field: 'span:enduser.id', code: 'loosens' }], p, '')
  assert.match(s[0].whereText, /rules for this field exist in: client codex/)
  assert.match(s[0].whereText, /inferred/)
  assert.equal(v.errorSummary([{ field: 'span:cc.run.id', code: 'kind' }], P(), '')[0].whereText, '')
  assert.match(v.failureLine([{}, {}]), /2 problems/)
  assert.match(v.failureLine([{}]), /1 problem left/)
  assert.equal(v.failureLine([]), '')
})

// ---- privacy mode controls (S7) ----
test('mode options are the Rust list; record_nothing is shown as a line, not offered', () => {
  const o = v.modeOptions(OPTIONS)
  assert.deepEqual(o.map(x => x.value), OPTIONS.modes.filter(m => m !== 'record_nothing'))
  assert.deepEqual(o.map(x => x.label), ['Standard', 'Aggregate only', 'Pseudonymised with custody'])
  assert.equal(v.modeSelectValue('record_nothing'), '')
  assert.ok(v.recordNothingNote({ mode: 'record_nothing' }))
  assert.equal(v.recordNothingNote({ mode: 'standard' }), null)
})

test('group size: 2 and 3 are weak, below 5 warns, the current value is always offered', () => {
  const o = v.groupSizeOptions(OPTIONS, 4)
  assert.equal(o.find(x => x.value === 2).label, '2 (weak)')
  assert.equal(o.find(x => x.value === 3).label, '3 (weak)')
  assert.equal(o.find(x => x.value === 5).label, '5')
  assert.ok(o.some(x => x.value === 4))
  assert.ok(v.groupSizeWarning(4) && v.groupSizeWarning(2))
  assert.equal(v.groupSizeWarning(5), null)
  assert.deepEqual(v.groupSizeOptions({ min_group_sizes: [5, 8] }, 8).map(x => x.value), [5, 8])
  assert.deepEqual(v.groupSizeOptions({}, 10).map(x => x.value), [10]) // no list from the server: no invented sizes
})

test('mode change banner, aggregate notice, retention, epochs and the diff', () => {
  const a = P(), b = v.setMode(a, 'pseudonymised_controlled')
  assert.equal(v.modeChangeBanner(a, a), null)
  assert.match(v.modeChangeBanner(a, b), /pseudonymised from now on; existing rows stay raw until the migration job runs/)
  assert.equal(v.modeChangeBanner(a, v.setMode(a, 'aggregate_only')), v.MODE_CHANGE_OTHER)
  assert.equal(v.aggregateNotice(a, OPTIONS), null)
  const n = v.aggregateNotice(v.setMode(a, 'aggregate_only'), OPTIONS)
  assert.deepEqual(n.pages, OPTIONS.aggregate_blocked_pages)
  assert.deepEqual(v.aggregateNotice(v.setMode(a, 'aggregate_only'), {}).pages, [])
  assert.equal(v.retentionProblem(90, { retention_days: { min: 7, max: 3650 } }), null)
  assert.ok(v.retentionProblem(3, { retention_days: { min: 7, max: 3650 } }))
  assert.ok(v.retentionProblem('x', {}))
  assert.deepEqual(v.storageEpochOptions({ storage_epochs: ['none', 'monthly'] }).map(x => x.value), ['none', 'monthly'])
  let c = v.setMinGroupSize(a, '3'); c = v.setStorageEpoch(c, 'weekly'); c = v.setRetentionDays(c, '30')
  assert.deepEqual(v.diffProfiles(a, c).map(x => x.key).sort(), ['min_group_size', 'retention_days', 'storage_epoch'])
})

test('no copy calls pseudonymised data anonymous', () => {
  const text = [v.MODE_CHANGE_BANNER, v.MODE_CHANGE_OTHER, v.RECORD_NOTHING_NOTE, v.WEAK_GROUP_NOTE, ...OPTIONS.aggregate_blocked_pages, ...v.modeOptions(OPTIONS).map(o => o.label)].join(' ')
  assert.doesNotMatch(text, /anonym/i)
})
