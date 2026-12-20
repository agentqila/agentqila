import React, { useEffect, useRef, useState } from 'react'
import { apiFetch } from '../api'
import WorkflowHistory from './WorkflowHistory'
import InfoTip from './ds/InfoTip'

export const WORKBENCH_EMPTY = 'Choose two recorded requests to inspect context metadata. Content is not captured here.'
export const WORKBENCH_NO_DATA = 'No context comparison is available for these requests. Choose requests recorded in this workspace with context manifests enabled.'
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const findings = {
  candidate_improved_this_case: 'Candidate improved this case',
  candidate_regressed_this_case: 'Candidate regressed this case',
  no_observed_improvement: 'No observed improvement',
  incomplete: 'Experiment incomplete',
}
const n = (value) => typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString() : 'unknown'

// Presentation validation only: this does not rescore, certify or authorize an imported report.
export function reportForDisplay(value) {
  if (value?.schema !== 1 || !Object.hasOwn(findings, value?.summary?.finding) || !Array.isArray(value.trials)
    || value.trials.length > 40 || value.summary.promotion_allowed !== false
    || value.summary.independent_cases !== 1 || !/^[a-f0-9]{64}$/.test(value.summary.case_digest || '')
    || value.trials.some(r => !r || typeof r !== 'object' || !['baseline', 'candidate'].includes(r.arm)
      || !Number.isInteger(r.trial) || r.trial < 0 || r.trial > 19
      || ![null, 0, 1].includes(r.score))) {
    throw new Error('Unsupported local investigation report. Choose a workbench report from this adapter.')
  }
  return value
}

export function InvestigationReport({ report }) {
  const s = report.summary
  return <div className="space-y-3" data-testid="investigation-report">
    <p className="font-semibold">{findings[s.finding]}</p>
    <p>Baseline: {n(s.baseline_passed)} / {n(s.baseline_trials)} passed. Candidate: {n(s.candidate_passed)} / {n(s.candidate_trials)} passed.</p>
    <p className="text-amber-200">One independent case. Insufficient evidence for production promotion.</p>
    <p>Imported local report (not authenticated) <InfoTip label="About this report">Imported local report, supplied by the operator. Source history and reviewer identity are not authenticated. Model-call attempts are recorded by the local adapter; tool results come from fixtures.</InfoTip></p>
    <p>Source request (operator supplied): <code>{UUID.test(report.source_reference?.request_id || '') ? report.source_reference.request_id : 'not provided'}</code></p>
    <p className="break-all">Pinned case: <code>{s.case_digest}</code></p>
    <div className="overflow-x-auto"><table className="w-full text-left">
      <caption className="sr-only">Controlled trials for one local investigation case</caption>
      <thead><tr>{['Arm', 'Trial', 'Score', 'Model call attempts', 'Fixture calls', 'Latency (ms)', 'Input / output tokens', 'Status'].map(h => <th key={h} className="p-2">{h}</th>)}</tr></thead>
      <tbody>{report.trials.map((r, i) => <tr key={i}>
        <td className="p-2">{r.arm === 'baseline' ? 'Baseline' : r.arm === 'candidate' ? 'Candidate' : 'Unknown'}</td>
        <td className="p-2">{n(r.trial)}</td><td className="p-2">{n(r.score)}</td>
        <td className="p-2">{n(r.model_calls)}</td><td className="p-2">{n(r.fixture_calls)}</td>
        <td className="p-2">{n(r.latency_ms)}</td><td className="p-2">{n(r.prompt_tokens)} / {n(r.completion_tokens)}</td>
        <td className="p-2">{r.blocked_code ? 'Blocked; inspect the local report' : 'Completed'}</td>
      </tr>)}</tbody>
    </table></div>
  </div>
}

function CompilerReceipts({ side }) {
  const receipts = side?.compiler_receipts
  if (!receipts) return <span>Compiler pass receipts unavailable.</span>
  return <details><summary>Compiler: {receipts.origin}{receipts.reverted ? '; candidate reverted' : ''}</summary>
    <p>Accepted compiler passes (estimated) <InfoTip label="About compiler passes">Accepted compiler passes; counts are estimates. Other transformation stages are shown separately.</InfoTip></p>
    {receipts.passes.length ? <ul>{receipts.passes.map((r, i) => <li key={i}>
      {r.pass}: {n(r.before_tokens)} → {n(r.after_tokens)} tokens;
      {' '}{n(r.changed_nodes)} nodes changed, {n(r.removed_nodes)} removed
    </li>)}</ul> : <p>No accepted compiler passes recorded.</p>}
  </details>
}

function Diff({ data }) {
  if (!Array.isArray(data.rows)) return <p>{WORKBENCH_NO_DATA}</p>
  return <div className="space-y-3" data-testid="context-diff-result">
    <p className="font-semibold">{data.verdict}</p>
    <p>Delivery: A {data.outcome_a}; B {data.outcome_b}. Delivery does not measure task success.</p>
    <p>Diagnostic reproduction; tokens estimated <InfoTip label="About this comparison">Diagnostic reproduction, not exact replay. Token figures are estimates; content is not stored in these manifests.</InfoTip></p>
    <div className="overflow-x-auto"><table className="w-full text-left">
      <caption className="sr-only">Context units and estimated permitted versus sent tokens</caption>
      <thead><tr>{['Unit / kind', 'A permitted → sent (est.)', 'A action', 'B permitted → sent (est.)', 'B action', 'Suspected context problem'].map(h => <th className="p-2" key={h}>{h}</th>)}</tr></thead>
      <tbody>{data.rows.map((r, i) => <tr key={`${r.unit_id}-${i}`}>
        <td className="p-2 break-all">{r.position} / {r.kind}</td>
        <td className="p-2">{n(r.a?.est_tokens_before)} → {n(r.a?.est_tokens_after)}</td><td className="p-2">{r.a?.action || 'not recorded'}<CompilerReceipts side={r.a} /></td>
        <td className="p-2">{n(r.b?.est_tokens_before)} → {n(r.b?.est_tokens_after)}</td><td className="p-2">{r.b?.action || 'not recorded'}<CompilerReceipts side={r.b} /></td>
        <td className="p-2">{r.suspected ? 'Yes: B references a unit that was changed or removed' : 'No flag recorded'}</td>
      </tr>)}</tbody>
    </table></div>
    {['a', 'b'].map(side => <div key={side}><p>Request {side.toUpperCase()} transformation stages (estimated tokens)</p>
      {data[`stages_${side}`]?.length ? <ul>{data[`stages_${side}`].map((s, i) => <li key={i}>{s.component}: {s.action}, {n(s.tokens_before)} → {n(s.tokens_after)}</li>)}</ul> : <p>No stage deltas recorded for this request.</p>}
    </div>)}
    {data.notes?.map((note, i) => <p key={i}>{note}</p>)}
  </div>
}

export default function WorkbenchInvestigation({ initialB = '', autoPrevious = false }) {
  const [a, setA] = useState('')
  const [b, setB] = useState(initialB)
  const [state, setState] = useState({ status: 'empty' })
  const [report, setReport] = useState(null)
  const [fileError, setFileError] = useState('')
  const abort = useRef(null)
  const fileRevision = useRef(0)
  useEffect(() => () => { abort.current?.abort(); fileRevision.current += 1 }, [])
  const invalidate = () => { abort.current?.abort(); setState({ status: 'empty' }) }
  const readComparison = async url => {
    abort.current?.abort()
    const controller = new AbortController()
    abort.current = controller
    setState({ status: 'loading' })
    try {
      const response = await apiFetch(url, { signal: controller.signal })
      if (!response.ok) throw new Error('read failed')
      const data = await response.json()
      if (!controller.signal.aborted) {
        if (UUID.test(data.request_a || '')) setA(data.request_a)
        if (UUID.test(data.request_b || '')) setB(data.request_b)
        setState({ status: 'ready', data })
      }
    } catch {
      if (!controller.signal.aborted) setState({ status: 'error' })
    }
  }
  useEffect(() => {
    if (autoPrevious && UUID.test(initialB)) readComparison(`/api/context-diff/previous?${new URLSearchParams({ request_id: initialB })}`)
  }, [autoPrevious, initialB])
  const compare = event => {
    event.preventDefault()
    if (!UUID.test(a.trim()) || !UUID.test(b.trim())) { invalidate(); setState({ status: 'invalid' }); return }
    readComparison(`/api/context-diff?${new URLSearchParams({ a: a.trim(), b: b.trim() })}`)
  }
  const importReport = async (event) => {
    const file = event.target.files?.[0]
    const revision = ++fileRevision.current
    setFileError(''); setReport(null)
    if (!file) return
    if (file.size > 4 * 1024 * 1024) { setFileError('Choose a report smaller than 4 MiB.'); return }
    try {
      const parsed = reportForDisplay(JSON.parse(await file.text()))
      if (revision === fileRevision.current) setReport(parsed)
    } catch {
      if (revision === fileRevision.current) setFileError('Could not read this report. Choose a JSON report created by cc-workbench run.')
    }
  }
  return <><section className="glass-card p-4 space-y-4 cc-text-body" data-testid="workbench-investigation" aria-label="Context investigation">
    <h2 className="font-semibold flex items-center gap-2">Investigate a context failure <InfoTip label="About Investigate a context failure">Inspect what changed, then test one hypothesis with a reviewed local case.</InfoTip></h2>
    <form onSubmit={compare} className="flex flex-wrap gap-3 items-end">
      <label>Baseline request A<input className="block bg-gray-900 border border-gray-600 rounded p-2" value={a} onChange={e => { invalidate(); setA(e.target.value) }} placeholder="Request UUID" /></label>
      <label>Suspected request B<input className="block bg-gray-900 border border-gray-600 rounded p-2" value={b} onChange={e => { invalidate(); setB(e.target.value) }} placeholder="Request UUID" /></label>
      <button className="border border-cyan-700 rounded p-2" type="submit" disabled={state.status === 'loading'}>Compare context</button>
    </form>
    <div aria-live="polite">
      {state.status === 'empty' && <p>{WORKBENCH_EMPTY}</p>}
      {state.status === 'invalid' && <p>Enter two valid request UUIDs, then compare again.</p>}
      {state.status === 'loading' && <p>Loading context metadata…</p>}
      {state.status === 'error' && <p>Could not read context metadata. Check workspace access and try Compare context again.</p>}
      {state.status === 'ready' && <Diff data={state.data} />}
    </div>
    <details><summary className="cursor-pointer">Test the hypothesis with a local investigation</summary>
      <div className="space-y-3 pt-3">
        <p>Open the generated <code>*.workbench-report.json</code> below. <InfoTip label="About local workbench reports">Use <code>cc-workbench prepare</code>, <code>review</code> and <code>run</code> with authorized redacted test content. The local adapter changes one preserved context unit and uses fixture tools. It cannot reconstruct content from metadata or authorize a production release. The file stays in this browser and is not uploaded.</InfoTip></p>
        <label>Local experiment report<input type="file" accept="application/json,.json" className="block pt-2" onChange={importReport} /></label>
        {fileError && <p role="alert">{fileError}</p>}
        {report && <InvestigationReport report={report} />}
      </div>
    </details>
  </section><WorkflowHistory /></>
}
