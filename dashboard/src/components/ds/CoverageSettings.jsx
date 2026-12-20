import React, { useEffect, useState } from 'react'
import useLoad from './useLoad'
import ConfirmDialog from './ConfirmDialog'
import { Pill } from './Wf'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import * as c from '../../ds/evaluationCoverage'

const FIELD = 'bg-transparent border border-white/20 rounded px-2 py-1 text-xs text-gray-100 disabled:opacity-50'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed'
const LBL = 'grid grid-cols-[13rem_1fr] gap-3 items-center text-xs text-gray-300 py-1'

async function put(body) {
  const r = await apiFetch('/api/settings/evaluation/coverage', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let j = null
  try { j = await r.json() } catch (_) { j = null }
  return { ok: r.ok, status: r.status, body: j }
}

function Field({ label, hint, children }) {
  return (
    <label className={LBL}>
      <span>{label}{hint ? <span className="block cc-text-label text-gray-500">{hint}</span> : null}</span>
      <span className="flex items-center gap-2 flex-wrap">{children}</span>
    </label>
  )
}

// Settings > Evaluation > Coverage: how much of the finished traffic is judged (off, a sample, a budget, everything), which
// metrics, an override per metric (never wider than the workspace), the spend ceilings and the live estimate. The server (Rust)
// validates, estimates and refuses with exact reasons; this form only carries the values.
export default function CoverageSettings({ initial }) { // `initial` ({view, draft, confirm}) renders a given state, for tests
  const [draft, setDraft] = useState((initial && initial.draft) || {})
  const [preview, setPreview] = useState(null)
  const [state, reload] = useLoad(() => fetchJson('/api/settings/evaluation/coverage'), [], { soft: null })
  const [errors, setErrors] = useState([])
  const [busy, setBusy] = useState(false)
  const [confirm, setConfirm] = useState(!!(initial && initial.confirm))
  const view = initial ? initial.view : state.data
  const changes = view ? c.draftChanges(view, draft) : {}
  const key = JSON.stringify(changes)
  useEffect(() => {
    if (!view || key === '{}') { setPreview(null); return undefined }
    let live = true
    const t = setTimeout(() => {
      fetchJson(`/api/settings/evaluation/coverage?preview=${encodeURIComponent(key)}`).then(b => { if (live) setPreview(b) }).catch(() => { if (live) setPreview(null) })
    }, 300)
    return () => { live = false; clearTimeout(t) }
  }, [key, !!view])
  if (state.error && !view) return <section className="glass-card p-4 text-xs text-amber-300" role="status" aria-label="Coverage">Coverage settings could not be read: {state.error}</section>
  if (!view) return <section className="glass-card p-4 text-xs text-cyan-400 font-mono animate-pulse" aria-label="Coverage">Loading coverage settings…</section>

  const shown = preview || view
  const items = c.itemsByName(view)
  const cur = c.current(shown, draft)
  const can = !!view.can_edit
  const locked = n => !can || !!(items[n] && items[n].locked)
  const set = (n, v) => { setDraft(d => ({ ...d, [n]: v })); setErrors([]) }
  const mode = cur.coverage_mode
  const selected = c.selectedMetrics(cur)
  const problem = c.draftProblem(shown, draft)
  const est = shown.estimate || {}
  const NEEDS_CEILING = 'Evaluating every run needs a spend ceiling'
  const all = Object.keys(changes).length ? (shown.errors || []) : []
  const refusals = all.filter(r => !r.startsWith(NEEDS_CEILING)) // the no-ceiling case is answered by the confirmation below
  const askConfirm = mode === 'all' && !c.hasCeiling(cur) && all.length > refusals.length
  const changed = Object.keys(changes).length > 0
  const apply = async (extra) => {
    setBusy(true); setErrors([])
    const r = await put({ values: { ...changes, ...(extra || {}) } })
    setBusy(false)
    if (r.ok) { setDraft({}); setPreview(null); reload(); return true }
    setErrors((r.body && (r.body.errors || [r.body.error])) || [`Refused (HTTP ${r.status})`])
    return false
  }
  const save = () => (c.needsConfirm(shown, draft) ? setConfirm(true) : apply())
  const setSelected = (id, on) => set('coverage_metrics', (on ? [...selected, id] : selected.filter(x => x !== id)).join(','))
  const rows = shown.metrics || []

  return (
    <section className="glass-card p-4 space-y-3" aria-label="Coverage" data-testid="coverage-settings">
      <div>
        <h3 className="text-sm font-bold text-white">Coverage</h3>
        <p className="text-xs text-gray-300 mt-1">How much of your finished runs is evaluated by a judge, within about a minute of finishing. Privacy still decides what is eligible:
          Sealed and Encrypted content, clients that store no content and runs without the evidence a metric needs are skipped and cost nothing.</p>
      </div>
      <Field label="Evaluate" hint={mode === 'all' ? 'Needs a ceiling or a confirmation' : null}>
        <select aria-label="Coverage mode" className={FIELD} value={mode} disabled={locked('coverage_mode')} onChange={e => set('coverage_mode', e.target.value)}>
          {c.MODES.map(m => <option key={m} value={m}>{c.MODE_LABEL[m]}</option>)}
        </select>
        {items.coverage_mode && items.coverage_mode.locked ? <Pill tone="warn" title="An environment variable sets this">Set by environment variable</Pill> : null}
      </Field>
      <p className="cc-text-label text-gray-400 -mt-1" data-testid="mode-text">{c.MODE_TEXT[mode]}</p>

      {mode === 'sample' ? (
        <div className="space-y-1" data-testid="sample-controls">
          <Field label="Sample rate" hint="Percent of finished runs, 0 to 100">
            <input type="number" aria-label="Sample rate" className={`${FIELD} w-24`} min="0" max="100" step="0.5" value={cur.coverage_sample_rate} disabled={locked('coverage_sample_rate')} onChange={e => set('coverage_sample_rate', e.target.value)} />
          </Field>
          <Field label="At least per agent a day" hint="So a quiet agent is still seen">
            <input type="number" aria-label="Minimum per agent" className={`${FIELD} w-24`} min="0" max="1000" step="1" value={cur.min_per_agent} disabled={locked('min_per_agent')} onChange={e => set('min_per_agent', e.target.value)} />
          </Field>
          <Field label="Failed or errored runs">
            <select aria-label="Always include failed runs" className={FIELD} value={cur.always_include_failed} disabled={locked('always_include_failed')} onChange={e => set('always_include_failed', e.target.value)}>
              <option value="on">Always include them</option><option value="off">Treat like any other run</option>
            </select>
          </Field>
        </div>
      ) : null}

      {mode !== 'off' ? (
        <div className="space-y-1" data-testid="budget-controls">
          <Field label={mode === 'budget' ? 'Budget per day, USD' : 'Spend ceiling per day, USD'} hint="Per UTC day. Empty: none">
            <input type="number" aria-label="Daily amount" className={`${FIELD} w-28`} min="0" step="0.25" value={cur.budget_daily_usd} disabled={locked('budget_daily_usd')} onChange={e => set('budget_daily_usd', e.target.value)} />
          </Field>
          <Field label={mode === 'budget' ? 'Budget per month, USD' : 'Spend ceiling per month, USD'} hint="Per UTC month. Empty: none">
            <input type="number" aria-label="Monthly amount" className={`${FIELD} w-28`} min="0" step="1" value={cur.budget_monthly_usd} disabled={locked('budget_monthly_usd')} onChange={e => set('budget_monthly_usd', e.target.value)} />
          </Field>
          {mode === 'budget' ? (
            <Field label="When money is short, evaluate" hint="The rest is recorded as skipped for budget">
              <select aria-label="Budget priority" className={FIELD} value={cur.budget_priority} disabled={locked('budget_priority')} onChange={e => set('budget_priority', e.target.value)}>
                {(shown.priorities || Object.keys(c.PRIORITY_LABEL)).map(p => <option key={p} value={p}>{c.PRIORITY_LABEL[p] || p}</option>)}
              </select>
            </Field>
          ) : null}
          {mode === 'all' && !c.hasCeiling(cur) && cur.no_ceiling_confirmed === 'on' ? <p className="cc-text-label text-amber-300">Running without a ceiling, confirmed at an estimate of ${cur.no_ceiling_ack_usd} a day.</p> : null}
        </div>
      ) : null}

      <div className="overflow-x-auto" data-testid="metric-table">
        <table className="w-full text-xs text-gray-300">
          <caption className="sr-only">Metrics and their coverage</caption>
          <thead><tr className="text-left text-gray-500 border-b border-white/10">
            <th className="py-1 pr-2 font-normal">On</th><th className="pr-3 font-normal">Metric</th><th className="pr-3 font-normal">Needs</th>
            <th className="pr-3 font-normal">Coverage</th><th className="pr-3 font-normal">Rate %</th><th className="font-normal text-right">Calls</th>
          </tr></thead>
          <tbody>
            {rows.map(m => {
              const ov = c.parseOverrides(cur.metric_overrides)[m.id] || {}
              const on = selected.includes(m.id)
              const choices = c.overrideChoices(shown, mode)
              return (
                <tr key={m.id} className="border-b border-white/5 align-top">
                  <td className="py-1.5 pr-2"><input type="checkbox" aria-label={`Evaluate ${m.label}`} checked={on} disabled={locked('coverage_metrics') || mode === 'off'} onChange={e => setSelected(m.id, e.target.checked)} /></td>
                  <td className="pr-3"><div className="text-gray-100">{m.label}</div><div className="cc-text-label text-gray-500 max-w-xs">{m.note}</div></td>
                  <td className="pr-3 cc-text-label text-gray-400">{(m.needs || []).map(k => c.EVIDENCE_LABEL[k] || k).join(', ')}</td>
                  <td className="pr-3">
                    <select aria-label={`Coverage of ${m.label}`} className={FIELD} value={ov.coverage || 'inherit'} disabled={locked('metric_overrides') || !on || mode === 'off'}
                      onChange={e => set('metric_overrides', c.withOverride(cur.metric_overrides, m.id, { coverage: e.target.value }))}>
                      {choices.map(o => <option key={o} value={o}>{c.OVERRIDE_LABEL[o]}</option>)}
                    </select>
                  </td>
                  <td className="pr-3">
                    {ov.coverage === 'sample' ? (
                      <input type="number" aria-label={`Sample rate of ${m.label}`} className={`${FIELD} w-20`} min="0" max={mode === 'sample' ? cur.coverage_sample_rate : 100} step="0.5" value={ov.sample_rate ?? ''}
                        disabled={locked('metric_overrides')} onChange={e => set('metric_overrides', c.withOverride(cur.metric_overrides, m.id, { coverage: 'sample', sample_rate: e.target.value }))} />
                    ) : <span className="text-gray-600">-</span>}
                  </td>
                  <td className="text-right font-mono">{m.calls}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
        <p className="cc-text-label text-gray-500 mt-1">A metric can be narrowed, never widened beyond the workspace coverage. Groundedness is scored by the faithfulness check: one pass feeds both.</p>
      </div>

      <details className="text-xs text-gray-300">
        <summary className="cursor-pointer text-gray-400">Workers and limits</summary>
        <div className="mt-1 space-y-1">
          <Field label="Parallel judge calls" hint="1 to 16">
            <input type="number" aria-label="Parallel judge calls" className={`${FIELD} w-20`} min="1" max="16" step="1" value={cur.worker_concurrency} disabled={locked('worker_concurrency')} onChange={e => set('worker_concurrency', e.target.value)} />
          </Field>
          <Field label="Judge calls per minute" hint="Always applied">
            <input type="number" aria-label="Calls per minute" className={`${FIELD} w-20`} min="1" max="600" step="1" value={cur.rate_limit_per_min} disabled={locked('rate_limit_per_min')} onChange={e => set('rate_limit_per_min', e.target.value)} />
          </Field>
          <Field label="Skip old low-priority jobs after" hint="Seconds in the queue; recorded, never dropped">
            <input type="number" aria-label="Backlog age limit" className={`${FIELD} w-24`} min="60" max="86400" step="60" value={cur.queue_max_age_s} disabled={locked('queue_max_age_s')} onChange={e => set('queue_max_age_s', e.target.value)} />
          </Field>
        </div>
      </details>

      <div className="rounded border border-white/10 p-2 text-xs" data-testid="estimate" aria-live="polite">
        {est.error ? <span className="text-amber-300">{est.error}</span> : mode === 'off' ? <span className="text-gray-300">Nothing is evaluated, so nothing is spent.</span> : (
          <>
            <div className="text-gray-100 font-semibold">{est.headline}</div>
            <div className="text-gray-400 mt-0.5">From {shown.traffic ? `${Math.round(shown.traffic.runs_per_day)} finished runs a day and ${shown.traffic.basis}` : 'recent traffic'}, the {shown.price && shown.price.model} price
              ({shown.price && shown.price.known ? `${shown.price.in_per_mtok} in / ${shown.price.out_per_mtok} out per million tokens` : 'not known'}) and about {Math.round(est.jobs_per_day || 0)} evaluations a day.
              A call that would need more than {(shown.max_prompt_tokens || 100000).toLocaleString('en-US')} prompt tokens is skipped as too large, never billed at a higher tier.</div>
          </>
        )}
      </div>

      {refusals.length ? <ul className="text-xs text-amber-300 list-disc pl-5" data-testid="refusals" aria-label="Why this cannot be saved yet">{refusals.map(r => <li key={r}>{r}</li>)}</ul> : null}
      {askConfirm ? <p className="cc-text-label text-amber-300" data-testid="ask-confirm">With no spend ceiling you will be asked to confirm, after reading the estimate above.</p> : null}
      {shown.not_running_because && !changed ? <p className="text-xs text-amber-300" data-testid="not-running">Not running now: {shown.not_running_because}</p> : null}
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" className={BTN} disabled={!can || busy || !changed || !!problem || refusals.length > 0} onClick={save}>Save coverage</button>
        {changed ? <button type="button" className={BTN} onClick={() => { setDraft({}); setErrors([]); setPreview(null) }}>Discard</button> : null}
        {!can ? <span className="cc-text-label text-gray-400">Changing this needs workspace admin and the config privilege.</span> : null}
        {problem && changed ? <span className="cc-text-label text-amber-300" role="status">{problem}</span> : null}
      </div>
      {errors.length ? <ul className="text-xs text-red-300 list-disc pl-5" role="alert" data-testid="coverage-errors">{errors.map(e => <li key={e}>{e}</li>)}</ul> : null}

      {confirm ? (
        <ConfirmDialog title={c.hasCeiling(cur) ? 'Evaluate every run?' : 'Evaluate every run with no spend ceiling?'} confirmLabel={c.hasCeiling(cur) ? 'Evaluate every run' : 'I have read the estimate: no ceiling'} danger={!c.hasCeiling(cur)}
          body={<div className="space-y-2" data-testid="coverage-confirm">{c.confirmLines(shown, draft).map(l => <p key={l.k}><span className="font-semibold text-white">{l.k}: </span>{l.t}</p>)}</div>}
          onConfirm={async () => { if (!(await apply(c.hasCeiling(cur) ? null : c.noCeilingValues(shown)))) throw new Error('Not saved: see the reasons under the form') }}
          onClose={() => setConfirm(false)} />
      ) : null}
    </section>
  )
}
