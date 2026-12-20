// Enumerated setup inputs (plan 2026-11-12, enumerated inputs): the option lists come from the Rust validator through
// the API (`options` on GET /api/connect/clients/config and /api/connect/upstreams/config); nothing here copies a list.
// A saved value outside the list is kept, shown selected and flagged, and never dropped or rewritten.

export const UNKNOWN = 'not a known option'

const norm = (o) => (o && typeof o === 'object' ? o : { value: o, label: String(o) })

/** The rows of a select: the API's options (plain values or {value, label, disabled, reason}) and, when the current
    value is not one of them, that value too, flagged. `extra` rows go first (for example Inherit). */
export function choiceRows(options, value, extra = []) {
  const rows = [...extra.map(norm), ...(Array.isArray(options) ? options : []).map(norm)]
  const has = rows.some((o) => String(o.value) === String(value))
  if (!has && value !== undefined && value !== null) rows.push({ value, label: `${value} (${UNKNOWN})`, unknown: true })
  return rows.map((o) => ({ value: o.value, label: o.label === undefined ? String(o.value) : o.label, disabled: !!o.disabled,
    reason: o.reason || '', unknown: !!o.unknown }))
}

/** The rows of a multi-select: every API option with whether it is chosen, then chosen values outside the list
    (flagged `unknown`, or `custom` when the field accepts values outside the list). */
export function multiRows(options, chosen, { custom = false, disabled = () => '' } = {}) {
  const list = (Array.isArray(options) ? options : []).map(norm)
  const sel = Array.isArray(chosen) ? chosen.map(String) : []
  const rows = list.map((o) => ({ value: String(o.value), label: o.label === undefined ? String(o.value) : o.label,
    checked: sel.includes(String(o.value)), reason: disabled(String(o.value)) || '', unknown: false, custom: false }))
  for (const v of sel) {
    if (!rows.some((r) => r.value === v)) rows.push({ value: v, label: v, checked: true, reason: '', unknown: !custom, custom })
  }
  return rows
}

/** Toggle `v` in a chosen list, keeping the order of what was there (a value outside the list is kept as written). */
export function toggleValue(chosen, v, on) {
  const cur = Array.isArray(chosen) ? chosen : []
  if (on) return cur.includes(v) ? cur : [...cur, v]
  return cur.filter((x) => x !== v)
}

/** Whether an options object from the API carries a list for `key` (an older native core sends none). */
export const hasOptions = (opts, key) => !!(opts && Array.isArray(opts[key]) && opts[key].length)
