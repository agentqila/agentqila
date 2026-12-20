// Pure helpers of the Admin Features page (the switches). The server decides everything (Rust cc-policy::feature_control: the
// plan, the blocks, who may approve, the why-disabled words); this only groups rows, words the state chip and builds what the
// dialogs show. Nothing here guesses a state or a reason: an unknown one is shown as it came.

import { NAV_PAGES } from './navLayout.js'

export const SCOPE_LABELS = { instance: 'This install', org: 'Organization', department: 'Department', workspace: 'Workspace' }

// Every switchable feature is set at the organization; `override_at` (none | department | workspace) is how far down the organization
// lets a lower level narrow it. The words come from the Rust schema (`override_options` on the control read), never from here.
const LEVEL_WORDS = { install: 'install', system: 'install', org: 'organization', department: 'department', workspace: 'workspace' }

/** The "Allow overrides" options the server sent: [{ value, label }]. */
export const overrideOptions = data => (data && data.override_options) || []

/** The label of an override value, from the server's own options; the raw value when unknown. */
export const overrideLabel = (options, value) => ((options || []).find(o => o.value === value) || {}).label || value

/** Rows kept by the "Overridable" filter ('' keeps all). */
export const filterByOverride = (rows, level) => (level ? rows.filter(r => (r.override_at || 'none') === level) : rows)

/** The second small chip of a card: "Overridable: Departments", or null when nothing may be overridden or the row is install-locked. */
export function overridableChip(row, options) {
  if (!row || row.set_at === 'install' || !row.override_at || row.override_at === 'none') return null
  return `Overridable: ${overrideLabel(options, row.override_at)}`
}

/** The chip that says where the row is set: Organization, or Install for a row only the install switches. */
export const setAtText = row => (row && row.set_at === 'install' ? 'Install' : 'Organization')

/** "N overrides" of an overridable card in the org view, from the server's list. */
export const overrideCount = row => ((row && row.overrides && row.overrides.active) || []).length
export const staleCount = row => ((row && row.overrides && row.overrides.stale) || []).length

/** One line per override for the details popover: level, name, state, who and when. */
export function overrideLines(row) {
  return ((row && row.overrides && row.overrides.active) || []).map(o => `${LEVEL_WORDS[o.level] || o.level} ${o.name || o.scope_id}: off, by ${o.by || 'unknown'}${o.at ? ' on ' + String(o.at).slice(0, 10) : ''}`)
}

/** Where the effective state of a row seen at a department or workspace comes from; '' at the install and organization views. */
export function sourceLine(row, scope) {
  if (scope !== 'department' && scope !== 'workspace') return ''
  const st = row.state || {}
  const nb = row.control && row.control.narrowed_by
  if (nb) return `Off at the ${LEVEL_WORDS[nb] || nb} level.`
  return st.enabled ? 'On, as the organization has it.' : ''
}

/** The scopes the page offers, from the server's own answer (a local install has one). */
export function scopeChoices(data) {
  return data && data.shared ? ['instance', 'org', 'department', 'workspace'] : ['instance']
}

/** Rows grouped by pillar in the order the server sent the pillars. */
export function pillarGroups(data, level = '') {
  const rows = (data && data.rows) || []
  const order = (data && data.pillars) || []
  const names = [...order, ...rows.map(r => r.category).filter(c => !order.includes(c))]
  return [...new Set(names)].map(name => ({ name, rows: filterByOverride(rows.filter(r => r.category === name), level) })).filter(g => g.rows.length)
}

/** The sidebar page a switchable row owns ({to, label}) from the row's nav keys, or null: a switched-on feature links to its page. */
export function featurePage(row, pages = NAV_PAGES) {
  const k = ((row && row.nav) || []).find(key => pages[key] && pages[key].paths[0])
  return k ? { to: pages[k].paths[0], label: pages[k].label } : null
}

/** { text, tone } of the state chip. */
export function chipOf(row) {
  const st = row.state || {}
  const kind = row.control && row.control.kind
  if (kind === 'fixed') return { text: 'Always on', tone: 'plain' }
  if (st.enabled) return { text: 'On', tone: 'ok' }
  const r = st.reason || ''
  if (r === 'killed') return { text: 'Killed', tone: 'bad' }
  if (r === 'not_in_edition') return { text: 'Not in your edition', tone: 'plain' }
  if (r === 'shared_only') return { text: 'Shared installs only', tone: 'plain' }
  if (r.startsWith('needs:')) return { text: 'Needs ' + r.slice('needs:'.length).replace(/_/g, ' '), tone: 'warn' }
  if (r === 'disabled_by_install') return { text: 'Off for the install', tone: 'plain' }
  if (r === 'disabled_by_scope') return { text: 'Off for this scope', tone: 'plain' }
  if (r === 'excluded_by_policy') return { text: 'Excluded by policy', tone: 'plain' }
  return { text: 'Off', tone: 'plain' }
}

/** Why the switch cannot be used right now, in words; '' when it can. */
export function lockedWhy(row, scope) {
  const c = row.control || {}
  if (c.kind === 'fixed') return 'A core part or a safety control: always on, never switched.'
  if (c.kind === 'linked' || c.kind === 'value') return 'Switched or set on its own page.'
  if (row.set_at === 'install' && scope !== 'instance') return 'Set at the install level: it cannot be switched below the install.'
  if ((scope === 'department' || scope === 'workspace') && !(c.scopes || []).includes(scope)) return 'Set by the organization; overriding is not allowed.'
  if (!(c.scopes || []).includes(scope)) return scope === 'instance' ? 'Not available on this install.' : 'Not available at this level.'
  if (c.locked) return `Set by the environment variable ${c.locked_by}: change it where the variable is set.`
  if (row.pending) return 'A request for this feature is waiting for approval.'
  return ''
}

export const canSwitch = (row, scope) => lockedWhy(row, scope) === ''

/** The state a click asks for. */
export const desiredOf = row => (row.state && row.state.enabled ? 'off' : 'on')

/** What the dialog shows for a plan the server made: { mode, title, lines, confirmLabel, danger }. mode: noop | blocked | confirm | request. */
export function planView(plan, { shared = false } = {}) {
  const name = plan.name || plan.id
  const on = plan.desired === 'on'
  const enables = (plan.cascades || []).filter(c => c.action === 'enable').map(c => `Also turns on ${c.name}. ${c.reason}`)
  const stops = (plan.cascades || []).filter(c => c.action === 'stops').map(c => `Stops working: ${c.name}. ${c.reason}`)
  const risky = (plan.consequences || []).map(c => `${c.name}: ${c.on} Cost: ${c.cost}`)
  const blocks = (plan.blocks || []).map(b => b.message)
  const effect = plan.effect && (on ? plan.effect.on : plan.effect.off)
  if (plan.noop) return { mode: 'noop', title: name, lines: { blocks: [], enables: [], stops: [], risky: [], effect: '' }, confirmLabel: '', danger: false }
  const mode = !plan.ok ? 'blocked' : plan.needs_approval && shared ? 'request' : 'confirm'
  const verb = plan.kill ? 'Kill' : on ? 'Turn on' : 'Turn off'
  return {
    mode, danger: !!plan.kill || (!on && stops.length > 0),
    title: plan.kill ? `Kill ${name} now?` : mode === 'request' ? `Ask for approval to turn on ${name}?` : `${verb} ${name}?`,
    confirmLabel: mode === 'request' ? 'Send for approval' : plan.kill ? 'Kill it now' : verb,
    lines: { blocks, enables, stops, risky, effect: effect || '' },
  }
}

/** One line for a request: what, at which level, who asked and when. */
export function requestLine(r, names = {}, options = []) {
  const ov = r.plan && r.plan.kind === 'override'
  const fid = ov ? String(r.feature_id).replace(/^override:/, '') : r.feature_id
  const what = ov ? `${names[fid] || fid}: allow overrides (${overrideLabel(options, r.plan.override_at)})` : `${names[fid] || fid}: ${r.kill ? 'kill' : r.desired === 'on' ? 'turn on' : 'turn off'}`
  const where = r.scope_kind === 'system' ? 'this install' : `${r.scope_kind} ${r.scope_id}`
  return `${what} (${where}), asked by ${r.requested_by} on ${String(r.requested_at || '').slice(0, 10)}`
}

/** The buttons a person may press on a pending request. The server still decides: a self-approval is refused unless the opt-in is set. */
export function requestActions(r, me, soloOptin) {
  if (!r || r.state !== 'pending') return []
  if (r.requested_by === me) return soloOptin ? ['approve', 'cancel'] : ['cancel']
  return ['approve', 'reject']
}

/** The query the control read takes for the chosen scope. */
export function scopeQuery(scope, orgId, workspaceId, departmentId = '') {
  if (scope === 'department' && departmentId) return `?department_id=${encodeURIComponent(departmentId)}`
  if (scope === 'org' && orgId) return `?org_id=${encodeURIComponent(orgId)}`
  if (scope === 'workspace' && workspaceId) return `?workspace_id=${encodeURIComponent(workspaceId)}`
  return ''
}

/** The words after a switch was sent: { tone, text } from the status and the answer. */
export function outcomeOf(status, body) {
  const b = body || {}
  if (status === 200 && b.noop) return { tone: 'info', text: 'Nothing to change: it is already in that state.' }
  if (status === 200 && b.applied && b.cleared !== undefined) return { tone: 'ok', text: `Cleared ${b.cleared} override${b.cleared === 1 ? '' : 's'}. The change is in the audit log.` }
  if (status === 200 && b.applied) return { tone: 'ok', text: 'Switched. The change is in the audit log.' }
  if (status === 202) return { tone: 'info', text: 'Sent for approval. Nothing changes until a second administrator approves it.' }
  if (status === 409 && b.error === 'blocked') return { tone: 'error', text: 'It cannot be switched: ' + ((b.plan && b.plan.blocks && b.plan.blocks[0] && b.plan.blocks[0].message) || 'blocked.') }
  if (status === 409 && b.error === 'already_pending') return { tone: 'warn', text: 'A request for this feature is already waiting.' }
  if (status === 403 && b.error === 'self_approval') return { tone: 'error', text: 'You asked for this change, so you cannot approve it. Another administrator must.' }
  return { tone: 'error', text: b.error ? String(b.error).replace(/_/g, ' ') : `The change failed (HTTP ${status}).` }
}
