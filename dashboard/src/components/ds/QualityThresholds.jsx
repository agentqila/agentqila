import React, { useState } from 'react'
import useLoad from './useLoad'
import { Pill } from './Wf'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import * as q from '../../ds/qualityTrends'

const FIELD = 'bg-transparent border border-white/20 rounded px-2 py-1 text-xs text-gray-100 disabled:opacity-50'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed'
const SOURCE = { agent: "this agent's own value", workspace: 'the workspace default', default: 'nothing set' }

async function put(body) {
  const r = await apiFetch('/api/settings/evaluation/quality', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let j = null
  try { j = await r.json() } catch (_) { j = null }
  return { ok: r.ok, status: r.status, body: j }
}

// Settings > Evaluation > Quality thresholds: per metric a floor, a drop margin and a minimum sample, for the workspace and,
// optionally, for one agent (an agent's own value beats the workspace default). The server (Rust) validates and decides.
export default function QualityThresholds() {
  const [state, reload] = useLoad(() => fetchJson('/api/settings/evaluation/quality'), [], { soft: null })
  const [agents] = useLoad(() => fetchJson('/api/eval/production?hours=720').then(b => [...new Set((b.groups || []).map(g => g.agent).filter(Boolean))].sort()), [], { soft: [] })
  const [scope, setScope] = useState('')
  const [draft, setDraft] = useState({})
  const [windowDraft, setWindowDraft] = useState('')
  const [errors, setErrors] = useState([])
  const [busy, setBusy] = useState(false)
  const view = state.data
  if (state.error && !view) return <section className="glass-card p-4 text-xs text-amber-300" role="status" aria-label="Quality thresholds">Quality thresholds could not be read: {state.error}</section>
  if (!view) return <section className="glass-card p-4 text-xs text-cyan-400 font-mono animate-pulse" aria-label="Quality thresholds">Loading quality thresholds…</section>

  const can = !!view.can_edit
  const win = windowDraft || view.window
  const rows = q.scopeRows(view, scope, draft)
  const problem = q.draftProblem(view, draft)
  const changed = q.hasChanges(view, draft, win)
  const scopes = [...new Set([...(agents.data || []), ...Object.keys(view.agents || {})])].sort()
  const edit = (metric, k, val) => { setDraft(d => ({ ...d, [scope]: { ...(d[scope] || {}), [metric]: { ...((d[scope] || {})[metric] || {}), [k]: val } } })); setErrors([]) }
  const apply = async () => {
    setBusy(true); setErrors([])
    const r = await put(q.draftBody(view, draft, win))
    setBusy(false)
    if (r.ok) { setDraft({}); setWindowDraft(''); reload(); return }
    setErrors((r.body && (r.body.errors || [r.body.error])) || [`Refused (HTTP ${r.status})`])
  }

  return (
    <section className="glass-card p-4 space-y-3" aria-label="Quality thresholds" data-testid="quality-thresholds">
      <div>
        <h3 className="text-sm font-bold text-white">Quality thresholds</h3>
        <p className="text-xs text-gray-300 mt-1">Be told when quality drops, before users complain. A <b>floor</b> is the lowest acceptable share; a <b>drop margin</b> is how far a metric may fall against the equal window before it
          (and the trailing 28 days) before it counts as degraded. Nothing alerts on fewer than the minimum sample; it says &ldquo;not enough data&rdquo; instead. An alert needs two evaluations in a row.</p>
      </div>
      <div className="flex items-center gap-3 flex-wrap text-xs text-gray-300">
        <label className="inline-flex items-center gap-2">Applies to
          <select aria-label="Threshold scope" className={FIELD} value={scope} onChange={e => setScope(e.target.value)}>
            <option value="">Workspace default</option>
            {scopes.map(a => <option key={a} value={a}>Agent: {a}{(view.agents || {})[a] ? ' (own values)' : ''}</option>)}
          </select>
        </label>
        <label className="inline-flex items-center gap-2">Window
          <select aria-label="Comparison window" className={FIELD} value={win} disabled={!can} onChange={e => { setWindowDraft(e.target.value); setErrors([]) }}>
            {(view.windows || ['24h', '7d', '30d']).map(w => <option key={w} value={w}>Last {w}</option>)}
          </select>
        </label>
        {scope ? <Pill tone="info">An agent&apos;s own value beats the workspace default</Pill> : null}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-xs text-gray-200" data-testid="threshold-table">
          <thead><tr className="text-left cc-text-label text-gray-400"><th className="py-1 pr-2 font-normal">Watch</th><th className="pr-2 font-normal">Metric</th>
            <th className="pr-2 font-normal">Floor (%)</th><th className="pr-2 font-normal">Drop margin (points)</th><th className="pr-2 font-normal">Minimum sample</th><th className="font-normal">Value comes from</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.metric} className="border-t border-white/10" data-testid={`threshold-${r.metric}`}>
                <td className="py-1 pr-2"><input type="checkbox" aria-label={`Watch ${r.label}`} checked={r.enabled} disabled={!can} onChange={e => edit(r.metric, 'enabled', e.target.checked)} /></td>
                <td className="pr-2">{r.label}<span className="block cc-text-label text-gray-500">{r.kind === 'proportion' ? 'share of calls' : 'average score'}</span></td>
                <td className="pr-2"><input type="number" aria-label={`${r.label} floor`} className={`${FIELD} w-20`} min="0" max="100" step="1" placeholder={scope ? q.shareToPct(r.workspace.floor) : 'none'}
                  value={r.floor} disabled={!can || !r.enabled} onChange={e => edit(r.metric, 'floor', e.target.value)} /></td>
                <td className="pr-2"><input type="number" aria-label={`${r.label} drop margin`} className={`${FIELD} w-20`} min="1" max="50" step="1" placeholder={String(Math.round((view.default_margin || 0.1) * 100))}
                  value={r.margin} disabled={!can || !r.enabled} onChange={e => edit(r.metric, 'margin', e.target.value)} /></td>
                <td className="pr-2"><input type="number" aria-label={`${r.label} minimum sample`} className={`${FIELD} w-20`} min="5" max="10000" step="1" placeholder={String(view.default_min_n || 30)}
                  value={r.min_n} disabled={!can || !r.enabled} onChange={e => edit(r.metric, 'min_n', e.target.value)} /></td>
                <td className="cc-text-label text-gray-400">{r.enabled ? SOURCE[r.source] || r.source : 'not watched'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" className={BTN} disabled={!can || busy || !changed || !!problem} onClick={apply}>Save thresholds</button>
        {changed ? <button type="button" className={BTN} onClick={() => { setDraft({}); setWindowDraft(''); setErrors([]) }}>Discard</button> : null}
        {!can ? <span className="cc-text-label text-gray-400">Changing this needs workspace admin and the config privilege.</span> : null}
        {problem && changed ? <span className="cc-text-label text-amber-300" role="status">{problem}</span> : null}
        {view.updated_at ? <span className="cc-text-label text-gray-500">Last changed {view.updated_at.slice(0, 16).replace('T', ' ')} UTC by {view.updated_by}</span> : null}
      </div>
      {errors.length ? <ul className="text-xs text-red-300 list-disc pl-5" role="alert" data-testid="threshold-errors">{errors.map(e => <li key={e}>{e}</li>)}</ul> : null}
    </section>
  )
}
