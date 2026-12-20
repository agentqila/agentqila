// Pure helpers of the scope pickers (alert channels, department budgets, extensions). node --test.
// The SERVER (Rust cc-policy scope_ladders) decides which scopes the viewer may administer, how an alert is routed and every
// budget figure; this module only labels what the response gave and turns a form into the request body.

export const SCOPE_WORD = { org: 'Organization', department: 'Department', workspace: 'Workspace' }

/** The dropdown of scope kinds: only those the server offered (`options.kinds`). */
export function kindChoices(options) {
  const kinds = options && Array.isArray(options.kinds) ? options.kinds : []
  return kinds.filter((k) => SCOPE_WORD[k]).map((k) => ({ value: k, label: SCOPE_WORD[k] }))
}

/** The second dropdown, the department or workspace itself, from the server's lists. An org scope needs none. */
export function targetChoices(options, kind) {
  if (!options) return []
  const rows = kind === 'department' ? options.departments : kind === 'workspace' ? options.workspaces : []
  return (Array.isArray(rows) ? rows : []).map((r) => ({ value: r.id, label: r.name || r.id }))
}

/** The name of a scope target for a chip: the organization, or the department or workspace by name (its id when unknown). */
export function scopeName(options, kind, id) {
  if (!kind || kind === 'org') return (options && options.org && options.org.name) || 'Organization'
  const hit = targetChoices(options, kind).find((c) => c.value === id)
  return hit ? hit.label : id || ''
}

/** The chip of a channel: `{kind, text, tone}`. Words carry the meaning; the tone only reinforces it. */
export function scopeChip(channel, options) {
  const kind = (channel && channel.scope_kind) || 'org'
  const name = scopeName(options, kind, channel && channel.scope_id)
  const fallback = kind === 'org' && channel && channel.fallback_only
  return { kind, text: `${SCOPE_WORD[kind] || kind}${kind === 'org' ? '' : `: ${name}`}${fallback ? ' (fallback only)' : ''}`, tone: kind === 'workspace' ? 'ok' : kind === 'department' ? 'info' : 'plain' }
}

/** The filter dropdown: "All scopes", then each kind present among the channels. */
export function filterChoices(channels) {
  const seen = new Set((channels || []).map((c) => c.scope_kind || 'org'))
  return [{ value: '', label: 'All scopes' }, ...['org', 'department', 'workspace'].filter((k) => seen.has(k)).map((k) => ({ value: k, label: SCOPE_WORD[k] }))]
}

export function filterChannels(channels, kind) {
  return (channels || []).filter((c) => !kind || (c.scope_kind || 'org') === kind)
}

/** The scope fields of a channel draft: the stored scope, or the first the viewer may use. */
export function scopeDraft(channel, options) {
  if (channel && (channel.scope_kind || channel.route || channel.fallback_only)) {
    return { scope_kind: channel.scope_kind || 'org', scope_id: channel.scope_id || '', fallback_only: !!channel.fallback_only, route: channel.route || '' }
  }
  const first = kindChoices(options)[0]
  const kind = first ? first.value : 'org'
  const targets = targetChoices(options, kind)
  return { scope_kind: kind, scope_id: kind === 'org' ? '' : (targets[0] ? targets[0].value : ''), fallback_only: false, route: '' }
}

/** What a draft needs before it can be sent, in words ('' when fine). The server stays the judge. */
export function scopeProblem(draft) {
  const kind = draft.scope_kind || 'org'
  if (kind !== 'org' && !draft.scope_id) return `Choose the ${kind}.`
  if (draft.fallback_only && kind !== 'org') return 'Only an organization channel can be fallback only.'
  return ''
}

export function scopeBody(draft) {
  const kind = draft.scope_kind || 'org'
  return { scope_kind: kind, scope_id: kind === 'org' ? '' : draft.scope_id || '', fallback_only: kind === 'org' && !!draft.fallback_only, route: String(draft.route || '').trim() }
}

/** The body of a department budget write from the form; `problem` is words, '' when fine. */
export function departmentBudgetBody({ limit, warn, enforce }) {
  const n = Number(limit)
  if (!(n > 0)) return { problem: 'Enter a limit above zero.' }
  const w = Number(warn) || 80
  if (!Number.isInteger(w) || w < 1 || w > 100) return { problem: 'Warn at a whole percent from 1 to 100.' }
  return { problem: '', body: { limit_usd: n.toFixed(2), warn_pct: w, enforce: enforce || 'warn' } }
}

/** The one line under a department budget: what it is and what is left, from the server's figures. */
export function departmentBudgetLine(b) {
  if (!b || !b.has_budget) return 'No department budget is set. Workspace budgets below are not capped together.'
  const left = b.headroom_usd < 0 ? `$${Math.abs(b.headroom_usd).toFixed(2)} over` : `$${b.headroom_usd.toFixed(2)} left`
  const alloc = b.over_allocated ? ' Its workspace limits add up to more than this budget.' : ` $${b.allocatable_usd.toFixed(2)} can still be given to workspaces.`
  return `$${b.limit_usd.toFixed(2)} a month, $${b.spent_usd.toFixed(2)} spent, ${left}.${alloc}`
}
