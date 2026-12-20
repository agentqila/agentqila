import React, { useEffect, useState } from 'react'
import RecordedEvaluations from '../RecordedEvaluations'
import { arr, num, fmtWhen, fetchJson, errText } from '../../runsShared'
import useTableFilter from '../ds/TableFilter'
import { hallucinationText } from '../../ds/evalHonesty'
import { ReadinessVersions } from '../ds/Readiness'
import RunEvaluationJobs from './RunEvaluationJobs'
import useRunJson from './useRunJson'
import { indexNodes, chipView, TONE_CLASS } from '../../ds/runSignals'

const score = (v) => (v === null || v === undefined ? '-' : String(v))

// The run's quality signal (mean retention score of the requests a lossy compression step rewrote): the same number as the quality chip of the
// Overview timeline, from GET /api/runs/{id}/signals; n/a when no request was rewritten.
function QualitySignal({ runId }) {
  const sig = useRunJson(runId, `/api/runs/${encodeURIComponent(runId)}/signals`)
  const [showAll, setShowAll] = useState(false)
  const nodes = indexNodes(sig.data)
  const defs = (sig.data && sig.data.definitions) || {}
  const agent = nodes.get('agent')
  if (!agent || !agent.signals) return sig.error ? <div className="glass-card p-4 text-xs text-gray-500 font-mono">Quality signal unavailable for this run.</div> : null
  const v = chipView('quality', agent.signals.quality, defs)
  const scored = [...nodes.values()].filter((n) => /^turn:/.test(n.id) && n.signals && n.signals.quality && n.signals.quality.has_data)
  // Only the turns that lost something are listed (worst first); the rest are one count, not a wall of 1.00.
  const lossy = scored.filter((n) => Number(n.signals.quality.value) < 0.995).sort((a, b) => Number(a.signals.quality.value) - Number(b.signals.quality.value))
  const clean = scored.length - lossy.length
  const turns = showAll ? lossy : lossy.slice(0, 12)
  const since = sig.data && sig.data.quality_since ? new Date(sig.data.quality_since).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : ''
  const noneScored = !agent.signals.quality.has_data
  return (
    <div className="glass-card p-4 space-y-2" data-testid="run-quality-signal">
      <div className="flex items-center gap-3 flex-wrap">
        <h3 className="text-sm font-bold text-white">Quality signal (retention)</h3>
        <span className="font-mono text-lg text-white" aria-label={v.aria}><span aria-hidden="true" className={TONE_CLASS[v.tone]}>{v.glyph}</span> {v.text}</span>
      </div>
      <div className="cc-text-meta text-gray-400 font-mono">{v.title || 'No request of this run was rewritten by a lossy compression step.'}</div>
      <div className="cc-text-meta text-gray-500 font-mono" data-testid="quality-since">
        {noneScored ? `Nothing to score: retention is measured only for requests since ${since || 'it was switched on'}; older requests were stored with a placeholder 1.00 and are left out.` : `Scored since ${since}; older requests carried a placeholder 1.00 and are left out. ${scored.length} turn(s) scored: ${clean} lost nothing, ${lossy.length} lost something.`}
      </div>
      {turns.length ? (
        <ul className="flex flex-wrap gap-2 cc-text-meta font-mono text-gray-300">
          {turns.map((n) => { const c = chipView('quality', n.signals.quality, defs); return <li key={n.id} className="px-1.5 rounded border border-white/10" title={c.title}><span className={TONE_CLASS[c.tone]} aria-hidden="true">{c.glyph}</span> {n.id.replace('turn:', 'turn ')} {c.text}</li> })}
        </ul>
      ) : null}
      {lossy.length > 12 ? <button type="button" className="cc-text-meta font-mono text-cyan-300 hover:underline" onClick={() => setShowAll(!showAll)}>{showAll ? 'Show the worst 12' : `Show all ${lossy.length} turns that lost something`}</button> : null}
    </div>
  )
}

export default function RunQualityTab({ runId }) {
  const [state, setState] = useState({ runId: null, data: null, error: null })
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/quality`)
      .then((x) => { if (!dead) setState({ runId, data: x, error: null }) })
      .catch((e) => { if (!dead) setState({ runId, data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [runId])
  const cur = state.runId === runId ? state : { data: null, error: null }
  const f = useTableFilter(arr(cur.data && cur.data.ask_first), ['mode', 'action', e => e.questions, e => (e.turn_seq == null ? '' : String(e.turn_seq)), e => fmtWhen(e.time)], { noun: 'check' })
  if (cur.error) return <div className="text-xs text-red-400 font-mono">{cur.error}</div>
  const d = cur.data
  if (!d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const prompts = Object.entries(d.prompts || {})
  const ev = d.evaluations || {}
  return (
    <div className="space-y-4">
      <QualitySignal runId={runId} />
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        {!prompts.length ? <div className="glass-card p-4 text-xs text-gray-500 font-mono">No scored prompts for this run (prompt scoring off, or not scored yet).</div> : null}
        {prompts.map(([kind, p]) => (
          <div key={kind} className="glass-card p-4 space-y-2">
            <div className="flex items-center justify-between">
              <div className="text-sm font-bold text-white capitalize">{kind} prompt</div>
              <div className="text-xl font-mono text-cyan-300">{score(p.overall)}</div>
            </div>
            <div className="text-[10px] text-gray-500 font-mono">{num(p.tokens)} tokens · {num(p.versions_in_run)} version(s) in this run</div>
            <div className="text-[11px] text-gray-400 line-clamp-3">{p.text_preview}</div>
            <ul className="text-[11px] font-mono text-gray-300 space-y-0.5">
              {Object.entries(p.dimensions || {}).map(([dim, v]) => (
                <li key={dim}>{dim}: {score(v && v.score)}{arr(v && v.findings).length ? ` · ${arr(v.findings).length} finding(s)` : ''}</li>
              ))}
            </ul>
          </div>
        ))}
      </div>
      <RunEvaluationJobs runId={runId} />
      <RecordedEvaluations evaluations={d.outcome_evaluations || []} />
      <div className="glass-card p-4 text-xs font-mono text-gray-300">
        Response evaluations: {num(ev.count)}{ev.count ? ` · avg ${score(ev.avg_overall)} · worst ${score(ev.min_overall)} · groundedness ${score(ev.avg_groundedness)} · relevancy ${score(ev.avg_relevancy)} · hallucination ${hallucinationText(ev.avg_hallucination)}` : ''}
      </div>
      <div className="glass-card p-4 overflow-x-auto" data-testid="run-readiness">
        <h3 className="text-sm font-bold text-white mb-3">Readiness</h3>
        <ReadinessVersions list={d.readiness} />
      </div>
      <div className="glass-card p-4 overflow-x-auto">
        <h3 className="text-sm font-bold text-white mb-3">Ask-first checks</h3>
        {!arr(d.ask_first).length ? <div className="text-xs text-gray-500 font-mono">None for this run.</div> : (
          <>
          {f.bar ? <div className="mb-2">{f.bar}</div> : null}
          <table className="w-full text-xs font-mono">
            <thead><tr className="text-gray-500 text-left border-b border-white/5">
              <th className="py-1 pr-3">When</th><th className="pr-3">Turn</th><th className="pr-3">Mode</th><th className="pr-3">Action</th>
              <th className="pr-3 text-right">P(ambiguous)</th><th className="pr-3 text-right">Clarity</th><th>Questions</th>
            </tr></thead>
            <tbody>
              {f.shown.map((e, i) => (
                <tr key={i} className="border-b border-white/5 text-gray-300">
                  <td className="py-1.5 pr-3 whitespace-nowrap">{fmtWhen(e.time)}</td><td className="pr-3">{e.turn_seq ?? '-'}</td>
                  <td className="pr-3">{e.mode}</td><td className="pr-3">{e.action}</td>
                  <td className="pr-3 text-right">{e.p_ambiguous === null || e.p_ambiguous === undefined ? '-' : num(e.p_ambiguous).toFixed(2)}</td>
                  <td className="pr-3 text-right">{score(e.clarity)}</td><td>{arr(e.questions).join(' · ')}</td>
                </tr>
              ))}
            </tbody>
          </table>
          </>
        )}
      </div>
    </div>
  )
}
