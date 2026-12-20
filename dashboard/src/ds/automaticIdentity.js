// Automatic identity (Admin > Identity > Automatic): pure shaping of what the server answers. The decisions (the plan, the
// safety cap, what a mapping may grant) are the server's (Rust cc-identity::dirsync); this module only words them.

// The headline of a preview: people-first, "would add 12, change 3, deactivate 2".
export function headline(summary) {
  const s = summary || {}
  const add = (s.create || 0) + (s.adopt || 0) + (s.group_create || 0)
  const change = (s.update || 0) + (s.reactivate || 0) + (s.group_update || 0) + (s.grant_add || 0) + (s.grant_change || 0)
    + (s.grant_remove || 0) + (s.members_add || 0) + (s.members_remove || 0)
  const off = (s.deactivate || 0) + (s.group_remove || 0)
  if (!add && !change && !off) return 'Nothing would change'
  return `Would add ${add}, change ${change}, deactivate ${off}`
}

const WHY = {
  deleted_in_directory: 'deleted in the directory',
  disabled_in_directory: 'disabled in the directory',
  left_mapped_groups: 'no longer in a mapped group',
  not_sync_managed: 'made another way (SCIM, sign-in or by hand); not adopted',
  inactive_in_directory: 'disabled in the directory',
  mapped_group_not_in_directory: 'a mapping names a group the directory does not have',
  department_has_admin_and_viewer_only: 'a department has admin and viewer only',
  clamped_below_department_roles: 'the ceiling is below department admin',
  mapping_without_target: 'a mapping needs a department or workspace',
  mapping_without_group: 'a mapping needs a group',
  duplicate_directory_id: 'the directory listed an id twice',
}

export function reasonText(reason) {
  if (WHY[reason]) return WHY[reason]
  const m = /^clamped_(\w+?)_to_(\w+)$/.exec(reason || '')
  if (m) return `${m[1]} clamped to ${m[2]} (the sync ceiling or the org-admin setting)`
  return String(reason || '').replace(/_/g, ' ')
}

const who = l => l.user_name || l.display_name || l.external_id

// Collapsible sections of a plan: [{key, title, rows: [text]}], empty ones left out.
export function planSections(plan) {
  if (!plan) return []
  const i = plan.identities || {}
  const g = plan.groups || {}
  const gr = plan.grants || {}
  const grant = l => `${who(l)} ${l.level}${l.target ? ' ' + l.target : ''}: ${l.from ? l.from + ' to ' : ''}${l.role}`
  const out = [
    { key: 'create', title: 'People and service principals to add', rows: (i.create || []).map(l => `${who(l)}${l.kind === 'service_principal' ? ' (service principal)' : ''}`) },
    { key: 'adopt', title: 'Existing accounts to adopt', rows: (i.adopt || []).map(who) },
    { key: 'update', title: 'Profiles to update', rows: (i.update || []).map(who) },
    { key: 'reactivate', title: 'Accounts to turn back on', rows: (i.reactivate || []).map(who) },
    { key: 'deactivate', title: 'Accounts to deactivate (tokens revoked)', rows: (i.deactivate || []).map(l => `${who(l)}: ${reasonText(l.reason)}`) },
    { key: 'groups', title: 'Groups', rows: [...(g.create || []).map(x => `add ${x.display_name || x.external_id}`),
      ...(g.update || []).map(x => `rename to ${x.display_name}`), ...(g.remove || []).map(x => `remove ${x.display_name || x.external_id}`)] },
    { key: 'members', title: 'Group members', rows: [...(g.members_add || []).map(m => `+ ${m.member} in ${m.group}`), ...(g.members_remove || []).map(m => `- ${m.member} from ${m.group}`)] },
    { key: 'grants', title: 'Access given by mappings', rows: [...(gr.add || []).map(l => 'add ' + grant(l)), ...(gr.change || []).map(l => 'change ' + grant(l)), ...(gr.remove || []).map(l => 'remove ' + grant(l))] },
    { key: 'skipped', title: 'Left alone', rows: (plan.skipped || []).map(n => `${n.id || 'an entry'}: ${reasonText(n.reason)}`) },
    { key: 'notes', title: 'Notes', rows: (plan.notes || []).map(n => `${n.id}: ${reasonText(n.reason)}`) },
  ]
  return out.filter(s => s.rows.length)
}

// The safety-cap line: {tone: 'ok' | 'warn' | 'blocked', text, needsConfirm}.
export function capStatus(cap) {
  if (!cap) return { tone: 'ok', text: '', needsConfirm: false }
  if (cap.blocked === 'empty_directory') return { tone: 'blocked', text: 'The directory returned no people, so nothing can be applied.', needsConfirm: false }
  const base = `${cap.removed_users} of ${cap.managed_users} synced people would be removed (the limit is ${cap.limit_pct}% or ${cap.limit_count}).`
  if (cap.exceeded) return { tone: 'warn', text: base + ' This is over the limit: applying needs your confirmation.', needsConfirm: true }
  return { tone: 'ok', text: base + ' Within the limit.', needsConfirm: false }
}

// The last-sync chip: {tone: 'neutral' | 'ok' | 'warn' | 'bad', text}.
export function statusChip(state, config) {
  if (!config || !config.configured) return { tone: 'neutral', text: 'Not set up' }
  if (!state || !state.last_run_at) return { tone: 'neutral', text: 'Never synced' }
  const when = String(state.last_run_at).slice(0, 16).replace('T', ' ')
  if (state.last_outcome === 'ok') return { tone: 'ok', text: `Synced ${when}` }
  if (state.last_outcome === 'refused') return { tone: 'warn', text: `Waiting for you (${when})` }
  if (state.last_outcome === 'busy') return { tone: 'warn', text: `Busy (${when})` }
  return { tone: 'bad', text: `Failed ${when}` }
}

export const levelRoles = (schema, level) => ((schema && schema.levels) || []).find(l => l.id === level)?.roles || []
export const roleLabel = (schema, level, role) => (((schema && schema.role_labels) || {})[level] || {})[role] || role
export const levelLabel = (schema, level) => ((schema && schema.levels) || []).find(l => l.id === level)?.label || level

// A mapping row as the table shows it: group name, level, target and role in words.
export function mappingRow(m, schema, names) {
  const target = m.level === 'org' ? 'Whole organization' : (names[m.level] || {})[m.target_id] || m.target_id
  return { id: m.mapping_id, group: m.group_name || m.group_id, level: levelLabel(schema, m.level), target, role: roleLabel(schema, m.level, m.role) }
}

// Whether a Save of the configuration form has anything to send; returns the changed keys only.
export function configChanges(form, config) {
  const out = {}
  for (const k of Object.keys(form)) {
    const v = typeof form[k] === 'string' ? form[k].trim() : form[k]
    if (v !== (config[k] ?? (typeof v === 'string' ? '' : v))) out[k] = v
  }
  return out
}

// Rows for the history table.
export function runRows(runs) {
  return (runs || []).map(r => {
    const c = r.counts || {}
    const bits = []
    for (const [k, label] of [['create', 'added'], ['update', 'updated'], ['deactivate', 'deactivated'], ['grant_add', 'grants added'], ['grant_remove', 'grants removed']]) {
      if (c[k]) bits.push(`${c[k]} ${label}`)
    }
    return { id: r.run_id, when: String(r.started_at).slice(0, 16).replace('T', ' '), mode: r.mode === 'apply' ? 'Applied' : 'Preview',
      trigger: r.trigger, outcome: r.outcome, summary: bits.join(', ') || (r.outcome === 'ok' ? 'no changes' : ''), error: r.message || r.error_code || '' }
  })
}
