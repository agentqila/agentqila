import { HEATMAP_COST_NOTE } from '../ds/honestLabels'
import PageFrame from '../components/ds/PageFrame'
import React, { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import Guide from '../components/ds/Guide'
import InfoTip from '../components/ds/InfoTip'
import NoData from '../components/ds/NoData'
import { HeatCell } from '../components/ds/Heat'
import { arr, num, fmtUsd, fmtDuration, fmtWhen, fetchJson, errText, RUN_WINDOWS, runTitle } from '../runsShared'
import useDelegationTrees from './useDelegationTrees'
import useScopedRuns, { RUN_LIST_LIMIT } from './useScopedRuns'
import ScopeBar from '../components/ds/ScopeBar'
import { parseScope, withScope, isRunScoped, scopeUrl, overallScope, runsScope, MAX_SELECTED_RUNS, topologyUrl } from '../ds/scope'
import useRunsRequests from './useRunsRequests'
import { HEAT_METRICS, HEAT_ROWS, HEAT_BUCKETS, MAX_COLS, heatGrid, fmtCell, compareLanes, diffRuns, delegation, delegationMatrix, runLabel } from '../ds/runsHeat'
import { heatLevel, HEAT_LEVELS } from '../ds/heat'
import { KINDS, SUB_ROWS, EMPTY_TEXT, resolveKind, rememberKind, asHeatRuns, filterParent, parentsOf, rowParents, parentCell, cellRuns, subHeadline, subName, parentName } from '../ds/subHeat'
import EntityLink from '../components/ds/EntityLink'
import { COMPARE_BUCKETS, COMPARE_GROUPS, COMPARE_MODES, axisHead, compareFlagLegend, compareRows, diffAria, diffText, effectiveMode, levelDiffRow,
  requestSeries, runStateWord, runsHeadline, selectionNote, sharedAxis } from '../ds/runsHeatView'

const LIMIT = RUN_LIST_LIMIT
const TABS = [{ id: 'heat', label: 'Heatmap' }, { id: 'compare', label: 'Compare runs' }, { id: 'a2a', label: 'Agent to agent' }]
const MAX_COMPARE = 6
const pill = on => `px-2 py-1 text-xs font-mono rounded ${on ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`
const idsUrl = (ids, win) => `/runs?window=${win}&ids=${ids.slice(0, 50).join(',')}`

/* Legend of the five levels: digit + word + swatch, with the real maximum at the top level, then the flag line. */
function Legend({ title, max, fmtMax, flagLine, flag }) {
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] font-mono text-gray-500" data-testid="runs-legend">
      <span className="text-gray-400">{title}</span>
      {HEAT_LEVELS.map(l => (
        <span key={l.level} className="inline-flex items-center gap-1">
          <span className="inline-flex w-5 h-5 items-center justify-center rounded" style={{ background: l.bg, color: l.fg }}>{l.level}</span>
          {l.level === 0 ? 'none' : `${l.label}${l.level === 4 && max > 0 ? ` (${fmtMax(max)})` : ''}`}
        </span>
      ))}
      <span>{flagLine}</span>
      {flag}
    </div>
  )
}

const safeStorage = () => { try { return window.localStorage } catch (e) { return null } }

/* The Sub-agents view: the same grid as Agents (Heat), fed with sub-agent runs grouped by name/type or by parent agent,
   with a parent filter, a parent column and a run list for the picked cell or row. */
function SubHeat({ runs, win, params, setParam }) {
  const [groupBy, setGroupBy] = useState('sub')
  const [picked, setPicked] = useState(null)  // {ids, label}
  const parent = params.get('parent') || ''
  const parents = useMemo(() => parentsOf(runs), [runs])
  const shown = useMemo(() => filterParent(runs, parent), [runs, parent])
  const heatRuns = useMemo(() => asHeatRuns(shown, groupBy), [shown, groupBy])
  const rowOptions = useMemo(() => [{ id: 'client', label: groupBy === 'parent' ? 'Parent agents' : 'Sub-agents (name or type)' }, { id: 'run', label: 'Runs' }], [groupBy])
  const sub = useMemo(() => ({ rowOptions, onPick: (ids, label) => setPicked({ ids, label }), parentsOfRow: label => rowParents(shown, label, groupBy) }), [rowOptions, shown, groupBy])
  const list = picked ? cellRuns(shown, picked.ids) : []
  return (
    <div className="space-y-3" data-testid="sub-panel">
      <div className="glass-card p-3 flex flex-wrap items-center gap-3">
        <div className="flex items-center gap-1" role="group" aria-label="Group sub-agents by"><span className="text-[10px] font-mono text-gray-500">Group by</span>
          {SUB_ROWS.slice(0, 2).map(x => <button key={x.id} type="button" aria-pressed={groupBy === x.id} onClick={() => setGroupBy(x.id)} className={pill(groupBy === x.id)}>{x.label}</button>)}</div>
        <label className="flex items-center gap-1 text-[10px] font-mono text-gray-500">Parent agent
          <select value={parent} onChange={e => setParam('parent', e.target.value)} className="bg-transparent border border-white/10 rounded px-1 py-0.5 text-xs text-gray-200" data-testid="parent-filter">
            <option value="">All parents ({runs.length})</option>
            {parents.map(p => <option key={p.name} value={p.name}>{p.name} ({p.count})</option>)}
          </select></label>
        <InfoTip label="Parent agent">The agent whose run started the sub-agent (its agent name, else its client). Choose one to see only the helpers it started.</InfoTip>
      </div>
      {shown.length ? <Heat key={`${groupBy}|${parent}`} runs={heatRuns} win={win} sub={sub} /> : <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center">No sub-agent runs for this parent in the range.</div>}
      {picked ? (
        <div className="glass-card p-3 space-y-1" data-testid="sub-drill">
          <div className="flex items-center justify-between"><div className="text-sm font-bold text-white">{picked.label}: {list.length} run(s)</div>
            <button type="button" onClick={() => setPicked(null)} className="text-[11px] font-mono text-gray-400 hover:text-white">Close</button></div>
          <ul className="text-xs font-mono space-y-0.5">
            {list.map(r => (
              <li key={r.run_id} className="flex flex-wrap gap-x-3 text-gray-300">
                <EntityLink bare kind="run" id={r.run_id} className="text-cyan-300 hover:underline"><>{subName(r)}</></EntityLink>
                <span className="text-gray-500">{fmtWhen(r.started_at)}</span>
                <span>{fmtDuration(r.duration_s)}</span><span>{fmtUsd(r.total_cost_usd)}</span>
                <span className="text-gray-500">started by {r.parent_run_id ? <EntityLink bare kind="subagent" id={r.parent_run_id} className="text-cyan-300 hover:underline"><>{parentName(r)}</></EntityLink> : parentName(r)}</span>
                {r.side_call ? <span className="text-amber-300">side call</span> : null}
              </li>
            ))}
          </ul>
        </div>
      ) : <div className="text-[11px] font-mono text-gray-500">Click a cell or a row name to list the sub-agent runs behind it.</div>}
    </div>
  )
}

export default function RunsHeatmap() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => parseScope(params), [params])
  const runScoped = isRunScoped(scope)
  const win = runScoped ? '30d' : scope.range
  const kind = resolveKind(params.get('kind'), safeStorage())
  const sub = kind === 'subagents'
  const tab = !sub && TABS.some(t => t.id === params.get('tab')) ? params.get('tab') : 'heat'
  const setParam = (k, v) => { const p = new URLSearchParams(params); if (v) p.set(k, v); else p.delete(k); setParams(p) }
  const sr = useScopedRuns(scope, true, kind)
  const setKind = k => { rememberKind(k, safeStorage()); setParam('kind', k) }
  const data = sr.runs; const error = sr.error; const loading = !sr.runs && !sr.error
  const runs = useMemo(() => arr(data), [data])
  const setScope = sc => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  const clients = useMemo(() => [...new Set(runs.map(r => r.client).filter(Boolean))].sort(), [runs])
  return (
    <div className="space-y-4">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Runs heatmap</h1>}>
        <div className="cc-text-label text-gray-500 font-mono"><InfoTip label="What this page shows">All runs at a glance. Find the agent and the hour, then click through to the runs behind it.</InfoTip> <Link to="/runs" className="text-cyan-300 hover:underline">Back to the runs list</Link></div>
      </PageFrame>
      <ScopeBar scope={scope} setScope={setScope} view="heatmap" clients={scope.kind === 'agent' ? [scope.agent] : clients}
        note={runScoped ? 'Time axis spans the last 30 days.' : runs.length >= LIMIT ? `The newest ${LIMIT} runs of the range were read; more exist.` : runs.length ? `All ${runs.length} run(s) in range were read.` : ''}>
        <Link to={topologyUrl(scope)} className="text-[11px] font-mono text-cyan-300 hover:underline" data-testid="heat-topology-link">Topology of this scope →</Link>
        <Link to={scopeUrl('/runs/lineage', overallScope(scope.range))} className="text-[11px] font-mono text-cyan-300 hover:underline">Overall lineage →</Link>
        {scope.kind === 'run' ? <EntityLink bare kind="run" id={scope.runId} tab="heatmap" className="text-[11px] font-mono text-cyan-300 hover:underline"><>This run's own heatmap →</></EntityLink> : null}
      </ScopeBar>
      <div className="flex items-center gap-2 flex-wrap" role="group" aria-label="What the rows are" data-testid="kind-toggle">
        <span className="text-[10px] font-mono text-gray-500">Show</span>
        {KINDS.map(k => <button key={k.id} type="button" aria-pressed={kind === k.id} onClick={() => setKind(k.id)} className={pill(kind === k.id)}>{k.label}</button>)}
        <InfoTip label="Agents or sub-agents">Agents groups the main runs by client. Sub-agents groups the helper runs that agents started through the Task or Agent tool, by the helper's name or type, and shows which parent agent started them.</InfoTip>
      </div>
      <div className="flex gap-1 border-b border-white/5" role="tablist">
        {(sub ? TABS.slice(0, 1) : TABS).map(t => (
          <button key={t.id} role="tab" aria-selected={tab === t.id} onClick={() => setParam('tab', t.id === 'heat' ? '' : t.id)}
            className={`px-3 py-1.5 text-xs font-mono ${tab === t.id ? 'text-cyan-300 border-b-2 border-cyan-400' : 'text-gray-400 hover:text-white'}`}>{t.label}</button>
        ))}
      </div>
      {error && !loading ? <div className="text-xs text-red-400 font-mono">{error}</div> : null}
      {loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</div> : null}
      {data && !loading && !runs.length ? <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center" data-testid={sub ? 'sub-empty' : 'runs-empty'}>{sub ? EMPTY_TEXT : 'No runs in this scope. Pick a longer range, widen to Overall, or run an agent through the proxy.'}</div> : null}
      {data && !loading && runs.length ? (
        sub ? <SubHeat runs={runs} win={win} params={params} setParam={setParam} /> : tab === 'compare' ? <Compare runs={runs} /> : tab === 'a2a' ? <AgentToAgent runs={runs} win={win} /> : <Heat runs={runs} win={win} />
      ) : null}
      {runs.length >= LIMIT ? <div className="text-[11px] text-amber-300 font-mono">Showing the newest {LIMIT} runs of this window.</div> : null}
    </div>
  )
}

function Heat({ runs, win, sub }) {
  const navigate = useNavigate()
  const [metric, setMetric] = useState('activity')
  const rowOptions = sub ? sub.rowOptions : HEAT_ROWS
  const [rowBy, setRowBy] = useState('client')
  const [bucket, setBucket] = useState(win === '24h' ? 'hour' : 'day')
  const [hover, setHover] = useState(null)
  useEffect(() => { setBucket(win === '24h' ? 'hour' : 'day') }, [win])
  const hours = RUN_WINDOWS.find(w => w.id === win).hours
  const winLabel = RUN_WINDOWS.find(w => w.id === win).label
  const untilMs = useMemo(() => Date.now(), [runs]) // eslint-disable-line react-hooks/exhaustive-deps
  const g = useMemo(() => heatGrid(runs, { rowBy, metric, bucket, sinceMs: untilMs - hours * 3600e3, untilMs }), [runs, rowBy, metric, bucket, hours, untilMs])
  const m = HEAT_METRICS.find(x => x.id === metric)
  const hot = useMemo(() => {
    let best = null
    for (const r of g.rows) r.cells.forEach((c, i) => { if (c.value > 0 && (!best || c.value > best.cell.value)) best = { row: r, cell: c, col: g.cols[i] } })
    return best
  }, [g])
  const headline = useMemo(() => (sub ? subHeadline(runs, winLabel) : runsHeadline(runs, g, winLabel)), [runs, g, winLabel, sub])
  const capped = bucket === 'hour' && hours / 1 > MAX_COLS
  const colLabel = t => (bucket === 'hour' ? String(new Date(t).getHours()).padStart(2, '0') : `${new Date(t).getMonth() + 1}/${new Date(t).getDate()}`)
  const colTitle = t => new Date(t).toLocaleString([], bucket === 'hour' ? { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } : { month: 'short', day: 'numeric' })
  const quiet = metric !== 'activity' && hot && hot.cell.value > 0
  const unit = metric === 'cost' ? 'USD' : metric === 'activity' ? 'runs' : metric
  const shown = hover && g.rows[hover.r] && g.rows[hover.r].cells[hover.c] ? { row: g.rows[hover.r], cell: g.rows[hover.r].cells[hover.c], col: g.cols[hover.c] } : null
  const rowTotalText = r => (metric === 'cost' ? fmtUsd(r.total) : Math.round(r.total))
  return (
    <div className="glass-card p-3 space-y-3" data-testid="heat-panel">
      {headline ? <div className="text-sm text-gray-200" data-testid="runs-headline">{headline}</div> : null}
      <div className="flex flex-wrap items-center gap-3">
        <div className="flex items-center gap-1" role="group" aria-label="Rows"><span className="text-[10px] font-mono text-gray-500">Rows</span>
          {rowOptions.map(x => <button key={x.id} aria-pressed={rowBy === x.id} onClick={() => setRowBy(x.id)} className={pill(rowBy === x.id)}>{x.label}</button>)}
          {sub ? null : <><button type="button" disabled aria-disabled="true" title="Run rows carry no namespace yet" className={`${pill(false)} opacity-50 cursor-not-allowed`}>Namespaces</button>
          <span className="text-[10px] font-mono text-gray-500">(Namespaces: <NoData id="rsh-namespace" compact />)</span></>}
        </div>
        <div className="flex items-center gap-1" role="group" aria-label="Columns"><span className="text-[10px] font-mono text-gray-500">Columns</span>
          {HEAT_BUCKETS.map(x => <button key={x.id} aria-pressed={bucket === x.id} onClick={() => setBucket(x.id)} className={pill(bucket === x.id)}>{x.id === 'hour' ? 'Hours' : 'Days'}, last {winLabel}</button>)}</div>
        <div className="flex items-center gap-1" role="group" aria-label="Colour by"><span className="text-[10px] font-mono text-gray-500">Colour by</span>
          {HEAT_METRICS.map(x => <button key={x.id} aria-pressed={metric === x.id} onClick={() => setMetric(x.id)} className={pill(metric === x.id)}>{x.label}</button>)}</div>
      </div>
      {!g.hasData ? (
        <div className="text-xs text-gray-500 font-mono py-6 text-center">
          {metric === 'activity' ? 'No runs fall in this range.' : `No ${m.label.toLowerCase()} recorded for runs that started in this range.`}
        </div>
      ) : (
        <div className="overflow-x-auto" onMouseLeave={() => setHover(null)}>
          <table className="text-[10px] font-mono border-separate" style={{ borderSpacing: 2 }} aria-label={`Heatmap of ${sub ? 'sub-agents' : rowBy === 'client' ? 'agents' : rowBy === 'run' ? 'runs' : 'models'} by ${bucket === 'hour' ? 'hours' : 'days'}. Each cell shows its level 0 to 4.`}>
            <thead>
              <tr><th className="text-left text-gray-500 pr-2 sticky left-0 bg-[#0b0f14]">{m.unit}</th>{sub ? <th className="text-left text-gray-500 pr-2">Parent agent</th> : null}{g.cols.map(t => <th key={t} className="text-gray-500 font-normal" title={colTitle(t)}>{colLabel(t)}</th>)}<th className="text-gray-500 pl-2 text-right">Total</th></tr>
            </thead>
            <tbody>
              {g.rows.map((r, ri) => (
                <tr key={r.key}>
                  <td className="pr-2 text-gray-300 max-w-[14rem] truncate sticky left-0 bg-[#0b0f14]" title={r.label}>
                    <button type="button" onClick={() => (sub ? sub.onPick(r.allRunIds, r.label) : navigate(idsUrl(r.allRunIds, win)))} className="hover:text-cyan-300 hover:underline" title={`Open the ${r.allRunIds.length} run(s) of ${r.label}`}>{r.label}</button>
                    {r.live ? ' (live)' : ''}
                  </td>
                  {sub ? <td className="pr-2 text-gray-400 max-w-[10rem] truncate" data-testid="sub-parent-cell" title={sub.parentsOfRow(r.label).join(', ')}>{parentCell(sub.parentsOfRow(r.label))}</td> : null}
                  {r.cells.map((c, i) => (
                    <td key={g.cols[i]} className="text-center" onMouseEnter={() => setHover({ r: ri, c: i })}>
                      {c.runIds.length ? (
                        <button type="button" onClick={() => (sub ? sub.onPick(c.runIds, `${r.label}, ${colTitle(g.cols[i])}`) : navigate(idsUrl(c.runIds, win)))} onFocus={() => setHover({ r: ri, c: i })} className="block" title={`${r.label}, ${colTitle(g.cols[i])}: ${c.runIds.length} run(s). Open them`}>
                          <HeatCell value={c.value} max={g.max} label={`${r.label} ${colTitle(g.cols[i])} ${m.label}`}>{fmtCell(c.value, metric) || '·'}</HeatCell>
                        </button>
                      ) : <HeatCell value={0} max={g.max} label={`${r.label} ${colTitle(g.cols[i])}`}>·</HeatCell>}
                    </td>
                  ))}
                  <td className="pl-2 text-right text-white font-bold" data-testid="runs-row-total">{rowTotalText(r)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="text-[11px] font-mono text-gray-400 min-h-[2.5rem]" data-testid="runs-detail" aria-live="polite">
        {shown ? (
          <>
            <strong className="text-white">{shown.row.label}, {colTitle(shown.col)}.</strong>{' '}
            {shown.cell.runIds.length} run{shown.cell.runIds.length === 1 ? '' : 's'} · {metric === 'activity' ? `${shown.cell.value} active` : metric === 'cost' ? fmtUsd(shown.cell.value) : `${Math.round(shown.cell.value)} ${unit}`}
            {shown.row.live ? ' · has an active run now' : ''}
            <span className="text-gray-500"> · flagged as an anomaly: <NoData id="run-anomaly-flag" compact /></span>
            {shown.cell.runIds.length ? <> · <Link to={topologyUrl(runsScope(shown.cell.runIds, win))} className="text-cyan-300 hover:underline" data-testid="cell-topology-link">Topology of {Math.min(MAX_SELECTED_RUNS, shown.cell.runIds.length)} of these run(s)</Link></> : null}
          </>
        ) : `Hover or focus a cell. Colour shows ${m.label.toLowerCase()}; the number in each cell is its level from 0 to 4.`}
      </div>
      <Legend title={`Level, by ${m.label.toLowerCase()}`} max={g.max} fmtMax={v => fmtCell(v, metric) || String(v)} flagLine="(live) = has an active run now"
        flag={<span>flagged as an anomaly (Suspected): <NoData id="run-anomaly-flag" compact /></span>} />
      <div className="text-[10px] text-gray-600 font-mono">
        How runs are placed <InfoTip label="How runs are placed in cells">{metric === 'activity' ? 'A run counts in every hour or day between its start and last activity.' : 'Per-hour figures are not recorded per run: each run adds its lifetime figure to the column where it started.'}</InfoTip>
        {g.outside ? ` ${g.outside} run(s) started before this range and are left out.` : ''}
        {g.hidden ? ` showing top ${g.rows.length} rows; ${g.hidden} more row(s) not shown.` : ''}{metric === 'cost' ? ` Cost is ${HEATMAP_COST_NOTE}.` : ''}{capped ? ` Only the newest ${MAX_COLS} columns are drawn.` : ''}
      </div>
      {metric !== 'activity' ? <div className="text-[10px] font-mono text-gray-500">Cost, warnings and errors in the hour they happened: <NoData id="rsh-hourly-rollup" compact /> <InfoTip label="Where to see hourly figures">The Compare runs tab does show them per time bucket for the runs you tick, from their own requests.</InfoTip></div> : null}
      <div className="text-[10px] font-mono text-gray-500">Reading the grid <InfoTip label="How to use the grid">Click a row name or cell to open the runs behind it, filtered to that agent and window. Levels are relative to the busiest cell shown.</InfoTip></div>
      <Guide answers="When and where agents were busy, expensive, noisy or failing. Click a cell to list its runs."
        watch={metric === 'activity' ? 'A single dark column or row that dwarfs the rest (a burst or one runaway agent).' : `A cell far darker than its neighbours: ${m.label.toLowerCase()} concentrated in one place.`}
        healthy={!quiet || metric === 'activity'}
        action={quiet && hot ? { label: `Open the ${hot.cell.runIds.length} run(s) in the hottest cell`, to: idsUrl(hot.cell.runIds, win) } : null} />
    </div>
  )
}

function Compare({ runs }) {
  const [picked, setPicked] = useState([])
  const [group, setGroup] = useState('run')
  const [metric, setMetric] = useState('activity')
  const [mode, setMode] = useState('side')
  const [hover, setHover] = useState(null)
  const toggle = id => setPicked(p => (p.includes(id) ? p.filter(x => x !== id) : p.length >= MAX_COMPARE ? p : [...p, id]))
  const chosen = useMemo(() => picked.map(id => runs.find(r => r.run_id === id)).filter(Boolean), [picked, runs])
  const axis = useMemo(() => compareLanes(chosen), [chosen])
  const diff = chosen.length === 2 ? diffRuns(chosen[0], chosen[1]) : null
  const fmtVal = (d, v) => (d.kind === 'usd' ? fmtUsd(v) : d.kind === 'duration' ? fmtDuration(v) : String(Math.round(v)))
  const reqs = useRunsRequests(picked)
  const grid = useMemo(() => sharedAxis(chosen, COMPARE_BUCKETS), [chosen])
  const items = useMemo(() => chosen.filter(r => reqs.byId[r.run_id]).map(r => ({ run: r, series: requestSeries(reqs.byId[r.run_id].requests, grid) })), [chosen, reqs.byId, grid])
  const eff = effectiveMode(chosen.length, mode)
  const rows = useMemo(() => compareRows(items, group, runLabel, COMPARE_BUCKETS), [items, group])
  const showRows = eff === 'diff' && items.length === 2 ? items.map((it, i) => ({ key: it.run.run_id, runIds: [it.run.run_id], name: `${i === 0 ? 'A' : 'B'}: ${runLabel(it.run)}${it.run.active ? ' (live)' : ''}`, series: it.series })) : rows
  const max = Math.max(1e-9, ...showRows.map(r => Math.max(0, ...r.series[metric])))
  const fmtM = v => (metric === 'cost' ? `$${v.toFixed(2)}` : `${Math.round(v)} ${metric === 'activity' ? 'requests' : metric}`)
  const diffRow = eff === 'diff' && items.length === 2 ? levelDiffRow(items[0].series, items[1].series, metric) : null
  const truncated = chosen.some(r => reqs.byId[r.run_id] && reqs.byId[r.run_id].truncated)
  const shown = hover && showRows[hover.r] ? { row: showRows[hover.r], i: hover.c } : null
  const headText = i => axisHead(grid, i)
  const total = s => s[metric].reduce((a, b) => a + b, 0)
  return (
    <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-4" data-testid="compare-panel">
      <div className="glass-card p-3 max-h-[70vh] overflow-auto">
        <div className="text-sm font-bold text-white mb-1">Select runs to compare</div>
        <div className="text-[11px] text-gray-500 font-mono mb-2" data-testid="sel-note">Tick up to {MAX_COMPARE} runs. {selectionNote(picked.length, mode)}</div>
        <ul className="space-y-0.5">
          {runs.map(r => {
            const on = picked.includes(r.run_id)
            const state = runStateWord(r)
            return (
              <li key={r.run_id}>
                <label className={`flex items-center gap-2 px-1.5 py-1 rounded text-xs font-mono cursor-pointer hover:bg-white/5 ${on ? 'bg-cyan-500/10' : ''}`}>
                  <input type="checkbox" checked={on} disabled={!on && picked.length >= MAX_COMPARE} onChange={() => toggle(r.run_id)} aria-label={`Compare ${runTitle(r)}`} />
                  <span className="truncate flex-1 text-gray-200" title={runTitle(r)}>{runLabel(r)}</span>
                  <span className="text-gray-500 truncate max-w-[8rem]">{r.agent_name || r.client || ''}</span>
                  <span className={`px-1.5 rounded text-[10px] ${state === 'Active' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-white/5 text-gray-400'}`} data-testid="run-state">{state}</span>
                  <span className="text-gray-500 whitespace-nowrap">{fmtUsd(r.total_cost_usd)}</span>
                </label>
              </li>
            )
          })}
        </ul>
      </div>
      <div className="space-y-4 min-w-0">
        {!chosen.length ? <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center">Select two or more runs to line them up on one time axis.</div> : (
          <>
            <div className="glass-card p-3 space-y-2" data-testid="compare-controls">
              <div className="flex flex-wrap items-center gap-3">
                <div className="flex items-center gap-1" role="group" aria-label="Group by"><span className="text-[10px] font-mono text-gray-500">Group by</span>
                  {COMPARE_GROUPS.map(x => x.disabled
                    ? <button key={x.id} type="button" disabled aria-disabled="true" title={x.reason} className={`${pill(false)} opacity-50 cursor-not-allowed`}>{x.label}</button>
                    : <button key={x.id} aria-pressed={group === x.id} onClick={() => setGroup(x.id)} className={pill(group === x.id)}>{x.label}</button>)}
                  <span className="text-[10px] font-mono text-gray-500">(Namespace: <NoData id="rsh-namespace" compact />)</span></div>
                <div className="flex items-center gap-1" role="group" aria-label="Colour by"><span className="text-[10px] font-mono text-gray-500">Colour by</span>
                  {HEAT_METRICS.map(x => <button key={x.id} aria-pressed={metric === x.id} onClick={() => setMetric(x.id)} className={pill(metric === x.id)}>{x.label}</button>)}</div>
                <div className="flex items-center gap-1" role="group" aria-label="Mode"><span className="text-[10px] font-mono text-gray-500">Mode</span>
                  {COMPARE_MODES.map(x => <button key={x.id} aria-pressed={mode === x.id} onClick={() => setMode(x.id)} className={pill(mode === x.id)}>{x.label}</button>)}</div>
              </div>
              {reqs.loading.length ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Reading requests of {reqs.loading.length} run(s)…</div> : null}
              {Object.keys(reqs.errors).length ? <div className="text-xs text-amber-300 font-mono">{Object.keys(reqs.errors).length} run(s) could not be read: {Object.values(reqs.errors)[0]}</div> : null}
              {items.length ? (
                <div className="overflow-x-auto" onMouseLeave={() => setHover(null)}>
                  <table className="text-[10px] font-mono border-separate" style={{ borderSpacing: 2 }} aria-label="Selected runs on a shared time axis. Each cell shows its level 0 to 4." data-testid="compare-grid">
                    <thead><tr><th className="text-left text-gray-500 pr-2">Time</th>{grid.buckets.map((b, i) => <th key={i} className="text-gray-500 font-normal whitespace-nowrap" title={new Date(b.start).toLocaleString()}>{headText(i)}</th>)}<th className="text-gray-500 pl-2 text-right">Total</th></tr></thead>
                    <tbody>
                      {showRows.map((r, ri) => (
                        <tr key={r.key}>
                          <td className="pr-2 text-gray-300 max-w-[14rem] truncate" title={r.name}>{r.runIds && r.runIds.length === 1 ? <EntityLink bare kind="run" id={r.runIds[0]} className="hover:text-cyan-300 hover:underline"><>{r.name}</></EntityLink> : r.name}</td>
                          {r.series[metric].map((v, c) => (
                            <td key={c} className="text-center" onMouseEnter={() => setHover({ r: ri, c })}>
                              <HeatCell value={v} max={max} label={`${r.name}, ${headText(c)}: ${fmtM(v)}`}>{v > 0 ? heatLevel(v, max) : ''}</HeatCell>
                            </td>
                          ))}
                          <td className="pl-2 text-right text-white font-bold">{metric === 'cost' ? fmtUsd(total(r.series)) : Math.round(total(r.series))}</td>
                        </tr>
                      ))}
                      {diffRow ? (
                        <tr data-testid="diff-row">
                          <td className="pr-2 text-white font-bold">Difference A minus B (levels)</td>
                          {diffRow.map((d, c) => (
                            <td key={c} className="text-center" onMouseEnter={() => setHover({ r: showRows.length, c })}>
                              <span className="inline-flex items-center justify-center min-w-[1.75rem] h-6 rounded text-[11px]" style={{ background: d === 0 ? 'rgba(255,255,255,0.04)' : d > 0 ? 'rgba(34,211,238,0.30)' : 'rgba(167,139,250,0.35)', color: d === 0 ? '#6B7280' : '#fff' }}
                                title={diffAria(d, headText(c))} aria-label={diffAria(d, headText(c))}>{diffText(d)}</span>
                            </td>
                          ))}
                          <td className="pl-2 text-right text-white font-bold">{total(items[0].series) === total(items[1].series) ? 'same' : total(items[0].series) > total(items[1].series) ? 'A more' : 'B more'}</td>
                        </tr>
                      ) : null}
                    </tbody>
                  </table>
                </div>
              ) : null}
              <div className="text-[11px] font-mono text-gray-400 min-h-[2rem]" aria-live="polite" data-testid="compare-detail">
                {shown && shown.row.series ? <><strong className="text-white">{shown.row.name}, {headText(shown.i)}.</strong> {shown.row.series.activity[shown.i]} requests, ${shown.row.series.cost[shown.i].toFixed(2)}, {shown.row.series.warnings[shown.i]} warnings, {shown.row.series.errors[shown.i]} errors.</>
                  : shown && diffRow ? 'Difference. +n means run A is n levels higher than run B in that window, -n means B is higher.'
                    : diffRow ? 'Run A and run B on the same time axis. The bottom row shows where they differ.' : 'Selected runs on one shared time axis. A run is blank outside the time it was running.'}
              </div>
              {items.length ? <Legend title={`Level, by ${HEAT_METRICS.find(x => x.id === metric).label.toLowerCase()}`} max={max} fmtMax={fmtM} flagLine={compareFlagLegend(!!diffRow)} /> : null}
              {truncated ? <div className="text-[10px] font-mono text-amber-300">A very large run is listed by its latest requests only, so its earlier hours look quiet.</div> : null}
              <div className="text-[10px] font-mono text-gray-500">How to compare <InfoTip label="How to compare runs">Tick runs to add them. Compare 2 runs needs exactly two ticked and adds a difference row. Click a row name to open that run. The axis spans the ticked runs, in {COMPARE_BUCKETS} equal columns.</InfoTip></div>
            </div>
            <div className="glass-card p-3 space-y-2">
              <div className="flex justify-between text-[10px] font-mono text-gray-500"><span>{fmtWhen(new Date(axis.minMs).toISOString())}</span><span>{fmtWhen(new Date(axis.maxMs).toISOString())}</span></div>
              {axis.lanes.map(l => (
                <div key={l.run.run_id}>
                  <div className="flex justify-between text-[10px] font-mono text-gray-400"><EntityLink bare kind="run" id={l.run.run_id} className="text-cyan-300 hover:underline truncate"><span title={runTitle(l.run)}>{runLabel(l.run)}</span></EntityLink>
                    <span className="whitespace-nowrap">{runStateWord(l.run)} · {fmtDuration(l.run.duration_s)} · {num(l.run.turns)} turns · {fmtUsd(l.run.total_cost_usd)}{num(l.run.total_warnings) ? ` · ${num(l.run.total_warnings)} warnings` : ''}</span></div>
                  <div className="relative h-4 rounded bg-white/5" role="img" aria-label={`${runLabel(l.run)} ran ${fmtDuration(l.run.duration_s)}`}>
                    <div className="absolute top-0 bottom-0 rounded bg-cyan-500/40 border border-cyan-300/60" style={{ left: `${l.left}%`, width: `${Math.min(l.width, 100 - l.left)}%` }} />
                  </div>
                </div>
              ))}
              <Guide answers="Which runs overlapped, which ran longest, and which cost more for the same work." watch="Runs that overlap and both warn: they may be competing for the same limits."
                healthy={!chosen.some(r => num(r.total_warnings))} action={{ label: 'Open the first run with warnings', to: (chosen.find(r => num(r.total_warnings)) ? `/runs/${chosen.find(r => num(r.total_warnings)).run_id}?tab=warnings` : '/runs') }} />
            </div>
          </>
        )}
        {diff ? (
          <div className="glass-card p-3 overflow-x-auto" data-testid="diff-panel">
            <div className="text-sm font-bold text-white mb-2">Compare 2 runs</div>
            <table className="w-full text-xs font-mono">
              <thead><tr className="text-gray-500 text-left border-b border-white/5"><th className="py-1">Measure</th><th className="text-right">{runLabel(chosen[0])}</th><th className="text-right">{runLabel(chosen[1])}</th><th className="text-right">Difference (second minus first)</th></tr></thead>
              <tbody>
                {diff.map(d => (
                  <tr key={d.key} className="border-b border-white/5 text-gray-300">
                    <td className="py-1">{d.label}</td><td className="text-right">{fmtVal(d, d.a)}</td><td className="text-right">{fmtVal(d, d.b)}</td>
                    <td className="text-right">{d.delta === 0 ? 'same' : `${d.delta > 0 ? 'higher' : 'lower'} by ${fmtVal(d, Math.abs(d.delta))}${d.pct === null ? '' : ` (${Math.round(Math.abs(d.pct))}%)`}`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </div>
    </div>
  )
}

function AgentToAgent({ runs, win }) {
  const navigate = useNavigate()
  const { targets, done, trees, error, reading } = useDelegationTrees(runs)
  const withSubs = useMemo(() => runs.filter(r => num(r.subagents) > 0).length, [runs])
  const g = useMemo(() => delegation(trees), [trees])
  const mx = useMemo(() => delegationMatrix(g.edges), [g])
  const [hover, setHover] = useState(null)  // {r, c}: delegator, delegatee names
  const hoverEdge = hover ? mx.cells[`${hover.r}\u0000${hover.c}`] : null
  if (!targets.length) return <div className="glass-card p-6 text-xs text-gray-500 font-mono text-center" data-testid="a2a-empty">No run in this window delegated to a subagent, so there is nothing to map.</div>
  return (
    <div className="glass-card p-3 space-y-3" data-testid="a2a-panel">
      <div className="flex items-center justify-between flex-wrap gap-2">
        <span className="text-[10px] font-mono text-gray-500">Delegator (rows) calls delegatee (columns) in the runs read</span>
        <Link to={topologyUrl(overallScope(win))} className="text-xs font-mono text-cyan-300 hover:underline">Open the topology graph →</Link>
      </div>
      {reading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Reading agent trees ({done} of {targets.length})…</div> : null}
      {error ? <div className="text-xs text-amber-300 font-mono">{error}</div> : null}
      {mx.rows.length ? (
        <div className="overflow-x-auto">
          <table className="text-[10px] font-mono border-separate" style={{ borderSpacing: 2 }}>
            <thead><tr><th className="text-left text-gray-500 pr-2">Delegator ↓ / delegatee →</th>{mx.cols.map(c => <th key={c} className="text-gray-400 font-normal px-1 max-w-[7rem] truncate" title={c}>{c}</th>)}</tr></thead>
            <tbody>
              {mx.rows.map(r => (
                <tr key={r}>
                  <td className="pr-2 text-gray-300 whitespace-nowrap">{r}</td>
                  {mx.cols.map(c => {
                    const e = mx.cells[`${r}\u0000${c}`]
                    return (
                      <td key={c} className="text-center" onMouseEnter={() => setHover({ r, c })}>
                        {e ? (
                          <button type="button" onFocus={() => setHover({ r, c })} onClick={() => navigate(idsUrl(e.runIds, win))} title={`${r} to ${c}: ${e.count} delegation(s), ${fmtUsd(e.cost)}${e.failed ? `, ${e.failed} failed` : ''}. Open the runs`}>
                            <HeatCell value={e.count} max={mx.max} label={`${r} to ${c}`}>{e.count}{e.failed ? '!' : ''}</HeatCell>
                          </button>
                        ) : <HeatCell value={0} max={mx.max} label={`${r} to ${c}`}>·</HeatCell>}
                      </td>
                    )
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : !reading ? <div className="text-xs text-gray-500 font-mono py-4 text-center">The subagent runs found have no recorded parent agent.</div> : null}
      <div className="text-[11px] font-mono text-gray-400 min-h-[2rem]" data-testid="a2a-detail" aria-live="polite">
        {hover ? (
          <>
            <strong className="text-white">{hover.r} calls {hover.c}.</strong>{' '}
            {hoverEdge ? `${hoverEdge.count} delegation${hoverEdge.count === 1 ? '' : 's'}, ${fmtUsd(hoverEdge.cost)}${hoverEdge.failed ? `, ${hoverEdge.failed} failed` : ''} in the runs read.` : 'No delegations in the runs read.'}
            {hover.r === hover.c ? ' Same agent.' : ''}
            <span className="text-gray-500"> New pair this week, not in its baseline: <NoData id="rsh-newpair" compact /></span>
          </>
        ) : 'Each cell is the number of delegations from the row agent to the column agent in the runs read.'}
      </div>
      <Legend title="Level, by delegations" max={mx.max} fmtMax={v => `${v} calls`} flagLine="no calls = level 0"
        flag={<span>pair not seen before this week: <NoData id="rsh-newpair" compact /></span>} />
      <div className="text-[10px] font-mono text-gray-500"><InfoTip label="How to read the matrix">Read across: who a row agent delegates to. Read down: who a column agent is asked by. Click a cell to open the runs behind it.</InfoTip> Calls over all runs of the window: <NoData id="rsh-a2a-window" compact /></div>
      <div className="text-[10px] text-gray-600 font-mono"><InfoTip label="What a cell counts">Cell = delegations (a number with ! includes failed subagents).</InfoTip> Read from the {targets.length} run(s) with the most subagents{withSubs > targets.length ? `; ${withSubs - targets.length} more not read` : ''}. <InfoTip label="What is not delegation">Side calls are not delegation.</InfoTip></div>
      <Guide answers="Which agent hands work to which, and how often." watch="One delegatee absorbing most calls, or failed hand-offs (!)."
        healthy={!g.edges.some(e => e.failed)} action={{ label: 'Open the runs of the busiest hand-off', to: g.edges[0] ? idsUrl(g.edges[0].runIds, win) : '/runs' }} />
    </div>
  )
}
