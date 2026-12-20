import TrustBadge from '../components/ds/TrustBadge'
import PageFrame from '../components/ds/PageFrame'
import React, { useEffect, useMemo, useRef, useState } from 'react'
import { keepIfSame } from '../ds/keepWhileRefreshing'
import { Link, useSearchParams } from 'react-router-dom'
import { useStore } from '../store'
import EtaChip from '../components/ds/EtaChip'
import { useEtaLive } from '../components/ds/useEta'
import { etaByRun } from '../ds/eta'
import { myRunsEmpty } from '../ds/viewLevel'
import { arr, num, fmtUsd, fmtCost, fmtDuration, fmtWhen, fmtCompressedApprox, APPROX_SUFFIX, sortRuns, fetchJson, serverSortFor, serverRanks, RUN_WINDOWS, childCounts, runTitle, originBadge, activeInfo, filterRuns, activeFirst, ORIGIN_FILTERS, clientLabel, runTabUrl } from '../runsShared'
import { PATHS, pathBadge } from '../ds/sources'
import InfoTip from '../components/ds/InfoTip'
import EntityLink from '../components/ds/EntityLink'
import StaleAgents from '../components/ds/StaleAgents'
import OpsQueue from '../components/ds/OpsQueue'
import { useWsTo } from '../components/ds/useHubBase'
import { togglePick, compareUrl, shortId } from '../ds/compareRuns'
import ViewLevelSwitcher from '../components/ds/ViewLevelSwitcher'
import RunsCharts from '../components/ds/RunsCharts'
import ObservedOnlyBadge from '../components/ds/ObservedOnlyBadge'

const LIMIT = 50

const COLUMNS = [
  { key: 'activity', label: 'Last active' },
  { key: 'started_at', label: 'Started' },
  { key: 'duration', label: 'Duration', right: true },
  { key: 'turns', label: 'Turns', right: true },
  { key: 'subagents', label: 'Subagents', right: true },
  { key: 'cost', label: 'Cost (lifetime)', right: true },
  { key: 'compression', label: 'Compressed', right: true },
  { key: 'cache_misses', label: 'Cache misses', right: true },
  { key: 'warnings', label: 'Warnings', right: true },
  { key: 'guard', label: 'Guard', right: true },
]

export default function Runs() {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [params, setParams] = useSearchParams()
  const win = RUN_WINDOWS.some((w) => w.id === params.get('window')) ? params.get('window') : '7d'
  const client = params.get('client') || ''
  const origin = ORIGIN_FILTERS.some((o) => o.id === params.get('origin')) ? params.get('origin') : ''
  const path = PATHS.some((p) => p.id === params.get('path')) ? params.get('path') : ''
  const outcome = ['failed', 'blocked'].includes(params.get('outcome')) ? params.get('outcome') : ''  // from the Control tower: failed runs / runs with denied calls
  const activeOnly = params.get('active') === '1'
  const idsParam = (params.get('ids') || '').split(',').filter((x) => /^[0-9a-fA-F-]{36}$/.test(x)).map((x) => x.toLowerCase())  // from the heatmap: only these runs
  const sortKey = params.get('sort') || 'activity'
  const dir = params.get('dir') === 'asc' ? 'asc' : 'desc'
  const apiSort = serverSortFor(sortKey)
  const query = (params.get('q') || '').slice(0, 64)
  const page = Math.max(0, Math.min(20000, Number.parseInt(params.get('page') || '0', 10) || 0))
  const [responseData, setData] = useState(null)
  const etaLive = useEtaLive()
  const etaMap = useMemo(() => etaByRun(etaLive), [etaLive])
  const [error, setError] = useState(null)
  const ws = useWsTo()
  const [picks, setPicks] = useState([])  // runs ticked for Compare: at most two, the oldest drops when a third is ticked
  // Loading hint only when window/client/sort change, not on every live-event refresh.
  const fetchKey = `${win}|${client}|${apiSort}|${origin}|${path}|${outcome}|${query}|${page}`
  const [loadedKey, setLoadedKey] = useState('')
  const data = loadedKey === fetchKey ? responseData : null
  const loadedRef = useRef('')   // the read whose rows are on screen: a failed refresh of it keeps them
  // Every client seen in any result, so the dropdown keeps all options while one client is selected.
  const [seenClients, setSeenClients] = useState([])

  useEffect(() => {
    let dead = false
    const hours = RUN_WINDOWS.find((w) => w.id === win).hours
    const q = new URLSearchParams({ since: new Date(Date.now() - hours * 3600e3).toISOString(), limit: String(LIMIT), sort: apiSort, paginate: 'true', offset: String(page * LIMIT) })
    if (client) q.set('client', client)
    if (origin) q.set('origin', origin)  // filtered on the server, so it covers runs beyond the newest LIMIT
    if (path) q.set('path', path)
    if (outcome) q.set('outcome', outcome)
    if (query) q.set('q', query)
    const timer = setTimeout(() => { fetchJson(`/api/runs?${q}`)
      .then((d) => {
        if (dead) return
        setError(null); setData((prev) => keepIfSame(prev, d)); setLoadedKey(fetchKey); loadedRef.current = fetchKey
        const found = arr(d.runs).map((r) => r && r.client).filter(Boolean)
        setSeenClients((prev) => (found.every((c) => prev.includes(c)) ? prev : [...new Set([...prev, ...found])]))
      })
      .catch((e) => {
        if (dead) return
        setError(String(e && e.message ? e.message : e)); setData((prev) => (loadedRef.current === fetchKey ? prev : null)); setLoadedKey(fetchKey)
      })
    }, query ? 250 : 0)
    return () => { dead = true; clearTimeout(timer) }
  }, [win, client, origin, path, outcome, apiSort, fetchKey, query, page, debounced])

  // Active sessions lead the default 'Last active' order; the filters run on the rows the API returned.
  const runs = useMemo(() => {
    const only = idsParam.length ? arr(data && data.runs).filter((r) => idsParam.includes(String(r.run_id).toLowerCase())) : arr(data && data.runs)
    const sorted = sortRuns(filterRuns(only, { activeOnly }), sortKey, dir)
    return sortKey === 'activity' && dir === 'desc' ? activeFirst(sorted) : sorted
  }, [data, sortKey, dir, activeOnly, idsParam.join(',')])  // eslint-disable-line react-hooks/exhaustive-deps
  const proxyDown = !!data && data.proxy_status === 'unavailable'
  const clients = useMemo(() => [...new Set([client, ...seenClients].filter(Boolean))].sort(), [seenClients, client])
  const capped = !!(data && data.pagination && data.pagination.has_more)
  const loading = loadedKey !== fetchKey
  const setParam = (k, v) => {
    const p = new URLSearchParams(params)
    if (v) p.set(k, v); else p.delete(k)
    if (k !== 'page') p.delete('page')
    setParams(p)
  }
  const sortBy = (key) => {
    const p = new URLSearchParams(params)
    p.delete('page')
    p.set('sort', key)
    p.set('dir', sortKey === key && dir === 'desc' ? 'asc' : 'desc')
    setParams(p)
  }
  const total = runs.reduce((s, r) => s + num(r.total_cost_usd), 0)

  return (
    <div className="space-y-4">
      <ViewLevelSwitcher page="runs" />
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Runs</h1>} actions={
        <div className="flex items-center gap-3 text-sm">
          <Link to="/runs/heatmap" className="text-cyan-300 hover:underline">Heatmap →</Link>
          <Link to="/runs/topology" className="text-cyan-300 hover:underline">Topology →</Link>
        </div>
      }>
        <p className="text-sm text-gray-400" data-testid="runs-sub">One row per run: its turns, subagents, cost and warnings.</p>
      </PageFrame>
      <div role="group" aria-label="Filters" className="runs-filters" data-testid="runs-filters">
        <div className="runs-f"><span className="runs-fl"><label htmlFor="runs-origin">Origin</label></span>
          <select id="runs-origin" value={origin} onChange={(e) => setParam('origin', e.target.value)} aria-label="Origin" className="runs-ctl">
            <option value="">Any origin</option>
            {ORIGIN_FILTERS.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
          </select>
        </div>
        <div className="runs-f"><span className="runs-fl"><label htmlFor="runs-path">Path</label>
          <InfoTip label="About the path filter" align="left">Path is how a run came in: through the proxy, the embedded SDK, a gateway, or more than one (hybrid). Runs written before the path was recorded read Not recorded.</InfoTip></span>
          <select id="runs-path" value={path} onChange={(e) => setParam('path', e.target.value)} aria-label="Path" data-testid="runs-path-filter" className="runs-ctl">
            <option value="">Any path</option>
            {PATHS.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
        </div>
        <div className="runs-f"><span className="runs-fl"><label htmlFor="runs-outcome">Outcome</label></span>
          <select id="runs-outcome" value={outcome} onChange={(e) => setParam('outcome', e.target.value)} aria-label="Outcome" data-testid="runs-outcome-filter" className="runs-ctl">
            <option value="">Any outcome</option>
            <option value="failed">Failed (errors)</option>
            <option value="blocked">Denied calls</option>
          </select>
        </div>
        <div className="runs-f"><span className="runs-fl"><label htmlFor="runs-client">Client</label></span>
          <select id="runs-client" value={client} onChange={(e) => setParam('client', e.target.value)} aria-label="Client" className="runs-ctl">
            <option value="">All clients</option>
            {clients.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </div>
        <div className="runs-f"><span className="runs-fl" id="runs-range-l">Range</span>
          <div className="runs-seg" role="group" aria-labelledby="runs-range-l">
            {RUN_WINDOWS.map((w) => (
              <button key={w.id} type="button" onClick={() => setParam('window', w.id)} aria-pressed={win === w.id} className={win === w.id ? 'on' : ''}>
                {w.label}
              </button>
            ))}
          </div>
        </div>
        <label className="runs-f runs-check runs-ctl-row">
          <input type="checkbox" checked={activeOnly} onChange={(e) => setParam('active', e.target.checked ? '1' : '')} />
          <span>Active only</span>
        </label>
      </div>
      <StaleAgents client={client} />
      <OpsQueue client={client} />
      <RunsCharts win={win} client={client} />
      {idsParam.length ? (
        <div className="text-xs font-mono text-cyan-300">Showing {runs.length} run(s) picked in the heatmap. <button onClick={() => setParam('ids', '')} className="underline">Show all runs</button></div>
      ) : null}
      {proxyDown ? <div className="cc-text-meta text-gray-500 font-mono">proxy status unavailable</div> : null}
      {error && !loading ? <div className="text-xs text-red-400 font-mono">{error}</div> : null}
      {loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</div> : null}
      {capped ? (
        <div className="text-xs text-amber-300 font-mono">
          Showing top {LIMIT} runs for this sort (the list is capped) — narrow the window or client
          {serverRanks(sortKey, dir) ? '' : ' (this column is ranked within those runs only)'}
        </div>
      ) : null}
      <label className="block text-sm text-gray-300">Search permitted run history
        <InfoTip label="About run search" align="left">Server search runs before pagination; cost order uses the stored estimate while shown costs are recomputed; additional column sorting and Active only apply to this page.</InfoTip>
        <input aria-label="Search permitted run history" className="runs-ctl ml-2 w-72 max-w-full" maxLength={64}
          placeholder="Run id, title, agent, client or model" value={query} onChange={e => setParam('q', e.target.value)} />
      </label>
            {picks.length ? (
        <div className="flex flex-wrap items-center gap-3 text-xs font-mono text-cyan-300" data-testid="compare-bar" role="status">
          <span>{picks.length} of 2 runs ticked for Compare ({picks.map(shortId).join(', ')})</span>
          <Link to={compareUrl(ws('/runs'), picks[0], picks[1])} className="underline" data-testid="compare-go">{picks.length === 2 ? 'Compare these runs →' : 'Compare with another run →'}</Link>
          <button type="button" className="text-gray-400 hover:text-white" onClick={() => setPicks([])} data-testid="compare-clear">Clear</button>
        </div>
      ) : null}
      {data ? <nav aria-label="Run history pages" className="flex flex-wrap items-center gap-3 cc-text-meta text-gray-300">
        <button type="button" disabled={page === 0 || loading} onClick={() => setParam('page', String(page - 1))}>Previous page</button>
        <span>{runs.length} {runs.length === 1 ? 'run' : 'runs'} loaded on page {page + 1}{capped ? '; more available' : '; end of this result'}</span>
        <button type="button" disabled={!capped || loading} onClick={() => setParam('page', String(page + 1))}>Next page</button>
        <button type="button" onClick={() => { navigator.clipboard?.writeText(window.location.href).catch(() => {}) }}>Copy investigation link</button>
      </nav> : null}
      {data ? (
        <div className={`glass-card p-3 overflow-x-auto ${loading ? 'opacity-50' : ''}`}>
          {!runs.length ? <div className="text-xs text-gray-500 font-mono py-6 text-center" data-testid="runs-empty">{myRunsEmpty(data) || 'No runs in this window.'}</div> : (
            <>
            <table className="runs-table w-full text-sm" data-testid="runs-table">
              <thead>
                <tr className="text-left">
                  <th className="pr-2 font-normal" title="Tick two runs to compare them side by side">Compare</th>
                  <th className="pr-3">Run</th>
                  {COLUMNS.map((c) => (
                    <th key={c.key} className={`pr-3 ${c.right ? 'text-right' : ''}`}>
                      <button onClick={() => sortBy(c.key)} className="hover:text-white">
                        {c.label}{sortKey === c.key ? (dir === 'desc' ? ' ▾' : ' ▴') : ''}
                      </button>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => (
                  <tr key={r.run_id} className="text-gray-200">
                    <td className="py-1.5 pr-2"><input type="checkbox" checked={picks.includes(r.run_id)} onChange={() => setPicks((p) => togglePick(p, r.run_id))} aria-label={`Compare ${runTitle(r)}`} data-testid="compare-pick" /></td>
                    <td className="py-1.5 pr-3 max-w-[28rem]">
                      <EntityLink bare kind="run" id={r.run_id} className="block truncate text-cyan-300 hover:underline"><span title={runTitle(r)}>{runTitle(r)}</span></EntityLink>
                      <div className="runs-sub flex items-center gap-2 flex-wrap">
                        {r.workspace ? <span className="px-1.5 rounded bg-cyan-400/10 text-cyan-300" data-testid="run-workspace" title={`Workspace ${r.workspace.id}`}>{r.workspace.name}</span> : null}
                        <span className={r.client === 'legacy' ? 'runs-sub italic' : ''} title={r.client === 'legacy' ? 'This run started before runs were classified, so its client and origin were not recorded.' : undefined}>{clientLabel(r)} · {String(r.model || '?').replace('claude-', '')}</span>
                        <span className={`px-1.5 rounded ${pathBadge(r).muted ? 'runs-sub italic' : 'bg-white/5 text-gray-400'}`} title={pathBadge(r).title} data-testid="run-path" data-path={pathBadge(r).id}>{pathBadge(r).label}</span>
                        <ObservedOnlyBadge of={r} />
                        {originBadge(r) ? (
                          <span className={`px-1.5 rounded ${originBadge(r).muted ? 'runs-sub italic' : 'bg-white/5 text-gray-400'}`} title={originBadge(r).reason ? `Origin could not be decided: ${originBadge(r).reason}` : undefined}>
                            {originBadge(r).label}{originBadge(r).sender ? `: ${originBadge(r).sender}` : ''}
                          </span>
                        ) : null}
                        {etaMap[r.run_id] ? <EtaChip est={etaMap[r.run_id]} /> : null}
                        {activeInfo(r) ? (
                          <span className="text-emerald-300" title={activeInfo(r).restart}>
                            <span className="runs-chip good">{activeInfo(r).label}</span> {activeInfo(r).warm}
                            {activeInfo(r).restart ? <span className="runs-sub"> · {activeInfo(r).restart}</span> : null}
                          </span>
                        ) : null}
                      </div>
                    </td>
                    <td className="pr-3 whitespace-nowrap">{fmtWhen(r.family_ended_at || r.ended_at || r.started_at)}</td>
                    <td className="pr-3 whitespace-nowrap">{fmtWhen(r.started_at)}</td>
                    <td className="pr-3 text-right num">{fmtDuration(r.duration_s)}</td>
                    <td className="pr-3 text-right num">{num(r.turns)}</td>
                    <td className="pr-3 text-right num" title={childCounts(r)}>{num(r.subagents)}{num(r.side_calls) ? <span className="runs-sub"> +{num(r.side_calls)} side</span> : null}</td>
                    <td className="pr-3 text-right num" title={`lifetime (every call of the run and its subagents); in this window: ${fmtUsd(r.window_cost_usd)}`}>{fmtCost(r.total_cost_usd, r.total_cost_approximate)}<TrustBadge trust={r.trust && r.trust.cost} compact /></td>
                    <td className={`pr-3 text-right num ${num(r.total_compression_tokens_saved) ? 'runs-good' : ''}`}
                      title={`est. ${fmtUsd(r.total_compression_usd_saved)} saved (incl. subagents)${num(r.total_compression_approx_requests) ? ` ${APPROX_SUFFIX}` : ''}`}>{fmtCompressedApprox(r.total_compression_tokens_saved, r.total_compression_approx_requests)}<TrustBadge trust={r.trust && r.trust.savings} compact /></td>
                    <td className="pr-3 text-right num">{num(r.total_cache_misses) ? <span className="runs-chip warn">{num(r.total_cache_misses)}</span> : num(r.total_cache_misses)}</td>
                    <td className="pr-3 text-right num">
                      {num(r.total_warnings) ? <Link to={runTabUrl(r.run_id, 'warnings')} className="runs-chip bad" title="What warned, and where">{num(r.total_warnings)}</Link> : num(r.total_warnings)}
                    </td>
                    <td className="pr-3 text-right num"
                      title="guard warnings / blocks (incl. subagents)">
                      {num(r.guard_warnings) || num(r.guard_blocks)
                        ? <Link to={runTabUrl(r.run_id, 'warnings')} className={`runs-chip ${num(r.guard_blocks) ? 'bad' : 'warn'}`}>{num(r.guard_warnings)}{num(r.guard_blocks) ? <span> / {num(r.guard_blocks)}</span> : null}</Link>
                        : num(r.guard_warnings)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </>
          )}
          <div className="runs-sub mt-3">{runs.length} run(s) · {fmtUsd(total)} lifetime incl. subagents · {fmtUsd(runs.reduce((s, r) => s + num(r.window_cost_usd), 0))} in this window (the Overview's Spend adds unattributed calls)</div>
        </div>
      ) : null}
    </div>
  )
}
