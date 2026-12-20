import { useMemo, useState } from 'react'
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom'
import { tableView } from '../../ds/table'
import { tableCsv } from '../../ds/tableExport'
import { currentWorkspace } from '../../api'
import { useStore } from '../../store'
import EmptyState from './EmptyState'
import Alert from './Alert'

const INPUT = 'bg-white/5 border border-white/30 rounded px-2 py-1 text-xs text-gray-200 placeholder:text-gray-400 focus:outline-none focus:border-cyan-500/40'
const NO_ROWS = []

const defaultFiltersOf = filters => Object.fromEntries((filters || []).map(f => [f.key, f.default ?? '']))

// A client-side table (spec 8) over at most 1,000 rows: search, filters, sortable columns and pages, all through the
// pure tableView(). columns: [{key, label, sortable, render(row), align}]; filters: [{key, label, options:
// [{value, label}], default}]; empty: EmptyState props shown when there are no rows at all.
// Inside a Router the view state (q, page, filters, sort per table prefix) lives in the URL, so it survives reload and
// can be shared; outside one (tests, embedded use) it lives in plain component state. Both feed the same core.
export default function DataTable(props) {
  return useInRouterContext() ? <RoutedTable {...props} /> : <PlainTable {...props} />
}

function tablePrefix({ testid, rowKey = 'id' }) {
  return `table.${testid || rowKey}.`
}

function useStableDefaults(filters, defaultSort, columns) {
  const filterSig = JSON.stringify(defaultFiltersOf(filters))
  const sortableSig = columns.filter(c => c.sortable).map(c => c.key).join('\u0001')
  const defaults = useMemo(() => JSON.parse(filterSig), [filterSig])
  const defSort = useMemo(() => defaultSort || null, [defaultSort?.key, defaultSort?.dir]) // eslint-disable-line react-hooks/exhaustive-deps
  return { defaults, defSort, sortableSig }
}

function RoutedTable(props) {
  const { columns, filters, defaultSort } = props
  const location = useLocation()
  const navigate = useNavigate()
  const prefix = tablePrefix(props)
  const { defaults, defSort, sortableSig } = useStableDefaults(filters, defaultSort, columns)
  const { search, pathname, hash } = location
  const state = useMemo(() => {
    const params = new URLSearchParams(search)
    let filterValues = defaults
    try {
      const parsed = JSON.parse(params.get(prefix + 'filters'))
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) filterValues = parsed
    } catch { /* malformed link: defaults */ }
    const sortParam = params.get(prefix + 'sort')
    const key = sortParam ? sortParam.split(':')[0] : ''
    const sort = key && sortableSig.split('\u0001').includes(key)
      ? { key, dir: sortParam.endsWith(':desc') ? 'desc' : 'asc' }
      : defSort
    return { query: params.get(prefix + 'q') || '', page: Number(params.get(prefix + 'page')) || 1, filterValues, sort }
  }, [search, prefix, defaults, defSort, sortableSig])
  const update = changes => {
    const next = new URLSearchParams(search)
    for (const [key, value] of Object.entries(changes)) {
      if (value == null || value === '') next.delete(prefix + key)
      else next.set(prefix + key, String(value))
    }
    navigate({ pathname, search: next.toString() ? '?' + next : '', hash }, { replace: true })
  }
  const handlers = {
    setQuery: q => update({ q, page: 1 }),
    setFilters: next => update({ filters: JSON.stringify(next), page: 1 }),
    setSort: sort => update({ sort: `${sort.key}:${sort.dir}`, page: 1 }),
    setPage: page => update({ page }),
  }
  const router = { pathname, search, hash, replace: to => navigate(to, { replace: true }) }
  return <TableCore {...props} prefix={prefix} state={state} handlers={handlers} router={router} />
}

function PlainTable(props) {
  const { columns, filters, defaultSort } = props
  const prefix = tablePrefix(props)
  const { defaults, defSort } = useStableDefaults(filters, defaultSort, columns)
  const [query, setQuery] = useState('')
  const [filterValues, setFilterValues] = useState(defaults)
  const [sort, setSort] = useState(defSort)
  const [page, setPage] = useState(1)
  const state = { query, filterValues, sort, page }
  const handlers = {
    setQuery: q => { setQuery(q); setPage(1) },
    setFilters: next => { setFilterValues(next); setPage(1) },
    setSort: next => { setSort(next); setPage(1) },
    setPage,
  }
  return <TableCore {...props} prefix={prefix} state={state} handlers={handlers} router={null} />
}

function TableCore({ columns, rows, rowKey = 'id', search, filters, pageSize = 25,
  onRowClick, empty, loading, error, testid, actions, prefix, state, handlers, router, roomy = false }) {
  const { query, filterValues, sort, page } = state
  const [exportNote, setExportNote] = useState('')
  const user = useStore(s => s.user)
  const [viewName, setViewName] = useState('')
  const [, refreshViews] = useState(0)
  const savedKey = `cc.tableViews.v1:${encodeURIComponent(user?.sub || user?.username || 'local')}:${encodeURIComponent(currentWorkspace() || 'local')}:${router?.pathname || ''}:${prefix}`
  let savedViews = []
  try { savedViews = JSON.parse(localStorage.getItem(savedKey) || '[]'); if (!Array.isArray(savedViews)) savedViews = [] } catch { /* private browsing */ }
  const storeViews = list => {
    try { localStorage.setItem(savedKey, JSON.stringify(list)); refreshViews(n => n + 1) }
    catch { setExportNote('Could not save this view on this browser.') }
  }
  const all = Array.isArray(rows) ? rows : NO_ROWS
  const fields = search && search.fields
  const view = useMemo(() => tableView(all, { query, fields, filters: filterValues, sort, page, pageSize }),
    [all, query, fields, filterValues, sort, page, pageSize])
  const keyOf = (r, i) => (typeof rowKey === 'function' ? rowKey(r) : r[rowKey]) ?? i
  const toggleSort = key => handlers.setSort({ key, dir: sort?.key === key && sort.dir === 'asc' ? 'desc' : 'asc' })
  const first = view.total ? (view.page - 1) * pageSize + 1 : 0
  const last = Math.min(view.total, view.page * pageSize)
  return (
    <div className={`space-y-2${roomy ? ' cc-dt' : ''}`} data-testid={testid}>
      {(search || (filters && filters.length) || actions) && (
        <div className="dt-toolbar flex flex-wrap items-center gap-2">
          {search && (
            <input aria-label={search.placeholder || 'Search'} className={`${INPUT} w-64`} placeholder={search.placeholder || 'Search…'}
              value={query} onChange={e => handlers.setQuery(e.target.value)} />
          )}
          {(filters || []).map(f => (
            <label key={f.key} className="flex items-center gap-1 cc-text-meta text-gray-400 font-mono">
              <span>{f.label}:</span>
              <select aria-label={f.label} className={INPUT} value={filterValues[f.key] || ''}
                onChange={e => handlers.setFilters({ ...filterValues, [f.key]: e.target.value })}>
                <option value="">All</option>
                {f.options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
              </select>
            </label>
          ))}
          {actions && <span className="ml-auto flex gap-2">{actions}</span>}
        </div>
      )}
      <div className="dt-quiet flex flex-wrap gap-3 cc-text-meta text-gray-400">
        <span>Search and sort cover {Math.min(all.length, 1000)} loaded records{all.length > 1000 ? ` of ${all.length}; this table is truncated` : ' only; additional server records may exist'}.</span>
        <button type="button" disabled={loading || !!error || !view.total} onClick={() => {
          const blob = new Blob([tableCsv(columns, view.rows)], { type: 'text/csv;charset=utf-8' })
          const url = URL.createObjectURL(blob); const a = document.createElement('a')
          a.href = url; a.download = `${testid || 'table'}-page.csv`; a.click(); URL.revokeObjectURL(url)
          setExportNote(`Exported ${view.rows.length} records from this page only.`)
        }}>Export this page (CSV)</button>
        {router ? <button type="button" onClick={() => globalThis.navigator?.clipboard?.writeText(window.location.href)
          .then(() => setExportNote('Investigation link copied. It contains filters; share only with authorized colleagues.'))
          .catch(() => setExportNote('Could not copy. Copy the address bar to share this view.'))}>Copy view link</button> : null}
        {exportNote ? <span role="status">{exportNote}</span> : null}
      </div>
      {router ? <details className="dt-saved cc-text-meta text-gray-300"><summary>Personal saved views</summary>
        <p>Saved on this browser for this account and workspace. Filters may contain sensitive search terms. Share a view using Copy view link.</p>
        <label>View name <input maxLength={60} value={viewName} onChange={e => setViewName(e.target.value)} className={INPUT} /></label>
        <button type="button" disabled={!viewName.trim()} onClick={() => {
          const entry = { name: viewName.trim(), search: router.search }
          storeViews([...savedViews.filter(v => v.name !== entry.name), entry].slice(-20)); setViewName('')
        }}>Save personal view</button>
        <ul>{savedViews.map(v => <li key={v.name} className="flex gap-3">
          <button type="button" onClick={() => router.replace({ pathname: router.pathname, search: v.search, hash: router.hash })}>{v.name}</button>
          <button type="button" aria-label={`Delete view ${v.name}`} onClick={() => storeViews(savedViews.filter(x => x.name !== v.name))}>Delete</button>
        </li>)}</ul>
      </details> : null}
      {error && <Alert>{error}</Alert>}
      {!error && !loading && all.length === 0 && empty ? <EmptyState {...empty} /> : (
        <div className="dt-wrap rounded-lg border border-white/5 overflow-x-auto">
          <table className="enterprise-table w-full text-xs">
            <thead>
              <tr>
                {columns.map(c => (
                  <th key={c.key} className={c.align === 'right' ? 'text-right' : ''}
                    aria-sort={sort && sort.key === c.key ? (sort.dir === 'asc' ? 'ascending' : 'descending') : undefined}>
                    {c.sortable
                      ? <button type="button" onClick={() => toggleSort(c.key)} className="uppercase tracking-[0.1em] hover:text-gray-300">
                          {c.label}{sort && sort.key === c.key ? (sort.dir === 'asc' ? ' ▲' : ' ▼') : ''}
                        </button>
                      : c.label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {loading && all.length === 0 && [0, 1, 2].map(i => (
                <tr key={`sk-${i}`}>{columns.map(c => <td key={c.key}><div className="skeleton h-3 w-20" /></td>)}</tr>
              ))}
              {!loading && view.rows.length === 0 && (
                <tr><td colSpan={columns.length} className="text-gray-400 py-3">No matching rows.</td></tr>
              )}
              {view.rows.map((r, i) => (
                <tr key={keyOf(r, i)} onClick={onRowClick ? () => onRowClick(r) : undefined}
                  tabIndex={onRowClick ? 0 : undefined}
                  onKeyDown={onRowClick ? e => { if (e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); onRowClick(r) } } : undefined}
                  className={onRowClick ? 'cursor-pointer hover:bg-white/[0.03] focus:outline-none focus:bg-white/[0.05]' : ''}>
                  {columns.map(c => (
                    <td key={c.key} className={c.align === 'right' ? 'text-right tabular-nums' : ''}>
                      {c.render ? c.render(r) : (r[c.key] ?? '—')}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {view.total > 0 && (
        <div className="flex items-center justify-between cc-text-meta text-gray-400 font-mono">
          <span data-testid="table-count">{first}-{last} of {view.total}</span>
          {view.pages > 1 && (
            <span className="flex items-center gap-2">
              <button type="button" aria-label="Previous page" disabled={view.page <= 1} onClick={() => handlers.setPage(view.page - 1)} className="disabled:opacity-30 hover:text-gray-300">‹</button>
              <span>{view.page} / {view.pages}</span>
              <button type="button" aria-label="Next page" disabled={view.page >= view.pages} onClick={() => handlers.setPage(view.page + 1)} className="disabled:opacity-30 hover:text-gray-300">›</button>
            </span>
          )}
        </div>
      )}
    </div>
  )
}
