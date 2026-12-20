import { useCallback, useMemo } from 'react'
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom'
import MultiSelect from './MultiSelect'
import { DIMENSIONS, idsFromSearch, moreText, rowEntries, rowOptions, scopeEntries, scopeOptions, scopeTitle, searchWithIds } from '../../ds/scopeFilter'

const CHIP = {
  workspace: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  department: 'border-violet-400/40 bg-violet-400/10 text-violet-300',
}

function ChipList({ entries, dimension }) {
  if (!entries.all.length) return <span className="text-gray-500 cc-text-meta" data-testid={`${dimension}-none`}>None</span>
  return (
    <span className="inline-flex flex-wrap items-center gap-1" title={scopeTitle(entries)} data-testid={`${dimension}-chips`}>
      {entries.shown.map(e => (
        <span key={e.id} className={`inline-flex items-center px-2 py-0.5 rounded-full border cc-text-meta whitespace-nowrap max-w-[10rem] truncate ${CHIP[dimension]}`}>{e.name}</span>
      ))}
      {entries.more ? (
        <span className="inline-flex items-center px-2 py-0.5 rounded-full border border-white/10 bg-white/5 cc-text-meta text-gray-300" aria-label={`and ${entries.more} more: ${entries.all.slice(entries.shown.length).map(e => e.name).join(', ')}`}>{moreText(entries.more)}</span>
      ) : null}
    </span>
  )
}

/** The workspaces or departments of one row: the first two as chips and "+N" for the rest (the server counted them),
 *  every name in the title. A row with none says so in words, never a blank cell. */
export function ScopeChips({ levels, kind, id, dimension }) {
  if (!levels) return <span className="text-gray-600">—</span>
  return <ChipList entries={scopeEntries(levels, kind, id, dimension)} dimension={dimension} />
}

/** The same chips for a row of a list API that carries its own `scope` (the org Agents, Tools, Reconciliation, CapMesh and
 *  audit lists). A row with none says so in words. */
export function RowChips({ scope, dimension }) {
  if (!scope) return <span className="text-gray-600">—</span>
  return <ChipList entries={rowEntries(scope, dimension)} dimension={dimension} />
}

/** The chosen workspace, department and owner ids, kept in the URL (`ws`, `dept`, `owner`) so a reload or a shared link keeps
 *  them. Outside a Router (tests) they are plain state-free defaults: nothing chosen. */
export function useScopeFilter() {
  const routed = useInRouterContext()
  return routed ? useRoutedFilter() : { filter: { workspaces: [], departments: [], owners: [] }, set: () => {}, clear: () => {} } // eslint-disable-line react-hooks/rules-of-hooks
}

function useRoutedFilter() {
  const { search, pathname, hash } = useLocation()
  const navigate = useNavigate()
  const workspaces = useMemo(() => idsFromSearch(search, 'workspace'), [search])
  const departments = useMemo(() => idsFromSearch(search, 'department'), [search])
  const owners = useMemo(() => idsFromSearch(search, 'owner'), [search])
  const set = useCallback((dimension, ids) => {
    const next = searchWithIds(search, dimension, ids)
    // a changed filter starts the table back on its first page
    const params = new URLSearchParams(next)
    for (const k of [...params.keys()]) if (k.endsWith('.page')) params.delete(k)
    navigate({ pathname, search: params.toString() ? `?${params}` : '', hash }, { replace: true })
  }, [search, pathname, hash, navigate])
  const clear = useCallback(() => { set('workspace', []); }, [set])
  return { filter: { workspaces, departments, owners }, set, clear }
}

/** The Workspace and Department multi-select filters. Options come from the server (what the viewer may see); a
 *  department filter is not offered when the install has no departments. */
export default function ScopeFilters({ levels, loading, error, filter, onChange }) {
  const wsOptions = scopeOptions(levels, 'workspace')
  const depOptions = scopeOptions(levels, 'department')
  const hasDepartments = depOptions.length > 1
  return (
    <div className="flex flex-wrap items-center gap-2" data-testid="scope-filters" role="group" aria-label="Filter by workspace and department">
      <MultiSelect label={DIMENSIONS.workspace.label} testid="filter-workspace" options={wsOptions} selected={filter.workspaces}
        onChange={ids => onChange('workspace', ids)} loading={loading} error={error ? 'Workspaces could not be loaded.' : ''} emptyText="No workspaces" />
      {hasDepartments || filter.departments.length ? (
        <MultiSelect label={DIMENSIONS.department.label} testid="filter-department" options={depOptions} selected={filter.departments}
          onChange={ids => onChange('department', ids)} loading={loading} error={error ? 'Departments could not be loaded.' : ''} emptyText="No departments" />
      ) : null}
      {error ? <span className="text-xs text-amber-300" role="alert" data-testid="scope-filters-error">Workspace and department details are unavailable. {error}</span> : null}
    </div>
  )
}

/** The filter bar of a list whose rows carry their own scope (`options` is the list API's `{workspaces, departments,
 *  owners}`). `dimensions` names the dropdowns offered, in order; each takes its options from the server. Beyond the first,
 *  a dimension with nothing to choose from is not offered unless a value of it is already chosen (a link that carries it). */
export function RowScopeFilters({ options, loading = false, error = '', filter, onChange, dimensions = ['workspace', 'department', 'owner'], noun = 'rows' }) {
  return (
    <div className="flex flex-wrap items-center gap-2" data-testid="row-scope-filters" role="group" aria-label={`Filter ${noun} by ${dimensions.join(', ')}`}>
      {dimensions.map((dim, i) => {
        const d = DIMENSIONS[dim]
        const opts = rowOptions(options, dim)
        const chosen = filter[d.list] || []
        if (i > 0 && opts.length <= 1 && !chosen.length && !loading) return null
        return (
          <MultiSelect key={dim} label={d.label} testid={`filter-${dim}`} options={opts} selected={chosen}
            onChange={ids => onChange(dim, ids)} loading={loading} error={error ? `${d.label} choices could not be loaded.` : ''} emptyText={`No ${d.list}`} />
        )
      })}
      {error ? <span className="text-xs text-amber-300" role="alert" data-testid="row-scope-filters-error">The filters are unavailable. {error}</span> : null}
    </div>
  )
}
