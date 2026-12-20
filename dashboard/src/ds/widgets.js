// Pure helpers of the widget renderer. No React, no network: everything here is testable with plain values.
// A widget spec is the JSON of the design (section 10.1); Rust validates and owns it, this file only reads it.

/** The categorical palette of the product (same values as SERIES in pages/account/Cost.jsx; a test keeps them equal). */
export const SERIES = ['#22d3ee', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#60a5fa', '#fb923c', '#a3e635', '#94a3b8']

export const WIDGET_KINDS = ['stat', 'series', 'bar', 'table', 'panel']
/** Fallback range buttons, used only when the schema carries no `windows` list. */
export const FALLBACK_WINDOWS = [{ id: '24h', label: '24h' }, { id: '7d', label: '7 days' }, { id: '30d', label: '30 days' }]
export const DEFAULT_POLL_MS = 60 * 1000
export const GRID_COLUMNS = 12

/** Stable text of a value with sorted object keys: the cache / effect key of a spec or filter. */
export function stableKey(v) {
  if (Array.isArray(v)) return `[${v.map(stableKey).join(',')}]`
  if (v && typeof v === 'object') return `{${Object.keys(v).sort().map(k => `${JSON.stringify(k)}:${stableKey(v[k])}`).join(',')}}`
  return JSON.stringify(v === undefined ? null : v)
}

/** Position and size of a widget as CSS grid lines (placement only). Bounds are clamped; Rust owns the real bounds. */
export function gridPlacement(spec) {
  const pos = (spec && spec.pos) || {}
  const size = (spec && spec.size) || {}
  const w = Math.min(GRID_COLUMNS, Math.max(1, Number(size.w) || 3))
  const h = Math.max(1, Number(size.h) || 2)
  const x = Math.min(GRID_COLUMNS - w, Math.max(0, Number(pos.x) || 0))
  const y = Math.max(0, Number(pos.y) || 0)
  return { gridColumn: `${x + 1} / span ${w}`, gridRow: `${y + 1} / span ${h}` }
}

/** Widgets in reading order (row, then column), so a narrow screen stacks them the way the grid reads. */
export function sortedWidgets(widgets) {
  const list = Array.isArray(widgets) ? widgets.slice() : []
  return list.sort((a, b) => ((a.pos && a.pos.y) || 0) - ((b.pos && b.pos.y) || 0) || ((a.pos && a.pos.x) || 0) - ((b.pos && b.pos.x) || 0))
}

/** The body of a dashboard (widgets, regions, filter_bar, footer, default_window, fixed_panels): `d.spec` of the API answer, else d. */
export function dashboardBody(d) {
  if (!d) return {}
  return d.spec && typeof d.spec === 'object' ? d.spec : d
}

/** The widget array of a dashboard, wherever the API puts it (`spec.widgets` or `widgets`). */
export function dashboardWidgets(d) {
  const b = dashboardBody(d)
  return Array.isArray(b.widgets) ? b.widgets : []
}

/** Regions of the dashboard body, in order. */
export function dashboardRegions(d) {
  const b = dashboardBody(d)
  return Array.isArray(b.regions) ? b.regions : []
}

/** The page layout as blocks [{region|null, widgets}]: region-less widgets in the order of their rows (consecutive ones share a grid),
    each region (its widgets together, Classic puts them in one container) after the widget its `anchor` names (null = first, absent = last). */
export function layoutBlocks(d) {
  const b = dashboardBody(d)
  const regs = dashboardRegions(d)
  const known = new Set(regs.map(r => r.id))
  const widgets = dashboardWidgets(d)
  const loose = sortedWidgets(widgets.filter(x => !x.region || !known.has(x.region)))
  const regionBlock = (r) => ({ region: r, widgets: sortedWidgets(widgets.filter(w => w.region === r.id)) })
  const placed = new Set()
  const out = []
  const push = (blk) => {
    const last = out[out.length - 1]
    if (!blk.region && last && !last.region) last.widgets.push(...blk.widgets)
    else out.push({ region: blk.region, widgets: blk.widgets.slice() })
  }
  const after = (anchor) => {
    for (const r of regs) {
      // region.anchor: null = before every loose widget, an id = right after that widget, absent = last (the pass below)
      if (placed.has(r.id) || r.anchor === undefined || r.anchor !== anchor) continue
      const blk = regionBlock(r)
      if (blk.widgets.length) push(blk)
      placed.add(r.id)
    }
  }
  after(null)
  for (const w of loose) { push({ region: null, widgets: [w] }); after(w.id) }
  for (const r of regs) if (!placed.has(r.id)) { const blk = regionBlock(r); if (blk.widgets.length) push(blk) }
  return out
}

const idOf = (d) => String((d && (d.id || d.dashboard_id)) || '')

/** List answer of GET /api/dashboards?page= as an array: `{dashboards:[...]}`, `{items:[...]}` or a bare array. */
export function dashboardList(body) {
  if (Array.isArray(body)) return body
  if (body && Array.isArray(body.dashboards)) return body.dashboards
  if (body && Array.isArray(body.items)) return body.items
  return []
}

/** Which dashboard of an array a page shows: the workspace's default row, else the curated one, else the first. */
export function pickDashboard(list) {
  const all = Array.isArray(list) ? list : []
  return all.find(d => d && d.is_default && !d.read_only) || all.find(d => d && (d.read_only || idOf(d).startsWith('curated:'))) || all[0] || null
}

/** The id of the dashboard a page shows, from the answer of GET /api/dashboards?page=: its `default`, else the pick of its list. */
export function defaultDashboardId(body) {
  if (body && !Array.isArray(body) && body.default) return String(body.default)
  const p = pickDashboard(dashboardList(body))
  return p ? idOf(p) : ''
}

export const WINDOW_LABELS = { '24h': '24h', '7d': '7 days', '30d': '30 days', '90d': '90 days', period: 'This month' }
/** Range buttons from the schema's `windows` (strings), limited to `only` when given; the fallback list without a schema. */
export function windowOptions(schema, only) {
  // schema.windows is [{id, label}] (plain id strings are tolerated); the server's label is shown, the id is what is sent.
  const raw = schema && Array.isArray(schema.windows) && schema.windows.length ? schema.windows : FALLBACK_WINDOWS
  const list = raw.map(w => (typeof w === 'string' ? { id: w, label: WINDOW_LABELS[w] || w } : { id: w.id, label: w.label || WINDOW_LABELS[w.id] || w.id }))
  return list.filter(w => w && w.id && (!only || only.includes(w.id)))
}

/** The global filter as the query route expects it ({window, workspace[], application[], agent[]}): only non-empty scope lists are sent. */
export function queryFilter(filter) {
  const f = filter || {}
  const out = { window: f.range || f.window || '7d' }
  for (const k of ['workspace', 'application', 'agent']) if (Array.isArray(f[k]) && f[k].length) out[k] = f[k].slice()
  return out
}

/** The body of POST /api/widgets/query: {spec, filter, page?}. */
export function queryBody(spec, filter, page) {
  return page ? { spec, filter: queryFilter(filter), page } : { spec, filter: queryFilter(filter) }
}

/** Turn any answer into {rows, asOf, error, empty, window, metric, previous, subs, trend, ignoredFilters}. A failed or malformed answer
    is an error, never an empty result; `empty` is the server's own "the query ran and found nothing". */
export function normalizeResult(payload) {
  if (!payload || typeof payload !== 'object') return { rows: [], asOf: null, empty: false, error: { code: 'bad_response', message: 'The server sent no readable answer.' } }
  const e = payload.error
  if (e) {
    const error = typeof e === 'string' ? { code: e, message: String(payload.message || e) } : { code: String(e.code || 'error'), message: String(e.message || e.code || 'The query failed.') }
    return { rows: [], asOf: payload.as_of || null, empty: false, error }
  }
  if (!Array.isArray(payload.rows)) return { rows: [], asOf: payload.as_of || null, empty: false, error: { code: 'bad_response', message: 'The answer had no rows list.' } }
  return {
    rows: payload.rows, asOf: payload.as_of || null, error: null, empty: payload.empty === true,
    window: payload.window || null, metric: payload.metric || null, previous: Array.isArray(payload.previous) ? payload.previous : null,
    subs: payload.subs && typeof payload.subs === 'object' ? payload.subs : null, trend: Array.isArray(payload.trend) ? payload.trend : null,
    ignoredFilters: Array.isArray(payload.ignored_filters) ? payload.ignored_filters : [],
    columns: Array.isArray(payload.columns) ? payload.columns : null,
  }
}

/** A genuinely empty result: no rows, or (for a stat) a first row without a value. Zero is a value, not empty. */
export function isEmptyResult(kind, rows) {
  if (!Array.isArray(rows) || rows.length === 0) return true
  if (kind === 'stat') return rows[0] == null || rows[0].value === null || rows[0].value === undefined
  return false
}

/** Display state of a widget from its query state {loading, data, error}: 'error' | 'loading' | 'empty' | 'ok' (never blank). */
export function widgetState(spec, q) {
  if (!q) return 'loading'
  const r = q.data
  if (r && r.error) return 'error'
  if (!r) return q.error ? 'error' : 'loading'
  return r.empty || isEmptyResult(spec && spec.kind, r.rows) ? 'empty' : 'ok'
}

/** The words of an error state: the reason from the server or the failed read. */
export function errorReason(q) {
  if (!q) return 'No answer.'
  if (q.data && q.data.error) return `${q.data.error.message}${q.data.error.code && q.data.error.code !== 'error' ? ` (${q.data.error.code})` : ''}`
  return q.error || 'The read failed.'
}

const nf = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 })
const nf1 = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 })
const usd2 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const cf = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })

/** Format a figure by value kind (`number` | `ratio` | `usd` | `ms`). Rust names the kind; this only writes it out. */
export function formatValue(v, kind = 'number') {
  if (v === null || v === undefined || (typeof v === 'number' && !Number.isFinite(v))) return 'n/a'
  if (typeof v !== 'number') return String(v)
  if (kind === 'usd' && v > 0 && v < 0.01) return '<$0.01'
  if (kind === 'usd') return `$${v >= 100 ? cf.format(v) : usd2.format(v)}`
  if (kind === 'ratio') return `${nf1.format(v * 100)}%`
  if (kind === 'ms') return `${cf.format(v)} ms`
  return Math.abs(v) >= 1000 ? cf.format(v) : nf.format(v)
}

/** The value kind of a spec's metric from the schema (`{metrics:[{key, kind}]}`), else the row's own `kind`/`unit`. */
export function valueKind(spec, schema, row) {
  const m = schema && Array.isArray(schema.metrics) ? schema.metrics.find(x => x.key === (spec && spec.metric)) : null
  return (m && (m.kind || m.value_kind)) || (row && (row.kind || row.unit)) || 'number'
}

/** The parts a stat tile draws, from a normalized answer: the first row's value, the previous window's, the trend values and the
    `subs` (the extra metrics shown under the number; a null value is "nothing recorded", never 0). */
export function statView(spec, result, schema) {
  const row = (result && result.rows && result.rows[0]) || {}
  const kind = (result && result.metric && result.metric.value_kind) || valueKind(spec, schema, row)
  const prevRow = result && result.previous && result.previous[0]
  const trend = result && result.trend ? result.trend.map(r => r.value).filter(v => typeof v === 'number') : null
  const subs = Object.entries((result && result.subs) || {}).map(([key, s]) => ({ key, label: s.label || key, value: s.value, kind: s.value_kind || 'number', unit: s.unit, previous: s.previous, share: s.share_of_value }))
  return { value: row.value, kind, unit: result && result.metric ? result.metric.unit : undefined, previous: prevRow ? prevRow.value : undefined, trend, subs, label: result && result.metric ? result.metric.label : '', tooltip: result && result.metric ? result.metric.tooltip : '' }
}

/** The words for a window span, from the answer's `window` {since, until}: "24 hours", "7 days", "30 days", else "window". */
export function windowWords(win) {
  const a = win && Date.parse(win.since), b = win && Date.parse(win.until)
  if (!Number.isFinite(a) || !Number.isFinite(b) || b <= a) return 'window'
  const h = Math.round((b - a) / 3600000)
  if (h === 24) return '24 hours'
  if (h % 24 === 0 && h >= 48) return `${h / 24} days`
  return 'window'
}

/** One sub-line row of a stat tile: its label, its figure in the metric's kind ("no data" for null, never 0), the share of the tile's
    number when the answer carries it ("2 (67%)", Classic's "2 failed (67%)"), and a note against the previous window when it carries
    that ("+1 vs the previous 7 days", the wording of Control Tower's Delta). */
export function subRow(s, win, unit) {
  const none = s.value === null || s.value === undefined
  const share = !none && typeof s.share === 'number' && s.share <= 1 && (unit === undefined || s.unit === unit) ? ` (${nf1.format(s.share * 100)}%)` : ''
  let note
  if (!none && typeof s.value === 'number' && typeof s.previous === 'number') {
    const d = s.value - s.previous
    const span = windowWords(win)
    const rel = span === 'window' ? 'the previous window' : `the previous ${span}`
    note = d === 0 ? `same as ${rel}` : `${d > 0 ? '+' : '\u2212'}${formatValue(Math.abs(d), s.kind)} vs ${rel}`
  }
  const row = { label: s.label, value: none ? 'no data' : `${formatValue(s.value, s.kind)}${share}` }
  return note ? { ...row, note } : row
}

/** "+4% vs previous" line for compare=previous_window. '' when the row has no previous figure. */
export function compareLine(row, kind) {
  if (!row || row.previous === undefined || row.previous === null || typeof row.value !== 'number') return ''
  const d = row.value - row.previous
  const pct = row.previous === 0 ? null : (d / Math.abs(row.previous)) * 100
  const sign = d > 0 ? '+' : d < 0 ? '-' : ''
  return pct === null ? `${sign}${formatValue(Math.abs(d), kind)} vs previous` : `${sign}${nf1.format(Math.abs(pct))}% vs previous (${formatValue(row.previous, kind)})`
}

/** Pivot rows [{t|label|x, series?, value}] into [{x, <series>: value}] plus the series names (for recharts). */
export function pivotRows(rows) {
  const names = []
  const byX = new Map()
  for (const r of Array.isArray(rows) ? rows : []) {
    const x = r.key ?? r.t ?? r.label ?? r.x
    const s = r.series === undefined || r.series === null ? 'value' : String(r.series)
    if (!names.includes(s)) names.push(s)
    if (!byX.has(x)) byX.set(x, { x })
    byX.get(x)[s] = r.value
  }
  return { data: Array.from(byX.values()), names }
}

/** Columns of a table widget: the spec's `options.columns`, else the answer's `columns`, else the keys of the first row. */
export function tableColumns(spec, result) {
  const norm = c => (typeof c === 'string' ? { key: c, label: c.replace(/_/g, ' ') } : { key: c.key, label: c.label || String(c.key).replace(/_/g, ' ') })
  const given = (spec && spec.options && spec.options.columns) || (result && result.columns)
  if (Array.isArray(given) && given.length) return given.map(norm)
  const first = result && result.rows && result.rows[0]
  return first && typeof first === 'object' ? Object.keys(first).filter(k => k !== 'id').map(norm) : []
}

// ---- Classic | Dashboard view choice -------------------------------------------------------------------------------

export const VIEWS = ['dashboard', 'classic']
export const viewStorageKey = (page) => `cc.view.${page}`

/** The view a page opens in: a remembered valid choice, else the flag's default (flag on = dashboard, off = classic). */
export function resolveView(stored, flagOn) {
  return VIEWS.includes(stored) ? stored : (flagOn ? 'dashboard' : 'classic')
}

const store = () => (typeof localStorage !== 'undefined' ? localStorage : null)

export function readView(page, flagOn, storage = store()) {
  let stored = null
  try { stored = storage ? storage.getItem(viewStorageKey(page)) : null } catch { stored = null }
  return resolveView(stored, flagOn)
}

export function writeView(page, view, storage = store()) {
  if (!VIEWS.includes(view)) return false
  try { if (storage) storage.setItem(viewStorageKey(page), view); return !!storage } catch { return false }
}
