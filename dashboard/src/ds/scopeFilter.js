// The Workspace and Department columns and filters of Admin > Users and Groups (GET /api/account/levels).
// Which workspaces and departments a person holds, the first-two-plus-N chips and the filter predicate are the server's
// answer (Rust `view_scopes.principal_levels`); this file only reads the URL, names the answer and looks rows up.

/** The filter value that means "no workspace" / "no department" (the same word the server uses). */
export const NONE = '__none__'

/** The two dimensions: the answer's key, the URL parameter (so a link keeps the filter), the API parameter and the words. */
export const DIMENSIONS = {
  workspace: { list: 'workspaces', chips: 'workspace_chips', param: 'ws', api: 'workspace', label: 'Workspace', none: 'No workspace' },
  department: { list: 'departments', chips: 'department_chips', param: 'dept', api: 'department', label: 'Department', none: 'No department' },
  // the registering person of a list's rows (org Agents and Tools); the people lists do not use it
  owner: { list: 'owners', chips: '', param: 'owner', api: 'owner', label: 'Owner', none: 'No owner' },
}

/** The ids a URL query string holds for `dimension` (comma separated, de-duplicated, at most 50). */
export function idsFromSearch(search, dimension) {
  const raw = new URLSearchParams(search || '').get(DIMENSIONS[dimension].param) || ''
  return [...new Set(raw.split(',').map(x => x.trim()).filter(Boolean))].slice(0, 50)
}

/** `search` with the ids of `dimension` set (none: the parameter is removed); other parameters are kept. */
export function searchWithIds(search, dimension, ids) {
  const next = new URLSearchParams(search || '')
  const { param } = DIMENSIONS[dimension]
  if (ids && ids.length) next.set(param, ids.join(','))
  else next.delete(param)
  return next.toString()
}

/** The query the levels read takes for the chosen ids ('' when nothing is chosen). */
export function levelsQuery(filter) {
  const next = new URLSearchParams()
  for (const d of Object.keys(DIMENSIONS)) {
    const ids = (filter && filter[DIMENSIONS[d].list]) || []
    if (ids.length) next.set(DIMENSIONS[d].api, ids.join(','))
  }
  return next.toString() ? `?${next}` : ''
}

/** A person's entries on one dimension: `{shown: [{id, name}], more, all: [{id, name}]}`. Empty when the answer is not loaded. */
export function scopeEntries(levels, kind, id, dimension) {
  const row = levels && levels[kind] && levels[kind][id]
  const d = DIMENSIONS[dimension]
  if (!row) return { shown: [], more: 0, all: [] }
  const chips = row[d.chips] || {}
  return { shown: chips.shown || [], more: chips.more || 0, all: row[d.list] || [] }
}

/** A sortable text for the column: the names, joined; '' when none. */
export function scopeSortText(levels, kind, id, dimension) {
  return scopeEntries(levels, kind, id, dimension).all.map(e => e.name).join(', ')
}

/** The dropdown's options for one dimension: what the viewer may see, from the server, plus the "no ..." choice. */
export function scopeOptions(levels, dimension) {
  const d = DIMENSIONS[dimension]
  const given = (levels && levels.options && levels.options[d.list]) || []
  return [{ value: NONE, label: d.none }, ...given.map(o => ({ value: o.id, label: o.name }))]
}

/** The rows the filter keeps: all of them when no filter is active, else the ids the server matched (`rowId` names the id). */
export function keepMatches(rows, levels, rowId = r => r.id) {
  if (!levels || !Array.isArray(levels.matches)) return rows
  const keep = new Set(levels.matches)
  return rows.filter(r => keep.has(rowId(r)))
}

/** The title of a chip group: every name, so a "+2" can be read without opening anything. */
export function scopeTitle(entries) {
  return entries.all.map(e => e.name).join(', ')
}

/** The words of the chip that stands for the hidden entries ("+2"). */
export const moreText = n => `+${n}`

/** A row's entries on one dimension from the `scope` object a list API puts on each row (Rust `view_scopes.row_scopes`):
 *  `{shown, more, all}`, empty when the row carries none. */
export function rowEntries(scope, dimension) {
  const d = DIMENSIONS[dimension]
  if (!scope) return { shown: [], more: 0, all: [] }
  const chips = scope[d.chips] || {}
  return { shown: chips.shown || [], more: chips.more || 0, all: scope[d.list] || [] }
}

/** A sortable text for a row's workspaces or departments, from its `scope` ('' when none). */
export function rowSortText(scope, dimension) {
  return rowEntries(scope, dimension).all.map(e => e.name).join(', ')
}

/** The dropdown options of a list API's `options` object (`{workspaces, departments, owners}`), with the "none" choice. */
export function rowOptions(options, dimension) {
  return scopeOptions({ options }, dimension)
}

/** Whether any dimension of `filter` (`{workspaces, departments, owners}`) is chosen. */
export function filterActive(filter) {
  return !!filter && Object.values(DIMENSIONS).some(d => ((filter[d.list]) || []).length > 0)
}
