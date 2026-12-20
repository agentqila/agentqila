import React, { useEffect, useState } from 'react'
import useLoad from './useLoad'
import { Pill } from './Wf'
import { apiFetch } from '../../api'
import { fetchJson, errText } from '../../runsShared'
import * as c from '../../ds/evaluationCoverage'
import { pollWhileVisible } from '../../ds/polling'

const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed'
const TONE_BAR = { ok: 'border-emerald-400/30 bg-emerald-500/5 text-emerald-200', warn: 'border-amber-400/40 bg-amber-500/5 text-amber-200', neutral: 'border-white/10 text-gray-300' }

function Stat({ label, value, sub, tone }) {
  return (
    <div className="rounded border border-white/10 p-2 min-w-[7rem]">
      <div className="cc-text-label uppercase tracking-wide text-gray-500">{label}</div>
      <div className={`text-lg font-mono ${tone === 'warn' ? 'text-amber-300' : 'text-gray-100'}`}>{value}</div>
      {sub ? <div className="cc-text-label text-gray-500">{sub}</div> : null}
    </div>
  )
}

// Settings > Evaluation > Pipeline: queue depth and age, time from run end to score, what was done and skipped (and why),
// today's spend against the ceiling, the workers and the reason they are paused. Counts and codes only, never content.
// `Retry failed` re-queues failed and dead-lettered jobs (workspace admin).
export default function PipelineStatus({ canEdit, poll = 10000, initial }) { // `initial` is a status body, for tests
  const [state, reload] = useLoad(() => fetchJson('/api/eval/pipeline/status'), [], { soft: null })
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  useEffect(() => {
    if (!poll) return undefined
    return pollWhileVisible(() => reload(), poll, { immediate: false })
  }, [poll])
  const st = initial || state.data
  if (state.error && !st) return <section className="glass-card p-4 text-xs text-amber-300" role="status" aria-label="Pipeline">Pipeline status could not be read: {state.error}</section>
  if (!st) return <section className="glass-card p-4 text-xs text-cyan-400 font-mono animate-pulse" aria-label="Pipeline">Loading pipeline status…</section>
  const q = st.queue || {}
  const t = st.time_to_score_s || {}
  const n = st.counts_24h || {}
  const sp = st.spend || {}
  const cap = sp.daily_cap_usd
  const pct = cap ? Math.min(100, Math.round(((sp.today_usd || 0) / cap) * 100)) : 0
  const tone = c.pipelineTone(st)
  const late = q.oldest_age_s != null && q.max_age_s && q.oldest_age_s > q.max_age_s
  const retry = async () => {
    setBusy(true); setNote('')
    try {
      const r = await apiFetch('/api/eval/pipeline/retry', { method: 'POST' })
      const j = await r.json().catch(() => null)
      setNote(r.ok ? `${j.requeued} job${j.requeued === 1 ? '' : 's'} queued again.` : ((j && (j.error || j.reason)) || `Refused (HTTP ${r.status})`))
      reload()
    } catch (e) { setNote(errText(e)) }
    setBusy(false)
  }

  return (
    <section className="glass-card p-4 space-y-3" aria-label="Pipeline" data-testid="pipeline-status">
      <div className="flex items-start justify-between gap-2 flex-wrap">
        <h3 className="text-sm font-bold text-white">Pipeline</h3>
        <div className="flex items-center gap-2">
          <Pill tone={st.workers && st.workers.paused ? 'warn' : st.workers && st.workers.running ? 'ok' : 'plain'}>
            Workers: {st.workers && st.workers.paused ? 'paused' : st.workers && st.workers.running ? 'running' : 'not running'}
          </Pill>
          <button type="button" className={BTN} disabled={!canEdit || busy || !st.retryable} onClick={retry}
            title={canEdit ? 'Queue the failed and given-up jobs again' : 'Needs workspace admin and the config privilege'}>Retry failed{st.retryable ? ` (${st.retryable})` : ''}</button>
        </div>
      </div>
      <p className={`rounded border px-2 py-1.5 text-xs ${TONE_BAR[tone]}`} role="status" data-testid="pipeline-headline">{c.pipelineHeadline(st)}</p>
      {note ? <p className="cc-text-label text-gray-300" role="status">{note}</p> : null}
      <div className="flex gap-2 flex-wrap" data-testid="pipeline-stats">
        <Stat label="Queued" value={q.depth} sub={`${q.claimed || 0} being judged`} />
        <Stat label="Oldest waiting" value={c.ageText(q.oldest_age_s)} sub={`limit ${c.ageText(q.max_age_s)}`} tone={late ? 'warn' : ''} />
        <Stat label="Run end to score, median" value={c.ageText(t.p50)} sub={`target under ${t.target_p50_s || 60} s · ${t.n || 0} scored (24 h)`} tone={t.p50 != null && t.p50 > (t.target_p50_s || 60) ? 'warn' : ''} />
        <Stat label="Run end to score, 95th" value={c.ageText(t.p95)} />
        <Stat label="Scored (24 h)" value={n.done || 0} />
        <Stat label="Skipped (24 h)" value={n.skipped || 0} sub={n.skipped_budget ? `${n.skipped_budget} for budget` : ''} />
        <Stat label="Failed (24 h)" value={(n.failed || 0) + (n.dead || 0)} sub={n.dead ? `${n.dead} gave up` : ''} tone={(n.failed || n.dead) ? 'warn' : ''} />
      </div>
      <div className="space-y-1" data-testid="pipeline-spend">
        <div className="text-xs text-gray-300 font-mono">
          Spend today (UTC): ${(sp.today_usd || 0).toFixed(4)}{cap ? ` of $${cap.toFixed(2)} a day` : ' (no daily ceiling)'}{sp.monthly_cap_usd ? ` · month $${(sp.month_usd || 0).toFixed(2)} of $${sp.monthly_cap_usd.toFixed(2)}` : ''}
        </div>
        {cap ? <div className="h-1.5 rounded bg-white/10 max-w-xs" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100} aria-label="Spend against the daily ceiling"><div className={`h-1.5 rounded ${pct >= 100 ? 'bg-amber-400/70' : 'bg-cyan-400/60'}`} style={{ width: `${pct}%` }} /></div> : null}
      </div>
      {(st.reasons_24h || []).length ? (
        <table className="w-full text-xs text-gray-300" data-testid="pipeline-reasons">
          <caption className="text-left cc-text-label text-gray-500 pb-1">Not scored in the last 24 hours, by reason</caption>
          <tbody>
            {st.reasons_24h.map((r, i) => (
              <tr key={i} className="border-t border-white/5 align-top">
                <td className="py-1 pr-3 whitespace-nowrap text-gray-100">{c.STATE_LABEL[r.state] || r.state}</td>
                <td className="pr-3 text-gray-400">{r.reason || '-'}</td>
                <td className="text-right font-mono">{r.n}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      <p className="cc-text-label text-gray-500">Workers run inside the dashboard, never in the proxy&rsquo;s request path. {st.workers ? `Up to ${st.workers.concurrency} judge calls at once, ${st.workers.rate_limit_per_min} a minute.` : ''} A job that cannot be judged is recorded with its reason, never dropped.</p>
    </section>
  )
}
