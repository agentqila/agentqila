// Pure state logic of the dashboard editor. No React, no network. Rust validates every widget spec and owns the matrix of
// valid metric / dimension / chart combinations (served by GET /api/dashboards/schema); this file only reads that schema to
// decide what the dropdowns offer, keeps a draft apart from the saved copy, and shapes the requests.
import { GRID_COLUMNS, stableKey } from './widgets.js'

const clone = (v) => JSON.parse(JSON.stringify(v))
export const NONE = 'none'
/** Widget keys Rust accepts (docs/superpowers/specs/2026-11-20-widget-dashboards-api.md); used only for the import pre-check. */
export const WIDGET_KEYS = ['id', 'kind', 'source', 'metric', 'dimension', 'filter', 'chart_type', 'compare', 'size', 'pos', 'panel', 'title', 'subtitle', 'hint', 'testid', 'no_data', 'window', 'breakdown', 'subs', 'link', 'trend', 'badge', 'limit', 'sort', 'region', 'pinned']
export const BODY_KEYS = ['widgets', 'regions', 'filter_bar', 'footer', 'default_window', 'guide', 'fixed_panels']
export const ENVELOPE_KEYS = ['format', 'format_version', 'page', 'name', 'curated_key', 'spec']
export const WIDGET_ID_RE = /^[a-z0-9_-]{1,48}$/

export const isCurated = (d) => !!d && (d.read_only === true || String(d.id || '').startsWith('curated:'))

const specOf = (d) => (d && d.spec && typeof d.spec === 'object' ? d.spec : { widgets: [] })

// ---- draft state -------------------------------------------------------------------------------------------------------

/** Editor state for a dashboard: `saved` is what the server holds, `draft` is what is on screen. Nothing is stored until Save. */
export function fromDashboard(d) {
  const spec = clone(specOf(d))
  if (!Array.isArray(spec.widgets)) spec.widgets = []
  return {
    id: d.id, page: d.page, version: d.version, readOnly: isCurated(d), isDefault: !!d.is_default,
    curatedKey: d.curated_key || null, curatedVersion: d.curated_version ?? null, curatedChanged: !!d.curated_changed,
    savedName: d.name || '', draftName: d.name || '', saved: spec, draft: clone(spec),
  }
}

export function isDirty(s) {
  return !!s && (stableKey(s.draft) !== stableKey(s.saved) || s.draftName !== s.savedName)
}

/** Discard every unsaved edit: the draft returns to the last saved copy. */
export function resetDraft(s) {
  return { ...s, draft: clone(s.saved), draftName: s.savedName }
}

/** After a successful save: the server's answer becomes both the saved copy and the draft. */
export function markSaved(s, d) {
  return fromDashboard(d)
}

export const draftWidgets = (s) => (s && s.draft && Array.isArray(s.draft.widgets) ? s.draft.widgets : [])
const withWidgets = (s, widgets) => ({ ...s, draft: { ...s.draft, widgets } })

const SAFE = (v) => String(v || 'widget').toLowerCase().replace(/[^a-z0-9_-]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 36) || 'widget'

/** A widget id not used in the dashboard: `<base>`, then `<base>_2`, `<base>_3`... (1-48 chars a-z 0-9 _ -). */
export function nextWidgetId(widgets, base) {
  const used = new Set((widgets || []).map((w) => w.id))
  const b = SAFE(base)
  if (!used.has(b)) return b
  for (let n = 2; ; n++) { const id = `${b}_${n}`; if (!used.has(id)) return id }
}

/** Add a widget at the bottom of the grid (x 0, below the lowest widget), keeping its size. */
export function addWidget(s, widget) {
  const widgets = draftWidgets(s)
  const w = Math.min(GRID_COLUMNS, Math.max(1, (widget.size && widget.size.w) || 3))
  const h = Math.max(1, (widget.size && widget.size.h) || 2)
  const bottom = widgets.reduce((m, x) => Math.max(m, ((x.pos && x.pos.y) || 0) + ((x.size && x.size.h) || 1)), 0)
  const added = { ...widget, id: nextWidgetId(widgets, widget.id), size: { w, h }, pos: { x: 0, y: bottom } }
  return withWidgets(s, [...widgets, added])
}

export function removeWidget(s, id) {
  return withWidgets(s, draftWidgets(s).filter((w) => w.id !== id))
}

/** Apply a react-grid-layout layout ([{i,x,y,w,h}]) to the draft: position and size only, clamped to the 12-column grid.
    An unchanged layout returns the same state object (so a mount-time onLayoutChange does not dirty the draft). */
export function applyLayout(s, layout) {
  const byId = new Map((Array.isArray(layout) ? layout : []).map((l) => [String(l.i), l]))
  let changed = false
  const widgets = draftWidgets(s).map((w) => {
    const l = byId.get(w.id)
    if (!l) return w
    const sw = Math.min(GRID_COLUMNS, Math.max(1, Math.round(l.w)))
    const sh = Math.min(8, Math.max(1, Math.round(l.h)))
    const sx = Math.min(GRID_COLUMNS - sw, Math.max(0, Math.round(l.x)))
    const sy = Math.min(200, Math.max(0, Math.round(l.y)))
    const cur = { x: (w.pos && w.pos.x) || 0, y: (w.pos && w.pos.y) || 0, w: (w.size && w.size.w) || 1, h: (w.size && w.size.h) || 1 }
    if (cur.x === sx && cur.y === sy && cur.w === sw && cur.h === sh) return w
    changed = true
    return { ...w, pos: { x: sx, y: sy }, size: { w: sw, h: sh } }
  })
  return changed ? withWidgets(s, widgets) : s
}

/** The draft as react-grid-layout items. */
export function toLayout(s) {
  return draftWidgets(s).map((w) => ({ i: w.id, x: (w.pos && w.pos.x) || 0, y: (w.pos && w.pos.y) || 0, w: (w.size && w.size.w) || 3, h: (w.size && w.size.h) || 2, minW: 1, minH: 1, maxW: GRID_COLUMNS, maxH: 8 }))
}

export const setName = (s, name) => ({ ...s, draftName: String(name) })

// ---- who may do what ---------------------------------------------------------------------------------------------------

/** The editing path of a dashboard: a curated one is duplicated first (one click), a workspace one is edited in place. */
export const editPath = (d) => (isCurated(d) ? 'duplicate' : 'edit')
export const READ_ONLY_TEXT = 'This dashboard is read-only. Duplicate it to edit'
export const READ_ONLY_ADD_TEXT = 'This dashboard is read-only. Duplicate it to add widgets'
export const ADMIN_ONLY_TEXT = 'Only a workspace admin can save'

/** What an edit intent (Edit, Add widget, drag, resize, remove, change widget) does on a dashboard:
    'none' for a non-admin (no edit controls at all), 'copy' for an admin on a curated dashboard (the workspace copy is made or
    reused first, then the action continues on it), 'edit' for an admin on a workspace dashboard (in place). */
export const editAccess = ({ isAdmin, readOnly }) => (!isAdmin ? 'none' : readOnly ? 'copy' : 'edit')
export const VIEWER_NOTE_TEXT = 'Only workspace admins can edit dashboards'
export const copyNote = (title) => `Editing your copy of ${title || 'this dashboard'}. The original stays unchanged.`
/** The title of the original of a copy, for the note: the copy is named "<Title>: my copy [N]". */
export const originalTitle = (name) => String(name || '').replace(/(?:: |, )my copy(?: \d+)?$/, '') || String(name || '')
export const RESET_ORIGINAL_BODY = "Your copy's widgets and layout are replaced by the original's current ones and this is saved at once. Your changes in this copy are lost; the original is not touched."
/** Reset to original is offered for a workspace copy of a curated dashboard, to an admin. */
export const canResetToOriginal = (s, isAdmin) => !!s && !!isAdmin && !s.readOnly && !!s.curatedKey && !s.local

/** Save is for workspace admins. Others keep a local draft (the editor still works) and see why Save is off. */
export function saveGate({ isAdmin, readOnly, dirty }) {
  if (readOnly) return { allowed: false, reason: READ_ONLY_TEXT }
  if (!isAdmin) return { allowed: false, reason: ADMIN_ONLY_TEXT }
  if (!dirty) return { allowed: false, reason: 'No changes to save' }
  return { allowed: true, reason: '' }
}

/** A name for a copy that no dashboard of the page uses: "X, my copy", then "X, my copy 2"... (a taken name is a 409). */
export function copyName(base, taken = []) {
  const used = new Set((taken || []).map((n) => String(n).toLowerCase()))
  const first = `${base || 'Dashboard'}, my copy`
  if (!used.has(first.toLowerCase())) return first
  for (let n = 2; ; n++) if (!used.has(`${first} ${n}`.toLowerCase())) return `${first} ${n}`
}
// A duplicate sends NO name: the server picks the first free "<source>, my copy", "<source>, my copy 2"... (an explicit taken name is a 409).
export const duplicateBody = (d) => ({ page: d.page, from: d.id })
export const saveBody = (s) => ({ expected_version: s.version, spec: s.draft, name: s.draftName })
/** "Keep my version" of a copy whose original changed: the saved spec and name, unchanged, with acknowledge_original (the server moves curated_version). */
export const keepMineBody = (s) => ({ expected_version: s.version, spec: s.saved, name: s.savedName, acknowledge_original: true })
/** "Reset to the new original": the server replaces the copy's spec with the original's current one. */
export const adoptBody = (s) => ({ expected_version: s.version })

/** What a failed request means: a moved version offers Reload (no merge), a refusal says who may save, a rejected spec lists Rust's messages. */
export function classifyError(status, body) {
  const code = body && typeof body.error === 'string' ? body.error : (body && body.error && body.error.code) || ''
  const msg = (body && (body.message || (body.error && body.error.message))) || ''
  const list = body && Array.isArray(body.errors) ? body.errors.map((e) => (e.field ? `${e.field}: ${e.message}` : e.message)) : []
  if (status === 409 && code === 'dashboard_version_conflict') return { kind: 'conflict', message: 'Changed by someone else', offerReload: true, errors: [] }
  if (status === 409 && code === 'dashboard_exists') return { kind: 'exists', message: msg || 'A dashboard with that name already exists.', offerReload: false, errors: [] }
  if (status === 403 && code === 'curated_read_only') return { kind: 'read_only', message: READ_ONLY_TEXT, offerReload: false, errors: [] }
  if (status === 403) return { kind: 'forbidden', message: ADMIN_ONLY_TEXT, offerReload: false, errors: [] }
  if (status === 404 && code === 'original_not_found') return { kind: 'original_gone', message: 'The curated dashboard this was copied from no longer exists.', offerReload: false, errors: [] }
  if (status === 422 && code === 'no_original') return { kind: 'no_original', message: 'This dashboard is not a copy of a curated one.', offerReload: false, errors: [] }
  if (status === 404) return { kind: 'missing', message: 'This dashboard no longer exists.', offerReload: true, errors: [] }
  if (status === 422) return { kind: 'invalid', message: msg || 'The dashboard was refused.', offerReload: false, errors: list }
  return { kind: 'other', message: msg || `The request failed (HTTP ${status}).`, offerReload: false, errors: list }
}

// ---- the Add widget drawer: options come from the schema only ----------------------------------------------------------

const label = (k) => String(k).replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase())
const metricOf = (schema, key) => (schema && Array.isArray(schema.metrics) ? schema.metrics.find((m) => m.key === key) : null)
const dimOf = (schema, key) => (schema && Array.isArray(schema.dimensions) ? schema.dimensions.find((d) => d.key === key) : null)

export const metricOptions = (schema) => (schema && Array.isArray(schema.metrics) ? schema.metrics.map((m) => ({ value: m.key, label: m.label || label(m.key) })) : [])

/** Breakdowns offered for a metric: "None (total)" plus the dimensions of ITS row of the Rust matrix, nothing else. */
export function dimensionOptions(schema, metric) {
  const m = metricOf(schema, metric)
  if (!m) return []
  const dims = (m.dimensions || []).filter((d) => d !== NONE)
  return [{ value: NONE, label: 'None (total)' }, ...dims.map((d) => ({ value: d, label: label(d) }))]
}

/** Chart types for (metric, dimension): the metric's list narrowed by what the dimension allows. stacked_bar needs a
    breakdown field this drawer does not collect, so it is not offered (a subset of the schema, never more). */
export function chartOptions(schema, metric, dimension) {
  const m = metricOf(schema, metric)
  if (!m) return []
  const dim = dimension === NONE ? null : dimOf(schema, dimension)
  const byMetric = m.chart_types || []
  const byDim = dimension === NONE ? ['number'] : (dim && Array.isArray(dim.chart_types) ? dim.chart_types : null)
  const ok = byDim ? byMetric.filter((c) => byDim.includes(c)) : byMetric
  return ok.filter((c) => c !== 'stacked_bar').map((c) => ({ value: c, label: label(c) }))
}

/** Compare choices: only a number tile compares; options are the schema's `compares`. */
export function compareOptions(schema, chart) {
  if (chart !== 'number') return []
  const list = schema && Array.isArray(schema.compares) ? schema.compares : []
  return list.map((c) => ({ value: c, label: c === 'none' ? 'None' : label(c) }))
}

/** All four dropdowns for a choice {metric, dimension, chart_type, compare}; invalid dependants are corrected to the first valid option. */
export function resolveChoice(schema, choice) {
  const metrics = metricOptions(schema)
  const metric = metrics.some((o) => o.value === choice.metric) ? choice.metric : (metrics[0] ? metrics[0].value : '')
  const dimensions = dimensionOptions(schema, metric)
  const dimension = dimensions.some((o) => o.value === choice.dimension) ? choice.dimension : NONE
  const charts = chartOptions(schema, metric, dimension)
  const chart_type = charts.some((o) => o.value === choice.chart_type) ? choice.chart_type : (charts[0] ? charts[0].value : '')
  const compares = compareOptions(schema, chart_type)
  const compare = compares.some((o) => o.value === choice.compare) ? choice.compare : NONE
  return { choice: { metric, dimension, chart_type, compare }, metrics, dimensions, charts, compares }
}

/** Problems of a choice against the schema (empty = valid). Rust re-checks on query and save; this keeps a bad preview off the wire. */
export function choiceProblems(schema, choice) {
  const out = []
  const m = metricOf(schema, choice.metric)
  if (!m) return [`Unknown metric "${choice.metric}"`]
  if (choice.dimension !== NONE && !(m.dimensions || []).includes(choice.dimension)) out.push(`${m.label || m.key} cannot be broken down by ${choice.dimension}`)
  if (!chartOptions(schema, choice.metric, choice.dimension).some((o) => o.value === choice.chart_type)) out.push(`${choice.chart_type} is not a valid chart for this breakdown`)
  return out
}

export function kindFor(dimension, chart) {
  if (dimension === NONE) return 'stat'
  if (chart === 'table') return 'table'
  return dimension === 'day' || dimension === 'hour' ? 'series' : 'bar'
}

/** The widget spec a choice makes (every field the kind rules need is set here). */
export function buildWidget(schema, choice, widgets = []) {
  const kind = kindFor(choice.dimension, choice.chart_type)
  const m = metricOf(schema, choice.metric)
  const spec = { id: nextWidgetId(widgets, `${choice.metric}_${choice.dimension === NONE ? 'total' : choice.dimension}`), kind, source: 'metrics', metric: choice.metric, dimension: choice.dimension, chart_type: choice.chart_type, title: (m && m.label) || label(choice.metric) }
  if (kind === 'stat') spec.compare = choice.compare || NONE
  spec.size = kind === 'stat' ? { w: 3, h: 2 } : { w: 6, h: 4 }
  return spec
}

// ---- import: pre-check (the server stays the authority) ---------------------------------------------------------------

/** Read an import text and check it against the envelope and the schema. Returns {ok, doc, errors:[readable]}. A failure means
    no request is sent; the server checks again and its messages are shown the same way. */
export function precheckImport(text, schema) {
  let doc
  try { doc = JSON.parse(String(text || '')) } catch (e) { return { ok: false, doc: null, errors: [`That is not valid JSON (${e.message}).`] } }
  const errors = []
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return { ok: false, doc: null, errors: ['The file must hold one dashboard object.'] }
  if (doc.format !== 'cc-dashboard') errors.push('Not a dashboard export: "format" must be "cc-dashboard".')
  if (doc.format_version !== 1) errors.push(`Unsupported format_version ${JSON.stringify(doc.format_version)}; this version reads 1.`)
  for (const k of Object.keys(doc)) if (!ENVELOPE_KEYS.includes(k)) errors.push(`Unknown key "${k}" in the dashboard.`)
  const spec = doc.spec
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.widgets)) { errors.push('The dashboard has no "spec.widgets" list.'); return { ok: false, doc, errors } }
  for (const k of Object.keys(spec)) if (!BODY_KEYS.includes(k)) errors.push(`Unknown key "${k}" in spec.`)
  const metrics = schema && Array.isArray(schema.metrics) ? schema.metrics.map((m) => m.key) : null
  const dims = schema && Array.isArray(schema.dimensions) ? schema.dimensions.map((d) => d.key) : null
  const seen = new Set()
  spec.widgets.forEach((w, i) => {
    const at = `Widget ${i + 1}${w && w.id ? ` (${w.id})` : ''}`
    if (!w || typeof w !== 'object') { errors.push(`${at} is not an object.`); return }
    if (!WIDGET_ID_RE.test(String(w.id || ''))) errors.push(`${at}: id must be 1-48 characters of a-z 0-9 _ -.`)
    else if (seen.has(w.id)) errors.push(`${at}: id is used twice.`)
    seen.add(w.id)
    for (const k of Object.keys(w)) if (!WIDGET_KEYS.includes(k)) errors.push(`${at}: unknown key "${k}".`)
    if (w.metric !== undefined && metrics && !metrics.includes(w.metric)) errors.push(`${at}: unknown metric "${w.metric}".`)
    if (w.dimension !== undefined && dims && w.dimension !== NONE && !dims.includes(w.dimension)) errors.push(`${at}: unknown dimension "${w.dimension}".`)
  })
  return { ok: errors.length === 0, doc, errors }
}

// ---- the curated original changed ---------------------------------------------------------------------------------------

/** Widgets added to, removed from and changed in `mine` relative to `curated` (by id), for the Compare view. */
export function diffWidgets(curated, mine) {
  const a = new Map(((curated && curated.widgets) || []).map((w) => [w.id, w]))
  const b = new Map(((mine && mine.widgets) || []).map((w) => [w.id, w]))
  const added = [...b.keys()].filter((id) => !a.has(id))
  const removed = [...a.keys()].filter((id) => !b.has(id))
  const strip = (w) => { const { pos, size, ...rest } = w; return rest }
  const changed = [...b.keys()].filter((id) => a.has(id) && stableKey(strip(a.get(id))) !== stableKey(strip(b.get(id))))
  return { added, removed, changed }
}

export const showsOriginalChanged = (s) => !!s && !s.readOnly && !!s.curatedKey && s.curatedChanged
