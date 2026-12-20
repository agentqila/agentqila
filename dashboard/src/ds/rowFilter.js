// Free-text filter for rows already on the page (the shared table filter, components/ds/TableFilter).

/** A list shorter than this has no filter box: it costs more room than it saves. */
export const FILTER_MIN = 10

const text = v => (v == null ? '' : typeof v === 'object' ? '' : String(v)).toLowerCase()

/** The text a row is searched on: each field is a key (dotted paths allowed) or a function(row) -> value or array of values. */
export function rowText(row, fields) {
  const out = []
  for (const f of fields) {
    let v
    if (typeof f === 'function') v = f(row)
    else v = String(f).split('.').reduce((o, k) => (o == null ? undefined : o[k]), row)
    if (Array.isArray(v)) out.push(...v.map(text))
    else out.push(text(v))
  }
  return out.join(' \n ')
}

/** Rows that contain every word of the query (any order, any field). An empty query keeps every row. */
export function filterRows(rows, query, fields) {
  const list = Array.isArray(rows) ? rows : []
  const words = String(query || '').toLowerCase().split(/\s+/).filter(Boolean)
  if (!words.length) return list
  return list.filter(r => { const t = rowText(r, fields); return words.every(w => t.includes(w)) })
}

/** "Showing 3 of 40" (or "40 rows" when nothing is filtered out). */
export function countNote(shown, total, noun = 'row') {
  if (shown === total) return `${total} ${noun}${total === 1 ? '' : 's'}`
  return `Showing ${shown} of ${total}`
}

/** The filter query after a render: a changed `initial` (the page was opened again with another link filter) replaces
    it; otherwise the typed query stays. */
export function nextFilterQuery({ prevInitial = '', initial = '', query = '' } = {}) {
  return String(prevInitial || '') !== String(initial || '') ? String(initial || '') : query
}
