import React, { useCallback, useState } from 'react'
import { fmtTime } from '../../../ds/format'
import Alert from '../Alert'
import Guide from '../Guide'
import SpendScopeNote from '../SpendScopeNote'
import useLoad from '../useLoad'
import { useNow } from '../usePolling'
import Widget from './Widget'
import EditableGrid, { CsvButton } from './EditableGrid'
import { dashboardBody, gridPlacement, layoutBlocks, windowOptions } from '../../../ds/widgets'
import { fetchPageDashboard, fetchSchema, orgPageWorkspace } from '../../../ds/widgetsApi'

const SELECT = 'bg-white/5 border border-white/30 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40'
const Passthrough = ({ children }) => <>{children}</>
const SCOPES = [['workspace', 'Workspace'], ['application', 'Application'], ['agent', 'Agent']]

/* The global filter bar: the time range (buttons, options from schema.windows) and the scope selects the caller offers
   (scopeOptions {workspace|application|agent: [{value,label}]}; a select is drawn only when it has options). One value
   per select; "All" clears it. Props: filter, onChange(filter), windows ([{id,label}]), scopeOptions. */
export function FilterBar({ filter, onChange, windows, scopeOptions }) {
  // the server's windows are {id, label}; a plain id string is tolerated (shown as its own label)
  const wins = (Array.isArray(windows) && windows.length ? windows : windowOptions(null)).map((w) => (typeof w === 'string' ? { id: w, label: windowOptions(null).find((x) => x.id === w)?.label || w } : w))
  return (
    <div className="flex flex-wrap items-center gap-2" data-testid="dash-filter-bar">
      <div role="group" aria-label="Time range" className="inline-flex">
        {wins.map((w) => (
          <button type="button" key={w.id} data-testid={`dash-range-${w.id}`} aria-pressed={filter.range === w.id} onClick={() => onChange({ ...filter, range: w.id })}
            className={`px-2.5 py-1 text-xs font-mono border border-white/20 first:rounded-l last:rounded-r -ml-px first:ml-0 ${filter.range === w.id ? 'bg-cyan-500/20 text-cyan-200 border-cyan-500/40' : 'text-gray-300 hover:bg-white/10'}`}>{w.label || w.id}</button>
        ))}
      </div>
      {SCOPES.map(([key, label]) => {
        const opts = scopeOptions && scopeOptions[key]
        if (!Array.isArray(opts) || !opts.length) return null
        const cur = (filter[key] || [])[0] || ''
        return (
          <label key={key} className="flex items-center gap-1 text-xs font-mono text-gray-400">{label}
            <select className={SELECT} data-testid={`dash-scope-${key}`} value={cur} onChange={(e) => onChange({ ...filter, [key]: e.target.value ? [e.target.value] : [] })}>
              <option value="">All</option>
              {opts.map((o) => <option key={o.value} value={o.value}>{o.label || o.value}</option>)}
            </select>
          </label>
        )
      })}
    </div>
  )
}

/* One grid of widgets: placement only (12 columns, CSS grid; the editor moves to react-grid-layout for drag and resize). Pure
   from its props, so it renders without a server. `overrides` ({widgetId: Component}) replaces one widget by a page's own
   component (for a figure that the query route cannot give, e.g. a workspace budget). */
export function DashboardGrid({ dashboard, widgets, filter, schema, panels, overrides, fetcher, pollMs, onResult, onCsv, edit, testid = 'dash-grid' }) {
  const list = widgets || (dashboardBody(dashboard).widgets || [])
  // Edit mode (the editor passes edit = {onLayout, onRemove}): the same widgets on react-grid-layout, drag + resize + remove.
  if (edit) return <EditableGrid widgets={list} editing onLayout={edit.onLayout} onRemove={edit.onRemove} onCsv={onCsv} filter={filter} schema={schema} panels={panels} overrides={overrides} fetcher={fetcher} pollMs={pollMs} onResult={onResult} testid={testid} />
  const sorted = list.slice().sort((a, b) => ((a.pos && a.pos.y) || 0) - ((b.pos && b.pos.y) || 0) || ((a.pos && a.pos.x) || 0) - ((b.pos && b.pos.x) || 0))
  return (
    <div className="grid grid-cols-1 md:grid-cols-12 gap-3 items-stretch" data-testid={testid}>
      {sorted.map((w) => {
        const Ov = overrides && overrides[w.id]
        return (
          <div key={w.id} className="min-w-0 relative group md:[grid-column:var(--gc)]"
            style={{ '--gc': gridPlacement(w).gridColumn }}>
            {Ov ? <Ov spec={w} filter={filter} /> : <Widget spec={w} filter={filter} schema={schema} panels={panels} fetcher={fetcher} pollMs={pollMs} onResult={onResult} />}
            {onCsv && !Ov && w.kind !== 'panel' ? <CsvButton onClick={() => onCsv(w)} /> : null}
          </div>
        )
      })}
    </div>
  )
}

/* The page body of a dashboard: its regions (a titled, optionally collapsible container with the Classic container's testid) and
   the widgets outside any region, in the order of their rows. Props as DashboardGrid. */
export function DashboardBody({ dashboard, filter, schema, panels, overrides, fetcher, pollMs, onResult, onCsv, edit }) {
  const blocks = layoutBlocks(dashboard)
  const common = { filter, schema, panels, overrides, fetcher, pollMs, onResult, onCsv, edit }
  return (
    <div className="space-y-4" data-testid="dash-body">
      {blocks.map((b, i) => {
        if (!b.region) return <DashboardGrid key={`loose-${i}`} widgets={b.widgets} testid={i === 0 ? 'dash-grid' : `dash-grid-${i}`} {...common} />
        const r = b.region
        const grid = <DashboardGrid widgets={b.widgets} testid={r.testid || `region-${r.id}`} {...common} />
        if (r.collapsible) {
          return (
            <details key={r.id} className="glass-card p-3" data-testid={`${r.testid || r.id}-details`} data-region={r.id} open={!r.collapsed}>
              <summary className="cc-text-body text-gray-200 cursor-pointer">{r.title}</summary>
              <div className="mt-3">{grid}</div>
            </details>
          )
        }
        return (
          <section key={r.id} className="space-y-3" aria-label={r.title} data-region={r.id}>
            {r.title ? <h2 className="text-sm font-bold text-white">{r.title}</h2> : null}
            {r.guide ? <Guide answers={r.guide.answers} watch={r.guide.watch} healthy={false} /> : null}
            {grid}
          </section>
        )
      })}
    </div>
  )
}

/* The footer of a dashboard (body.footer): the as-of time of the newest answer, how long ago it was read, the spend scope note. */
export function DashboardFooter({ items, asOf }) {
  const now = useNow(5000)
  const at = asOf ? Date.parse(asOf) : NaN
  const ago = Number.isFinite(at) ? Math.max(0, Math.round((now - at) / 1000)) : null
  const list = Array.isArray(items) ? items : []
  return (
    <footer className="flex flex-wrap items-center gap-x-4 gap-y-1 cc-text-meta font-mono text-gray-500" data-testid="dash-footer">
      {list.includes('as_of') && asOf ? <span data-testid="dash-as-of">as of {fmtTime(at, { year: true })}</span> : null}
      {list.includes('updated_ago') && ago !== null ? <span data-testid="dash-updated-ago">updated {ago < 5 ? 'just now' : ago < 90 ? `${ago - (ago % 5)} s ago` : `${Math.round(ago / 60)} min ago`}</span> : null}
      {list.includes('spend_scope') ? <SpendScopeNote className="cc-text-meta text-gray-400" /> : null}
    </footer>
  )
}

/* <DashboardView page /> : the page body when the Dashboard view is on. Loads GET /api/dashboards?page= (the workspace default,
   else the curated one) with its body and the schema, draws the global filter bar and the widget regions; every widget reads
   through POST /api/widgets/query with the same filter. A failed dashboard read is an error with Retry, never an empty page.
   Props: page; initialFilter ({range}), or filter + onFilterChange (a page that owns the range, e.g. Control Tower's window);
   hideFilterBar; windowIds (the ranges the page offers); scopeOptions; panels ({name: Component}); overrides; Provider
   (a component that wraps the body with the page's reads: <Provider range filter>); api ({fetchSchema, fetchPageDashboard}, tests);
   fetcher / pollMs (passed to each Widget); toolbar (node of the header bar: the Add widget / Edit / Export buttons of the editor
   go here); bare (no header bar, footer or guide: the widgets only, e.g. inside Control Tower's page). */
export default function DashboardView({ page, initialFilter, filter: controlled, onFilterChange, hideFilterBar, windowIds, scopeOptions, panels, overrides, Provider, api, fetcher, pollMs, toolbar, bare }) {
  const A = { fetchSchema, fetchPageDashboard, ...(api || {}) }
  const [own, setOwn] = useState(() => ({ ...(initialFilter || {}) }))
  const filter = controlled || own
  const setFilter = onFilterChange || setOwn
  const [asOf, setAsOf] = useState('')
  const onResult = useCallback((r) => { if (r && r.asOf) setAsOf((c) => (!c || r.asOf > c ? r.asOf : c)) }, [])
  const [dq, reload] = useLoad(() => A.fetchPageDashboard(page), [page])
  const [schemaQ] = useLoad(() => A.fetchSchema(), [])
  const retry = <button type="button" className="px-2 py-1 rounded border border-white/30 text-xs font-mono text-gray-100 hover:bg-white/10" data-testid="dash-retry" onClick={reload}>Retry</button>
  if (dq.error) {
    return (
      <div data-testid="dashboard-view" data-page={page} data-state="error" className="space-y-3">
        {toolbar}
        <Alert tone="error" title="Could not load the dashboard" testid="dash-error" action={retry}>{dq.error}. Switch to Standard to use the page as before.</Alert>
      </div>
    )
  }
  if (!dq.data) return <div data-testid="dashboard-view" data-page={page} data-state="loading" aria-busy="true" className="text-gray-500 font-mono text-sm">{toolbar}Loading dashboard…</div>
  const dashboard = dq.data.dashboard
  const body = dashboardBody(dashboard)
  const schema = schemaQ.data || null
  const wins = windowOptions(schema, windowIds)
  const range = wins.some((w) => w.id === filter.range) ? filter.range : (wins.find((w) => w.id === body.default_window) || wins[0] || { id: filter.range }).id
  const eff = range === filter.range ? filter : { ...filter, range }
  const Wrap = Provider || Passthrough
  // Shared mode, an organization-level page: the widget routes are per workspace, so the figures are that workspace's, not the organization's.
  const orgWs = orgPageWorkspace()
  const orgNote = orgWs ? <Alert tone="warn" testid="dash-org-scope-note">The widgets of this organization-level page read one workspace ({orgWs.name}), not the whole organization. The organization totals are in the Classic view.</Alert> : null
  const shown = (
    <Wrap range={eff.range} filter={eff}>
      <DashboardBody dashboard={dashboard} filter={eff} schema={schema} panels={panels} overrides={overrides} fetcher={fetcher} pollMs={pollMs} onResult={onResult} />
    </Wrap>
  )
  if (bare) return <div data-testid="dashboard-view" data-page={page} data-state="ok" data-dashboard={dashboard.id} className="space-y-2">{orgNote}{shown}</div>
  return (
    <div data-testid="dashboard-view" data-page={page} data-state="ok" data-dashboard={dashboard.id} className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2" data-testid="dash-header">
        {hideFilterBar ? <span /> : <FilterBar filter={eff} onChange={setFilter} windows={wins} scopeOptions={scopeOptions} />}
        <div className="flex flex-wrap items-center gap-2 text-xs font-mono text-gray-400">
          <label className="flex items-center gap-1">Dashboard
            <select className={SELECT} disabled aria-label="Dashboard" data-testid="dash-name" value={dashboard.id} onChange={() => {}}>
              <option value={dashboard.id}>{dashboard.name || 'Dashboard'}</option>
            </select>
          </label>
          {dashboard.read_only ? <span className="px-1.5 py-0.5 rounded border border-white/20" data-testid="dash-readonly">curated, read-only</span> : null}
          <span data-testid="dash-toolbar" className="flex items-center gap-2">{toolbar}</span>
        </div>
      </div>
      {schemaQ.error ? <Alert tone="warn" testid="dash-schema-warn">Labels and units could not be loaded ({schemaQ.error}); figures are shown without them.</Alert> : null}
      {orgNote}
      {body.guide ? <Guide answers={body.guide.answers} watch={body.guide.watch} healthy action={undefined} /> : null}
      {shown}
      <DashboardFooter items={body.footer} asOf={asOf} />
    </div>
  )
}
