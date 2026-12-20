import React, { useEffect, useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import { num, fetchJson, errText, sendJson, guardLimitRows, guardStripActions, guardActionConfirm, fmtWhen, fmtGuardValue, staleNote, runTabUrl, HEALTH_COLORS } from '../../runsShared'
import { groupGuardEvents, limitScale } from '../../ds/guardGroups'
import { ratioShort, topGroup, topGroupLine } from '../../ds/runSummary'
import { heldBadgeText, heldForRun, stripActionsFor } from '../../ds/runGuard'
import useDebugProbe from './useDebugProbe'

const TONE = { ok: HEALTH_COLORS.series, warn: '#d9a400', critical: HEALTH_COLORS.critical, muted: HEALTH_COLORS.muted }
/* Status is never color alone: warn / critical meters also carry a word. */
const TONE_WORD = { warn: 'over warn', critical: 'blocking', muted: 'off' }
const SHORT = { session_usd: 'Spend', subagent_usd: 'Subagent spend', session_turns: 'Turns' }

/* Run page Guard strip (GET /api/runs/{id}/guard): limits used by this run's session, its guard warnings, and
   Stop / Resume (POST / DELETE /api/guard/stops, each after a confirmation). Refreshes on live events. */
export default function GuardStrip({ runId, run = null, familyIds = [], onData }) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [state, setState] = useState({ data: null, error: null })
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const [tick, setTick] = useState(0)
  const probe = useDebugProbe(10000)
  useEffect(() => {
    let dead = false
    fetchJson(`/api/runs/${runId}/guard`)
      .then((d) => { if (!dead) { setState({ data: d, error: null }); if (onData) onData(d) } })
      .catch((e) => { if (!dead) setState((c) => ({ data: c.data, error: errText(e) })) })
    return () => { dead = true }
  }, [runId, debounced, tick])
  const d = state.data
  if (!d) return state.error ? <div className="text-[11px] text-gray-500 font-mono">Guard: {state.error}</div> : null
  const act = async (a) => {
    const { target, stop } = a
    if (!(await askConfirm({ title: stop ? 'Stop this run?' : 'Resume this run?', body: guardActionConfirm(a), confirmLabel: stop ? 'Stop run' : 'Resume run', danger: !!stop }))) return
    setBusy(true)
    setActionError('')
    const p = stop ? sendJson('/api/guard/stops', 'POST', { run_id: target }) : sendJson(`/api/guard/stops/${target}`, 'DELETE')
    p.then(() => setTick((t) => t + 1)).catch((e) => setActionError(errText(e))).finally(() => setBusy(false))
  }
  const ro = !!d.read_only
  const btn = 'px-3 py-1.5 rounded-lg border border-white/10 text-gray-200 hover:text-white disabled:opacity-40'
  const top = topGroupLine(topGroup(groupGuardEvents(d.events)))
  return (
    <section className="glass-card px-4 py-3 space-y-3 text-xs" aria-label="Guard">
      <div className="flex flex-wrap items-center gap-x-8 gap-y-3">
        <Link to="/guard" className="text-sm font-bold text-white hover:text-cyan-300">Guard</Link>
        {guardLimitRows(d.limits).map((l) => {
          const sc = limitScale(l)
          const ratio = sc ? ratioShort(sc, fmtGuardValue(l.unit, num(l.warn))) : ''
          return (
            <div key={l.scope} className="flex-1 basis-44 min-w-40" title={`${l.label}: ${l.text}${l.next ? ` (${l.next})` : ''}`}>
              <div className="flex justify-between gap-2">
                <span className="text-gray-400">{SHORT[l.scope] || l.scope}</span>
                <span className="text-white tabular-nums">
                  {sc ? fmtGuardValue(l.unit, num(l.used)) : l.text}
                  {ratio ? <span data-testid={`ratio-${l.scope}`} className="text-amber-300"> · {ratio}</span> : null}
                  {TONE_WORD[l.tone] && !ratio ? <span className={l.tone === 'critical' ? 'text-red-300' : l.tone === 'warn' ? 'text-amber-300' : 'text-gray-500'}> · {TONE_WORD[l.tone]}</span> : null}
                  {l.tone === 'critical' && ratio ? <span className="text-red-300"> · {TONE_WORD.critical}</span> : null}
                </span>
              </div>
              <span className="relative block h-1.5 bg-white/10 rounded-full mt-2" role="meter" aria-label={l.label}
                aria-valuemin={0} aria-valuemax={100} aria-valuenow={l.pct}>
                <span className="block h-1.5 rounded-full" style={{ width: `${sc ? sc.fillPct : l.pct}%`, background: TONE[l.tone] }} />
                {sc ? <span data-testid={`warn-marker-${l.scope}`} className="absolute -top-0.5 w-0.5 h-2.5 bg-gray-200" style={{ left: `${sc.markerPct}%` }} /> : null}
              </span>
            </div>
          )
        })}
        <span className="whitespace-nowrap text-gray-400">
          <span className={num(d.blocks) ? 'text-red-300 font-semibold' : num(d.warnings) ? 'text-amber-300 font-semibold' : ''}>{num(d.warnings)} warning{num(d.warnings) === 1 ? '' : 's'}</span> · {num(d.blocks)} block{num(d.blocks) === 1 ? '' : 's'}
        </span>
        {heldBadgeText(probe.state, heldForRun(probe.paused, new Set([runId, ...familyIds]))) ? (
          <span className={`whitespace-nowrap ${heldForRun(probe.paused, new Set([runId, ...familyIds])) ? 'text-amber-300 font-semibold' : 'text-gray-400'}`} data-testid="guard-held" title="Requests of this run held by debug mode">
            {heldBadgeText(probe.state, heldForRun(probe.paused, new Set([runId, ...familyIds])))}
          </span>
        ) : null}
        {d.stopped ? <span className="text-red-300">stopped</span> : null}
        <span className="ml-auto flex gap-2">
          {stripActionsFor(guardStripActions(d), run, heldForRun(probe.paused, new Set([runId, ...familyIds]))).map((a) => (
            <button key={a.label} disabled={busy || ro || a.disabled} aria-disabled={busy || ro || !!a.disabled} onClick={() => act(a)}
              title={a.disabled ? a.reason : ro ? 'dashboard is read-only' : ''} className={btn}>{a.label}</button>
          ))}
        </span>
      </div>
      {top ? (
        <div className="border-t border-white/10 pt-3 flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="guard-top-group">
          <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${top.block ? 'bg-red-500/20 text-red-300' : 'bg-amber-500/20 text-amber-300'}`}>{top.block ? 'Block' : 'Warn'}</span>
          <span className="text-gray-100" title={top.predicted ? 'Predicted before the response was sent. The cache may still have been hit.' : undefined}>{top.title} <span className="text-gray-400">×{top.count}{top.predicted ? ' · predicted' : ''}</span></span>
          <span className="text-gray-500">last {fmtWhen(top.last)}</span>
          <Link to={runTabUrl(runId, 'warnings')} className="ml-auto text-cyan-300 hover:text-cyan-200">All warnings →</Link>
        </div>
      ) : null}
      {actionError ? <div className="text-red-400">{actionError}</div> : null}
      {state.error ? <div className="text-gray-500">{staleNote(state.error)}</div> : null}
    </section>
  )
}
