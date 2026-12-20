// Workspace Protection settings (GET/PUT /api/settings/protection): privacy mode, content storage and debug logs of
// ONE workspace. The server resolves every value (Rust resolve_levels: the strictest level wins, a lower level only
// tightens); this file only names it. No secret is ever typed here: the encryption key is shown as present or not.

export const PROTECTION_URL = '/api/settings/protection'
export const FIELDS = ['privacy_mode', 'content_storage', 'debug_logs']
export const FIELD_LABEL = { privacy_mode: 'Privacy mode', content_storage: 'Content storage', debug_logs: 'Debug logs' }
export const VALUE_LABEL = {
  standard: 'Standard (redacted)', encrypted: 'Encrypted', sealed: 'Sealed', on: 'On', off: 'Off',
}
const SHORT = { standard: 'Standard', encrypted: 'Encrypted', sealed: 'Sealed', on: 'On', off: 'Off' }
const LEVEL = { install_floor: 'install floor', organization: 'organization', this_workspace: 'this workspace' }
const CLOSED = { privacy_mode: ['standard', 'encrypted', 'sealed'], content_storage: ['on', 'off'], debug_logs: ['on', 'off'] }

/** Where a field's effective value comes from, in words. */
export function sourceText(f) {
  if (!f) return '-'
  const lvl = LEVEL[f.source] || 'install floor'
  return f.raised ? `raised to ${SHORT[f.effective] || f.effective} by the ${lvl}` : lvl
}

/** The panel model from the GET view, or null while loading. */
export function protectionModel(view) {
  if (!view || !view.fields) return null
  const key = view.encryption_key_present === true
  const rows = FIELDS.map((field) => {
    const f = view.fields[field] || {}
    const allowed = new Set(f.allowed || [])
    const choices = CLOSED[field].map((value) => {
      let reason = ''
      if (!allowed.has(value)) reason = `below the floor (${SHORT[f.minimum] || f.minimum})`
      else if (value === 'encrypted' && !key) reason = 'no encryption key is available'
      return { value, label: VALUE_LABEL[value], disabled: !!reason, reason }
    })
    return {
      field, label: FIELD_LABEL[field], effective: VALUE_LABEL[f.effective] || f.effective || '-',
      source: sourceText(f), minimumLabel: SHORT[f.minimum] || f.minimum || '-', current: f.workspace || '', choices,
    }
  })
  const priv = view.edit_privilege || 'config'
  return {
    rows, keyPresent: key, canEdit: view.can_edit === true, installKnown: view.install_known !== false,
    denyReason: view.can_edit === true ? '' : `Changing protection needs the '${priv}' privilege on this workspace. You can read the settings but not save them.`,
    updatedBy: view.updated_by || '', updatedAt: view.updated_at || '',
  }
}

/** The PUT body for {field: value | ''} ('' = inherit); null = revert everything to inherited. The server refuses a
 *  body without all three fields (422 all_fields_required), so every field is always sent. */
export function protectionBody(choice) {
  choice = choice || {}
  const body = {}
  for (const f of FIELDS) {
    const v = choice[f] || ''
    if (v && !CLOSED[f].includes(v)) return { error: `${FIELD_LABEL[f]}: choose one of the listed values.` }
    body[f] = v || null
  }
  return { body }
}
