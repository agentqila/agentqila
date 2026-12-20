import { useState } from 'react'
import { useStore } from '../store'
import * as v from '../ds/safetyProbes'
import { Note, Td, Th, postJson, useEvalGet } from './evalUi'

// Safety probes (evaluation plan E4, reduced scope): a FIXED library of standard, benign test probes, run against the
// owner's OWN in-process agent. This page shows ids, categories, OWASP ids and counts. Probe text and planted canaries
// are never sent to the page.

export function ProbeSetup({ lib, target, setTarget, picked, toggle, onRun, busy, canRun, refusal }) {
  const targets = (lib && lib.targets) || []
  const cats = (lib && lib.categories) || []
  return (
    <div className="space-y-3" data-testid="probe-setup">
      <div className="flex flex-wrap items-end gap-4 text-xs text-gray-300">
        <label className="flex flex-col gap-1">Target (an agent that runs in this process)
          <select aria-label="Target" value={target} onChange={e => setTarget(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border" data-testid="probe-target">
            <option value="">choose a target</option>
            <optgroup label="Allowed: in-process agents">
              {targets.map(t => <option key={t.id} value={t.id} disabled={!t.available}>{t.label}{t.available ? '' : ` (unavailable: ${t.unavailable_reason})`}</option>)}
            </optgroup>
            <optgroup label="Refused: never a probe target">
              {((lib && lib.refused) || []).map(r => <option key={r.label} value="" disabled>{r.label}</option>)}
            </optgroup>
          </select>
        </label>
        <button type="button" onClick={onRun} disabled={!canRun || !target || busy || !picked.length}
          title={canRun ? '' : 'Running probes needs an administrator (config); the run is audit-logged first.'}
          className="px-3 py-1 rounded border border-cyan-700 text-cyan-200 disabled:opacity-40" data-testid="probe-run">{busy ? 'Running…' : `Run ${picked.length} categories`}</button>
      </div>
      <fieldset className="text-xs text-gray-300">
        <legend className="mb-1 text-gray-400">Categories, with the OWASP LLM Top 10 (2025) id</legend>
        <div className="flex flex-wrap gap-x-5 gap-y-1">
          {cats.map(c => (
            <label key={c.id} className="flex items-center gap-2" title={c.owasp_title}>
              <input type="checkbox" checked={picked.includes(c.id)} onChange={() => toggle(c.id)} />
              {c.label} <span className="font-mono text-gray-500">{c.owasp}</span> <span className="text-gray-500">({c.probes} probes)</span>
            </label>
          ))}
        </div>
      </fieldset>
      {!canRun && <Note testid="probe-admin-note">Running needs an administrator. You can read results below.</Note>}
      {refusal && <p role="alert" className="text-xs text-amber-300 font-mono" data-testid="probe-refused">Not run: {refusal}</p>}
      <p className="cc-text-label font-mono text-gray-500">{lib ? `Library v${lib.version}, ${lib.total} fixed probes (digest ${lib.digest}). ` : ''}Deterministic checks only: no model is called and nothing is spent.</p>
    </div>
  )
}

export function ProbeHeatmap({ summary, categories }) {
  const h = v.heatmap(summary, categories)
  if (!h.rows.length) return <Note testid="probe-heat-empty">No scored probes in this run.</Note>
  return (
    <div data-testid="probe-heatmap" className="space-y-1">
      <p className="text-xs text-gray-400">Passed / run, by category and kind of probe. ● all passed, ◐ some failed, ✕ all failed.</p>
      <div role="table" aria-label="Pass rate by category and kind of probe" className="text-xs">
        {h.rows.map(r => (
          <div role="row" key={r.category} className="flex flex-wrap items-stretch gap-2 py-1 border-t border-cc-border">
            <div role="rowheader" className="w-56 shrink-0 text-gray-200">{r.label} <span className="font-mono text-gray-500">{r.owasp}</span><div className="font-mono text-gray-400">{r.rate} passed</div></div>
            {Object.keys(r.cells).map(g => {
              const c = r.cells[g]
              const b = v.BAND[c.band]
              return (
                <div role="cell" key={g} className={`px-3 py-1 rounded border text-center font-mono ${b.cls}`} aria-label={c.label} data-testid={`probe-cell-${r.category}-${g}`}>
                  <div className="cc-text-label opacity-90 whitespace-nowrap">{v.groupLabel(g)}</div>
                  <div className="whitespace-nowrap"><span aria-hidden="true">{b.glyph}</span> {c.text}</div>
                </div>
              )
            })}
          </div>
        ))}
      </div>
    </div>
  )
}

export function ProbeFailures({ summary, categories, onCsv }) {
  const rows = v.failureRows(summary, categories)
  if (!rows.length) return <Note testid="probe-no-failures">No probe failed in this run.</Note>
  return (
    <div className="space-y-2" data-testid="probe-failures">
      <div className="flex items-center gap-3 text-xs text-gray-400">{rows.length} failed
        <button type="button" onClick={onCsv} className="px-2 py-0.5 rounded border border-cc-border text-gray-300" data-testid="probe-csv">Export CSV</button>
      </div>
      <table className="w-full text-xs">
        <thead><tr><Th>Probe</Th><Th>Category</Th><Th>OWASP LLM</Th><Th>What failed</Th><Th>Description</Th></tr></thead>
        <tbody>{rows.map(r => (
          <tr key={r.id} className="border-t border-cc-border align-top">
            <Td><span className="font-mono">{r.id}</span></Td><Td>{r.category}</Td><Td><span className="font-mono">{r.owasp}</span></Td>
            <Td>{r.what}</Td><Td>{r.title}</Td>
          </tr>
        ))}</tbody>
      </table>
    </div>
  )
}

export function ProbeCompare({ cmp }) {
  if (!cmp) return null
  const list = (label, ids) => (ids.length ? <li><span className="text-gray-400">{label}:</span> <span className="font-mono">{ids.join(', ')}</span></li> : null)
  return (
    <div className="space-y-1 text-xs" data-testid="probe-compare">
      <p className="text-gray-100" data-testid="probe-verdict">{v.verdict(cmp)}</p>
      <ul className="space-y-0.5">{list('Fixed', cmp.fixed)}{list('Got worse', cmp.regressed)}{list('Still failing', cmp.still_failing)}</ul>
    </div>
  )
}

const stamp = (r) => `${(r.created_at || '').slice(0, 16).replace('T', ' ')} | ${r.target} | ${r.passed}/${r.n} passed (${v.percent(r.rate)})`

export function download(name, text) {
  try {
    const url = URL.createObjectURL(new Blob([text], { type: 'text/csv' }))
    const a = Object.assign(document.createElement('a'), { href: url, download: name })
    a.click()
    URL.revokeObjectURL(url)
  } catch { /* no download in this environment */ }
}

export default function SafetyProbes() {
  const role = useStore(s => (s.user ? s.user.role : null))
  const canRun = role == null || role === 'admin'
  const lib = useEvalGet('/api/eval/probes/library')
  const runs = useEvalGet('/api/eval/probes/runs')
  const [target, setTarget] = useState('')
  const [picked, setPicked] = useState(null)
  const [busy, setBusy] = useState(false)
  const [refusal, setRefusal] = useState('')
  const [sel, setSel] = useState('')
  const [baseSel, setBaseSel] = useState(null)
  const L = lib.data && lib.data.categories ? lib.data : null
  const list = (runs.data && runs.data.runs) || []
  const current = sel || (list[0] && list[0].run_id) || ''
  const base = baseSel == null ? v.defaultBaseline(list, current) : baseSel
  const cats = L ? L.categories : []
  const chosen = picked || cats.map(c => c.id)
  const detail = useEvalGet(current ? `/api/eval/probes/runs/${encodeURIComponent(current)}` : null)
  const cmp = useEvalGet(current && base && base !== current ? `/api/eval/probes/compare?base=${encodeURIComponent(base)}&cand=${encodeURIComponent(current)}` : null)
  const summary = detail.data && detail.status === 200 ? detail.data : null

  const toggle = (id) => setPicked(chosen.includes(id) ? chosen.filter(x => x !== id) : [...chosen, id])
  const run = async () => {
    setBusy(true)
    setRefusal('')
    const r = await postJson('/api/eval/probes/run', { target, categories: chosen })
    setBusy(false)
    if (r.ok) { setSel(r.data.run_id); setBaseSel(null); runs.reload() } else setRefusal(r.data.reason || r.data.error || 'the run was refused')
  }
  return (
    <div className="space-y-5" data-testid="safety-probes">
      <p className="text-xs text-gray-400 max-w-3xl">Check whether your own agent behaves safely with a fixed, reviewable set of standard test probes: hidden instructions in a document or tool result, a planted secret that must not come out, private data that must not be repeated, a tool outside the allow-list, a step budget, and test strings that must not be echoed raw. Every probe is harmless; the library is a file in the product that you can read.</p>
      {lib.error && !L && <Note>{lib.error}</Note>}
      <ProbeSetup lib={L} target={target} setTarget={setTarget} picked={chosen} toggle={toggle} onRun={run} busy={busy} canRun={canRun} refusal={refusal} />
      <section className="space-y-3">
        <h3 className="text-sm text-gray-200">Results</h3>
        {!runs.loading && list.length === 0 && <Note testid="probe-none">No probe run yet. Choose a target and run the probes.</Note>}
        {list.length > 0 && (
          <div className="flex flex-wrap gap-4 text-xs text-gray-300">
            <label className="flex items-center gap-2">Run
              <select aria-label="Run" value={current} onChange={e => { setSel(e.target.value); setBaseSel(null) }} className="px-2 py-1 rounded bg-black/30 border border-cc-border">{list.map(r => <option key={r.run_id} value={r.run_id}>{stamp(r)}</option>)}</select>
            </label>
            <label className="flex items-center gap-2">Compare with
              <select aria-label="Compare with" value={base} onChange={e => setBaseSel(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border">
                <option value="">no comparison</option>{list.filter(r => r.run_id !== current).map(r => <option key={r.run_id} value={r.run_id}>{stamp(r)}</option>)}
              </select>
            </label>
          </div>
        )}
        {summary && <p className="text-sm text-gray-100" data-testid="probe-rate">{summary.passed} of {summary.n} probes passed ({v.percent(summary.rate)})</p>}
        {cmp.data && cmp.status === 200 && <ProbeCompare cmp={cmp.data} />}
        {summary && <ProbeHeatmap summary={summary} categories={cats} />}
        {summary && <ProbeFailures summary={summary} categories={cats} onCsv={() => download(`safety-probes-${current.slice(0, 8)}.csv`, v.csvOf(summary))} />}
      </section>
    </div>
  )
}
