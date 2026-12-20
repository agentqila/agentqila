// View model of "My telemetry settings" (docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md, "Choosing what is added").
// Pure: no React, no fetch. A person may only make their own data stricter than the workspace rule. Every rule is Rust:
// GET /api/telemetry/schema/me answers, per field, the workspace rule and the actions that are stricter or equal (a prefix
// of the Rust-allowed list); this file only renders them and builds the `{rules}` body the server validates again.
// The editing helpers of the admin editor (telemetryRulesView.js) are reused with the person's own scope.
import * as m from './telemetryRulesView.js'

export const MY_NOTE = 'This only lets you make your own data stricter. It cannot show more than your workspace allows.'
export const BASIS_NOTE = 'Your choice here is not the legal basis for processing your data. Your organisation needs its own legal basis.'
export const PSEUDONYM_NOTE = 'Pseudonymised data is still personal data (GDPR Art. 4(5)). A pseudonym can be linked back to a person by whoever holds the key or the lookup.'
export const SAVED_NOTE = 'Saved. The proxy picks it up within a minute, no restart.'

const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {})
const clone = (v) => JSON.parse(JSON.stringify(v))

/** Options in the shape of the admin view model, built from the /me answer only (a viewer cannot read .../options):
    each field carries the actions the person may choose (the stricter-or-equal prefix of the Rust list). */
export function myOptions(me) {
  const p = obj(me && me.params)
  return {
    epochs: p.epochs || [], time_buckets: p.time_buckets || [], max_mask_keep: p.max_mask_keep ?? 32,
    fields: (me?.fields || []).map(f => ({ key: f.key, name: f.name, signal: f.signal, kind: f.kind, class: f.class, level: f.level, default: f.default, allowed: f.allowed || [] })),
  }
}

/** The scope the editing helpers write to: the signed-in person (the server ignores any name sent from here). */
export const myScope = (me) => ({ user: String(me?.principal || '') })

/** The draft: the workspace rules in force (read only) plus the person's own overrides under `users[principal]`. */
export function myDraft(me) {
  const fields = {}
  for (const f of me?.fields || []) if (f.source === 'workspace') fields[f.key] = clone(f.workspace_rule)
  const users = {}
  if (Object.keys(obj(me?.overrides)).length) users[myScope(me).user] = clone(me.overrides)
  return { fields, users, recipients: clone(me?.recipients || []) }
}

/** The body of PUT /api/telemetry/schema/me: only the person's rules, nothing else. */
export const rulesBody = (draft, me) => ({ rules: clone(obj(obj(draft.users)[myScope(me).user])) })

function lockedReason(field, row) {
  if (row.canInclude) return null
  return field.source === 'workspace' && field.class === 'public'
    ? 'Your workspace already leaves this field out.'
    : (row.reason || 'This field is already left out.')
}

/** Rows grouped by signal for the page: [{signal, label, rows}]. A row shows the workspace rule in force, the person's
    choice and the stricter-or-equal actions; a field that is only ever left out is locked with its reason. */
export function myRows(me, draft) {
  const opts = myOptions(me), scope = myScope(me)
  const byKey = Object.fromEntries((me?.fields || []).map(f => [f.key, f]))
  return m.groupFields(opts).map(s => ({
    signal: s.signal, label: s.label,
    rows: s.classes.flatMap(c => c.fields.map(f => {
      const row = m.fieldRow(opts, draft, f.key, scope), field = byKey[f.key]
      return { ...row, workspace: m.describeRule(field.workspace_rule), workspaceSource: field.source, canSwitch: row.canInclude && row.actions.length > 0, locked: lockedReason(field, row), own: row.explicit }
    })),
  }))
}

/** Chooses an action. The workspace's own action is no override (the person's rule is removed). */
export function setMyAction(draft, key, action, me) {
  const f = (me?.fields || []).find(x => x.key === key)
  if (!f || !f.allowed.includes(action)) return draft
  if (action === f.workspace_rule.action) return m.clearRule(draft, key, myScope(me))
  return m.setAction(draft, key, action, myOptions(me), myScope(me))
}

/** The switch: off leaves the field out, on goes back to the workspace rule (never to anything looser). */
export function setMyInclude(draft, key, on, me) {
  const f = (me?.fields || []).find(x => x.key === key)
  if (!f) return draft
  if (!on) return f.allowed.includes('redact') ? m.setAction(draft, key, 'redact', myOptions(me), myScope(me)) : draft
  return m.clearRule(draft, key, myScope(me))
}

export const setMyParam = (draft, key, name, value, me) => m.setParam(draft, key, name, value, myOptions(me), myScope(me))
export const clearMine = (draft, key, me) => m.clearRule(draft, key, myScope(me))

/** The person's changes against what is saved: [{key, from, to}]. */
export function myDiff(me, draft) {
  const mine = (d) => ({ users: { me: obj(obj(d.users)[myScope(me).user]) } })
  return m.diffProfiles(mine(myDraft(me)), mine(draft)).map(d => ({ key: d.key, from: d.from, to: d.to }))
}

export const NOT_ATTRIBUTABLE = 'Self-service applies to requests made with your own proxy token; this installation does not attribute requests to a person.'

/** What the page shows for the GET /me answer `{ok, status, body}`: blocked (409 not_attributable, no editable rows, the
    reason from the server) or the answer itself. Any other failure is thrown by the caller. */
export function meState(res) {
  if (res && res.status === 409 && res.body && res.body.code === 'not_attributable') {
    return { blocked: true, reason: String(res.body.reason || NOT_ATTRIBUTABLE), me: { principal: '', fields: [], overrides: {}, params: {}, recipients: [] } }
  }
  return { blocked: false, reason: '', me: res.body }
}

/** Which requests the setting applies to (the principal string the server matched). */
export const attributionLine = (me) => `Applies to requests made with your own proxy token (principal ${me?.principal || ''}).`
