// Response ladder by agent criticality (GET/PUT /api/anomaly/ladder, PUT /api/anomaly/ladder/org). Every rule lives in
// Rust (cc_baseline::ladder): the tiers, steps, modes, bounds, defaults, the tighten-only and ordering rules and the
// effective value of each cell with its source. This file only shapes the server's view for the table and the editor
// and turns the editor's draft back into the sparse body the server validates. It never decides a value.

export const LADDER_URL = '/api/anomaly/ladder'
export const LADDER_ORG_URL = '/api/anomaly/ladder/org'

const SOURCE = { default: 'Default', org: 'Organization', workspace: 'Workspace' }
const CODE_TEXT = {
  out_of_range: 'is outside the allowed range',
  not_whole_number: 'must be a whole number',
  mode_not_allowed: 'does not accept that mode',
  mode_required: 'needs a mode',
  after_min_required: 'needs a delay in minutes',
  looser_than_lower_tier: 'would be more permissive than the tier below it',
  before_lighter_step: 'would fire before the lighter step of the same tier',
  looser_than_organization: 'would be more permissive than the organization allows',
  unknown_tier: 'is not a tier', unknown_step: 'is not a step', unknown_field: 'is not a setting', not_an_object: 'is malformed',
}

export const sourceLabel = (s) => SOURCE[s] || 'Default'

/** One cell in words: `Off`, `Automatic, at once`, `Ask the owner after 30 min`. */
export function cellText(cell, modes) {
  if (!cell) return ''
  const label = ((modes || []).find(m => m.id === cell.mode) || {}).label || cell.mode
  if (cell.mode === 'off') return label
  const n = Number(cell.after_min) || 0
  return n === 0 ? `${label}, at once` : `${label} after ${n} min`
}

/** Rows for the table: one per tier, one cell per step with its text and source. Null while there is no view. */
export function ladderModel(view) {
  if (!view || !view.schema || !view.effective) return null
  const { tiers, steps, modes } = view.schema
  return {
    steps,
    rows: tiers.map(t => ({
      id: t.id, label: t.label, who: t.who,
      cells: steps.map(s => {
        const c = (view.effective[t.id] || {})[s.id] || {}
        return { step: s.id, mode: c.mode, after_min: c.after_min, source: c.source || 'default', text: cellText(c, modes), sourceText: sourceLabel(c.source) }
      }),
    })),
    canEditWorkspace: view.can_edit_workspace === true,
    canEditOrg: view.can_edit_org === true,
    note: view.edit_note || '',
    customised: tiers.some(t => steps.some(s => ((view.effective[t.id] || {})[s.id] || {}).source !== 'default')),
  }
}

/** The editor's starting draft for a level: the level's own override where it has one, else the value it inherits.
 *  Draft cell: {mode, after_min, own} (own = the level sets it). */
export function draftFor(view, level) {
  const own = ((view[level === 'org' ? 'org' : 'workspace'] || {}).config || {}).tiers || {}
  const base = level === 'org' ? view.schema.defaults : null
  const draft = {}
  for (const t of view.schema.tiers) {
    draft[t.id] = {}
    for (const s of view.schema.steps) {
      const o = (own[t.id] || {})[s.id]
      const inherited = level === 'org' ? base[t.id][s.id] : orgEffective(view, t.id, s.id)
      draft[t.id][s.id] = o ? { mode: o.mode, after_min: o.after_min, own: true } : { mode: inherited.mode, after_min: inherited.after_min, own: false }
    }
  }
  return draft
}

// what the level above gives a workspace: the organization's override, else the default
function orgEffective(view, t, s) {
  const o = (((view.org || {}).config || {}).tiers || {})[t]
  return (o && o[s]) || view.schema.defaults[t][s]
}

/** The sparse body for a save: only the cells that differ from what the level inherits. {} (none) is the reset. */
export function draftBody(view, level, draft) {
  const tiers = {}
  const inherited = (t, s) => (level === 'org' ? view.schema.defaults[t][s] : orgEffective(view, t, s))
  for (const t of view.schema.tiers) {
    for (const s of view.schema.steps) {
      const c = draft[t.id][s.id]
      const base = inherited(t.id, s.id)
      const n = c.mode === 'off' ? 0 : Math.trunc(Number(c.after_min))
      const same = c.mode === base.mode && (c.mode === 'off' || n === base.after_min)
      if (same) continue // a cell equal to what the level inherits is the same as inheriting it
      ;(tiers[t.id] = tiers[t.id] || {})[s.id] = { mode: c.mode, after_min: Number.isFinite(n) ? n : c.after_min }
    }
  }
  return Object.keys(tiers).length ? { tiers } : {}
}

/** Whether the draft differs from what is stored. */
export function isDirty(view, level, draft) {
  const stored = ((view[level === 'org' ? 'org' : 'workspace'] || {}).config) || {}
  return JSON.stringify(draftBody(view, level, draft)) !== JSON.stringify(stored.tiers ? { tiers: stored.tiers } : {})
}

/** Server refusals ([{field, code}]) as sentences with the field named by its tier and step labels. */
export function errorLines(view, errors) {
  const tier = Object.fromEntries(view.schema.tiers.map(t => [t.id, t.label]))
  const step = Object.fromEntries(view.schema.steps.map(s => [s.id, s.label]))
  return (errors || []).map(e => {
    const [t, s, part] = String(e.field || '').split('.')
    const where = [tier[t] || t, step[s] || s].filter(Boolean).join(', ')
    const what = part === 'after_min' ? 'delay' : part === 'mode' ? 'mode' : ''
    return `${[where, what].filter(Boolean).join(' ')} ${CODE_TEXT[e.code] || e.code}`.trim()
  })
}

/** Text of a failed save by status: a stale version, a refusal, a missing right, anything else. */
export function failureText(status, body, view) {
  if (status === 409 && body && body.error === 'version_conflict') return 'Someone else changed this ladder. The current values are loaded below; check them and save again.'
  if (status === 409 && body && body.error === 'workspace_override_looser') return `A workspace override would be looser than this change: ${errorLines(view, body.errors).join('; ')}.`
  if (status === 422 && body && Array.isArray(body.errors)) return `Not saved: ${errorLines(view, body.errors).join('; ')}.`
  if (status === 403) return 'Not saved: your role cannot change this ladder.'
  if (status === 503) return 'Not saved: the server could not record or store the change.'
  return `Not saved (HTTP ${status}).`
}

/** The honest wording of the table's empty state. Agents carry no criticality yet, so no tier is applied to a run. */
export const NO_AGENT_TIERS = 'No agent has been given a criticality yet, so no run is held to a tier. The values above are what will apply once agents are tiered.'
