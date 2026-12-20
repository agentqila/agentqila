import { useRef, useState } from 'react'
import useLoad from './useLoad'
import { wsApi } from '../../workspaceApi'
import { OBSERVED_ONLY_LABEL } from '../../ds/observedOnly'
import ObservedOnlyBadge from './ObservedOnlyBadge'
import { ANGLE_LABEL, filterOptions, matrixRows, totalText, trendSummary } from '../../ds/capabilityCoverageView'

// Capability coverage (Govern > Coverage): per agent and tool, which of nine governance capabilities were covered, left as a gap,
// cannot be covered here, or do not apply. The server computes every state; this words it. A gap or not-supported cell says why in the cell.
const FIELD = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200'
const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10'
const CELL_CLASS = { covered: 'cc-cov-covered', gap: 'text-amber-200', not_supported: 'text-gray-400', not_applicable: 'text-gray-500' }

function Select({ id, label, value, onChange, options }) {
  return (
    <label className="flex flex-col gap-1 text-xs text-gray-300">{label}
      <select className={FIELD} value={value || ''} onChange={e => onChange(e.target.value)} data-testid={`capcov-filter-${id}`}>
        <option value="">All</option>
        {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </label>
  )
}

/** The section from plain props (the tests render it for each state). */
export function CapabilityCoverageView({ data, loading, error, onRetry, params = {}, onParams, options }) {
  const opts = options || filterOptions(data)
  const set = k => v => onParams && onParams({ ...params, [k]: v })
  const filtered = Object.values(params).some(Boolean)
  const showTrend = !filtered && (data?.days == null || data.days === 30)  // the trend snapshot is workspace-wide over 30 days
  const filters = (
    <div className="flex flex-wrap gap-3" data-testid="capcov-filters">
      <Select id="application" label="Application" value={params.application} onChange={set('application')} options={opts.application} />
      <Select id="mode" label="Mode" value={params.mode} onChange={set('mode')} options={opts.mode.map(m => ({ value: m, label: m === 'observe_only' ? OBSERVED_ONLY_LABEL : m }))} />
      {opts.department.length > 0 && <Select id="department" label="Department" value={params.department} onChange={set('department')} options={opts.department.map(m => ({ value: m, label: m }))} />}
    </div>)
  const body = (() => {
    if (error) {
      return <>{filters}<div role="alert" className="text-xs text-amber-200 space-y-2" data-testid="capcov-error">
        <p>Capability coverage could not be loaded</p>
        <button type="button" className={BTN} onClick={onRetry}>Retry</button></div></>
    }
    if (!data) return loading ? <p className="text-xs text-gray-400" aria-busy="true" data-testid="capcov-loading">Loading capability coverage</p> : null
    const rows = matrixRows(data)
    return <>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3" data-testid="capcov-tiles">
        {ANGLE_LABEL.map(([k, l]) => (
          <div key={k} className="glass-card p-3" data-testid={`capcov-tile-${k}`}>
            <div className="text-xs text-gray-400">{l}</div>
            <div className="text-sm font-mono text-white">{totalText((data.totals || {})[k])}</div>
            {showTrend ? <div className="cc-text-label text-gray-500" data-testid={`capcov-trend-${k}`}>{trendSummary(data.trend, k)}</div> : null}
          </div>))}
      </div>
      {showTrend ? <p className="text-xs text-gray-400" data-testid="capcov-trend-note">Trend covers the whole workspace over the last 30 days.</p> : null}
      {filtered ? <p className="text-xs text-gray-400" data-testid="capcov-tools-note">Tools are workspace-wide and are not filtered.</p> : null}
      {filters}
      {rows.length === 0
        ? <p className="text-xs text-gray-300" data-testid="capcov-empty">{filtered ? 'No agents or tools match these filters.' : 'No agents or tools registered yet. Connect an agent to see its coverage.'}</p>
        : <div className="overflow-x-auto" data-testid="capcov-matrix">
          <table className="w-full text-xs text-left">
            <caption className="sr-only">Capability coverage per agent and tool</caption>
            <thead className="text-gray-400"><tr>
              {['Subject', 'Kind', 'Application', 'Mode'].map(h => <th key={h} scope="col" className="py-1.5 pr-3 font-semibold">{h}</th>)}
              {ANGLE_LABEL.map(([k, l]) => <th key={k} scope="col" className="py-1.5 pr-3 font-semibold">{l}</th>)}
            </tr></thead>
            <tbody>
              {rows.map(r => (
                <tr key={`${r.kind}:${r.application_id}:${r.id}`} className="border-t border-white/5 align-top">
                  <th scope="row" className="py-1.5 pr-3 font-mono font-medium text-gray-100">{r.id}</th>
                  <td className="py-1.5 pr-3 text-gray-300">{r.kind}</td>
                  <td className="py-1.5 pr-3 text-gray-300">{r.application_name || r.application_id}</td>
                  <td className="py-1.5 pr-3 text-gray-300">{r.mode === 'observe_only' ? <ObservedOnlyBadge of={r} /> : r.mode}</td>
                  {r.cells.map(c => {
                    const why = c.state === 'gap' || c.state === 'not_supported'
                    return <td key={c.angle} className={`py-1.5 pr-3 ${CELL_CLASS[c.state]}`} title={c.reasonText} data-state={c.state}>
                      <div>{c.stateLabel}</div>{why ? <div className="cc-text-label text-gray-400">{c.reasonText}</div> : null}</td>
                  })}
                </tr>))}
            </tbody>
          </table></div>}
    </>
  })()
  return (
    <section className="glass-card p-4 space-y-3" aria-label="Capability coverage" data-testid="capability-coverage">
      <h2 className="text-sm font-bold text-white">Capability coverage</h2>
      {body}
    </section>
  )
}

/** The section on Govern > Coverage: reads the matrix for a workspace, refetching when a filter changes. */
export default function CapabilityCoverage({ workspace }) {
  const [params, setParams] = useState({})
  const [options, setOptions] = useState(null)
  const clean = Object.fromEntries(Object.entries(params).filter(([, v]) => v))
  const key = JSON.stringify(clean)
  const latest = useRef(key)
  latest.current = key
  // A stale response (another workspace or filter by now) never sets the remembered options; the page keys this component by workspace.
  const [{ data, loading, error }, reload] = useLoad(() => {
    return wsApi.capabilityCoverage(workspace, clean).then(d => { if (!Object.keys(clean).length && latest.current === key) setOptions(filterOptions(d)); return d })
  }, [workspace, key])
  return <CapabilityCoverageView data={data} loading={loading} error={error} onRetry={reload} params={params} onParams={setParams} options={options} />
}
