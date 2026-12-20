// The Level chip of the Admin lists (view levels S6): which level a row's grant or setting sits at. The words are the Admin
// console's own SCOPES labels (adminLayout.js), so a list says "Department" exactly where the console home does. Which level
// a person's grants sit at is the server's answer (Rust `view_scopes.principal_levels`, GET /api/account/levels); this file
// only names it and looks it up.
import { SCOPES } from './adminLayout.js'

/** The label of a level key (organization, department, workspace, personal, instance); the key itself for an unknown one. */
export const levelChipLabel = (key) => SCOPES[key] || String(key || '')

/** The chip's facts for one row: `{key, label, detail}` from the levels answer (`kind` is users or groups), or null while the
 *  answer is not loaded or knows no such row (the chip then draws nothing, never a guess). */
export function levelOfRow(levels, kind, id) {
  const row = levels && levels[kind] && levels[kind][id]
  if (!row || !row.level) return null
  return { key: row.level, label: levelChipLabel(row.level), detail: row.detail || '' }
}

/** A sortable text for the Level column: "Department: Finance", "Workspace: A, B", or '' for a row with no answer. */
export function levelSortText(levels, kind, id) {
  const l = levelOfRow(levels, kind, id)
  return l ? (l.detail ? `${l.label}: ${l.detail}` : l.label) : ''
}
