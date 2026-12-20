import React, { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import Guide from '../ds/Guide'
import NoData from '../ds/NoData'
import { HeatCell } from '../ds/Heat'
import useRunJson from './useRunJson'
import useDebugProbe from './useDebugProbe'
import { arr, runTabUrl } from '../../runsShared'
import { capRows, nextShown } from '../../ds/viewCap'
import { HEAT_METRICS, HEAT_ROW_CAP, buildHeat, cellText, cellTurnsQuery, heatGuide } from '../../ds/runHeat'
import { HEAT_HINT, bucketHead, cellDetail, drillText, heatHeadline, heatLegend, heldRowIds, legendTitle, rowTotal } from '../../ds/runHeatView'

const clock = (ms) => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })

/* Heatmap tab: rows = the run's agents (/agents), columns = time buckets from the request timestamps (/requests).
   Fetched only while this tab is open. A cell shows its level digit (0-4); hover or focus shows its detail, click pins it and
   offers the Turns view filtered to that agent and time range. H marks an agent with a request held in debug mode right now
   (shown on its latest window). Anomaly flags are not recorded yet (NoData in the legend). */
export default function RunHeatTab({ runId }) {
  const agents = useRunJson(runId, `/api/runs/${runId}/agents`)
  const reqs = useRunJson(runId, `/api/runs/${runId}/requests`)
  const probe = useDebugProbe()
  const [metric, setMetric] = useState('activity')
  const [pin, setPin] = useState(null)      // {row, col}
  const [hover, setHover] = useState(null)  // {row, col}
  const [shownRows, setShownRows] = useState(HEAT_ROW_CAP)
  const heat = useMemo(() => (agents.data && reqs.data ? buildHeat(arr(reqs.data.requests), arr(agents.data.agents)) : null),
    [agents.data, reqs.data])
  const heldIds = useMemo(() => heldRowIds(probe.paused), [probe.paused])
  const err = (!agents.data && agents.error) || (!reqs.data && reqs.error)
  if (err) return <div className="text-xs text-red-400 font-mono">{err}</div>
  if (!heat) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading heatmap…</div>
  const m = HEAT_METRICS.find((x) => x.id === metric)
  const g = heatGuide(metric, heat)
  const cap = capRows(heat.rows, shownRows)
  const at = (p) => (p && heat.rows[p.row] && heat.rows[p.row].cells[p.col] ? { row: heat.rows[p.row], cell: heat.rows[p.row].cells[p.col] } : null)
  const picked = at(pin)
  const shown = at(hover) || picked
  const hotCell = (() => {
    if (g.healthy || !heat.max[metric]) return null
    for (const r of heat.rows) { const c = r.cells.find((x) => x[metric] === heat.max[metric]); if (c) return { row: r, cell: c } }
    return null
  })()
  const turnsTo = (x) => runTabUrl(runId, 'turns', cellTurnsQuery(x.row, x.cell))
  const heldNow = probe.state === 'ok' ? probe.paused.filter((h) => heat.rows.some((r) => r.id === h.run_id)).length : null
  const lastCol = heat.buckets.length - 1
  const det = shown ? cellDetail(shown.row, shown.cell) : null
  return (
    <div className="space-y-3">
      <div className="glass-card p-3">
        <div className="text-sm text-gray-200" data-testid="heat-headline">{heatHeadline(heat, { heldNow })}</div>
        <div className="mt-2 flex flex-wrap items-center gap-3 text-[11px] font-mono text-gray-400">
          <span>Colour by</span>
          <div role="group" aria-label="Heatmap colour" className="flex gap-1">
            {HEAT_METRICS.map((x) => (
              <button key={x.id} type="button" aria-pressed={metric === x.id} onClick={() => setMetric(x.id)}
                className={`px-2 py-0.5 rounded ${metric === x.id ? 'bg-cyan-500/20 text-cyan-300' : 'hover:text-white'}`}>{x.label}</button>
            ))}
          </div>
          <span>cell = {m.unit} per time bucket</span>
        </div>
        <Guide answers={g.answers} watch={g.watch} healthy={g.healthy}
          action={hotCell ? { label: `Open the hottest cell in Turns (${hotCell.row.label}, ${clock(hotCell.cell.start)})`, to: turnsTo(hotCell) } : null} />
      </div>
      {!heat.buckets.length || !heat.rows.length ? (
        <div className="glass-card p-4 text-xs text-gray-500 font-mono text-center">No requests recorded for this run yet.</div>
      ) : (
        <div className="glass-card p-3 overflow-x-auto">
          <h3 className="text-sm font-bold text-white mb-2">Who did what, when</h3>
          <table className="text-xs font-mono" aria-label="Heatmap of agents by time. Each cell shows its level 0 to 4.">
            <thead>
              <tr className="text-gray-500 text-left">
                <th className="py-1 pr-3 font-normal">Agent</th>
                {heat.buckets.map((b, i) => {
                  const h = bucketHead(heat.buckets, i)
                  return (
                    <th key={i} className="px-0.5 font-normal text-[9px] whitespace-nowrap" title={`${clock(b.start)} to ${clock(b.end)}`}>
                      {h.date ? <div className="text-gray-300 font-bold">{h.date}</div> : null}{h.time}
                    </th>
                  )
                })}
                <th className="pl-2 font-normal text-right">Total</th>
              </tr>
            </thead>
            <tbody>
              {cap.rows.map((r, ri) => {
                const heldRow = heldIds.has(r.id)
                return (
                  <tr key={r.id} data-testid="heat-row">
                    <th scope="row" className="py-0.5 pr-3 text-left font-normal text-gray-300 max-w-[14rem] truncate" title={r.label}>{r.label}</th>
                    {r.cells.map((c, ci) => {
                      const isPin = !!pin && pin.row === ri && pin.col === ci
                      const isHeld = heldRow && ci === lastCol
                      const lvlLabel = `${r.label}, ${clock(c.start)}: ${cellText(metric, c)} ${m.unit}${isHeld ? '. A request of this agent is held in debug mode now.' : ''}`
                      return (
                        <td key={ci} className="px-0.5 py-0.5">
                          <button type="button" onClick={() => setPin({ row: ri, col: ci })} aria-pressed={isPin}
                            onMouseEnter={() => setHover({ row: ri, col: ci })} onMouseLeave={() => setHover(null)}
                            onFocus={() => setHover({ row: ri, col: ci })} onBlur={() => setHover(null)}
                            className={`rounded focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${isPin ? 'ring-2 ring-cyan-300' : isHeld ? 'ring-2 ring-white' : ''}`}>
                            <HeatCell value={c[metric]} max={heat.max[metric]} label={lvlLabel} />
                            {isHeld ? <span className="sr-only"> held in debug mode</span> : null}
                          </button>
                          {isHeld ? <div className="text-[9px] text-center text-white font-bold" title="A request of this agent is held in debug mode right now (shown on its latest window)">H</div> : null}
                        </td>
                      )
                    })}
                    <td className="pl-2 text-right text-white font-bold whitespace-nowrap" data-testid="heat-total">{rowTotal(r, metric)}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
          {cap.hidden > 0 ? (
            <button type="button" onClick={() => setShownRows(nextShown)} className="mt-2 text-[11px] font-mono text-cyan-300 hover:underline">Show more ({cap.hidden} more agents)</button>
          ) : null}
          <div className="mt-3 text-[11px] font-mono text-gray-400 min-h-[2.5rem]" data-testid="heat-detail" aria-live="polite">
            {det ? (
              <>
                <strong className="text-white">{det.head}</strong> {det.body}
                {shown.row.live || heldIds.has(shown.row.id) ? <span className="text-gray-500"> {shown.row.live ? '(live) ' : ''}</span> : null}
                {heldIds.has(shown.row.id) && shown.cell === shown.row.cells[lastCol] ? <span className="text-amber-300"> Held in debug mode now.</span> : null}
                {pin && shown === picked ? ' Pinned.' : ''}
                {' '}<span className="text-gray-500">Flagged as an anomaly: <NoData id="run-anomaly-flag" compact /></span>
                {shown.cell.activity
                  ? <> · <Link to={turnsTo(shown)} className="text-cyan-300 hover:underline" data-testid="heat-drill">{drillText(shown.row)}</Link></>
                  : <span className="text-gray-600"> · nothing to open</span>}
              </>
            ) : (
              <>Hover or focus a cell. Colour shows {m.label.toLowerCase()}; the number in each cell is its level from 0 to 4. <Link to={runTabUrl(runId, 'turns')} className="text-cyan-300 hover:underline">{drillText(null)}</Link></>
            )}
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[10px] font-mono text-gray-500" data-testid="heat-legend">
            <span className="text-gray-400">{legendTitle(metric)}</span>
            {heatLegend(metric, heat).map((l) => (
              <span key={l.n} className="inline-flex items-center gap-1">
                <span className="inline-flex w-5 h-5 items-center justify-center rounded" style={{ background: l.bg, color: l.fg }}>{l.n}</span>{l.text}
              </span>
            ))}
            <span className="inline-flex items-center gap-1"><span className="inline-flex w-5 h-5 items-center justify-center rounded ring-2 ring-white text-white font-bold">H</span>request held in debug mode</span>
            <span>(live) = still running, can be paused</span>
            <span>flagged as an anomaly (Suspected): <NoData id="run-anomaly-flag" compact /></span>
          </div>
          <div className="mt-2 text-[10px] font-mono text-gray-500">{HEAT_HINT}</div>
          {heat.unattributed ? <div className="text-[10px] font-mono text-gray-500">{heat.unattributed} request{heat.unattributed === 1 ? '' : 's'} could not be placed on an agent row.</div> : null}
          {reqs.data && reqs.data.truncated ? <div className="text-[10px] font-mono text-amber-300">Very large run: only the latest requests are drawn, so the headline and totals cover those.</div> : null}
          <div className="mt-2 text-[10px] font-mono text-gray-500">Past holds are not marked on the cells: <NoData id="rt-held-history" compact /></div>
        </div>
      )}
    </div>
  )
}
