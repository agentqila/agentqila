import React, { useState } from 'react'
import { fetchJson, sendJson } from '../../runsShared'
import useLoad from '../ds/useLoad'
import InfoTip from '../ds/InfoTip'
import NoData from '../ds/NoData'
import LoadNotes from '../ds/LoadNotes'
import ConfirmDialog from '../ds/ConfirmDialog'
import { useIsAdmin, MANAGE_REASON } from '../ds/Wf'
import { useTableFilter } from '../ds/TableFilter'
import { featureModel } from '../../ds/qualityMonitor'

const TH = 'pb-1 pr-3 font-normal text-left text-[10px] uppercase text-gray-500'

function History({ rows }) {
  const f = useTableFilter(rows, ['date', 'status'], { noun: 'night' })
  if (!rows.length) {
    return <div className="text-[11px] font-mono text-gray-500" data-testid="qm-history-empty">No nightly result yet. Run scripts/quality_nightly.py on the proxy host (docs/ci.md) and its history file appears here.</div>
  }
  return (
    <div className="space-y-2">
      {f.bar}
      <table className="w-full text-[11px] font-mono" data-testid="qm-history">
        <thead><tr><th className={TH}>Night</th><th className={TH}>Result</th><th className={TH}>Offline gate</th><th className={TH}>Real run</th><th className={TH}>Spend</th></tr></thead>
        <tbody>
          {f.shown.map((h) => (
            <tr key={h.date + h.status + h.spend} className={`border-t border-white/5 ${h.bad ? 'text-red-300' : 'text-gray-300'}`}>
              <td className="py-1 pr-3">{h.date}</td><td className="pr-3">{h.status}</td><td className="pr-3">{h.gate}</td><td className="pr-3">{h.real}</td><td>{h.spend}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Feature({ m, onChanged }) {
  const isAdmin = useIsAdmin()
  const [confirm, setConfirm] = useState(false)
  return (
    <div className="glass-card p-3 space-y-3" data-testid={`qm-${m.feature}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-bold text-white">{m.title}</h3>
        <span className={m.tone} data-testid="qm-state">{m.stateLabel}
          <InfoTip className="ml-1" label="What this state means" testid="qm-state-hint">{m.hint}</InfoTip>
        </span>
      </div>
      <div className="grid grid-cols-2 md:grid-cols-4 gap-2 text-[11px] text-gray-300">
        <div>Canary<div className="text-gray-100" data-testid="qm-canary">{m.canary}</div></div>
        <div>Calls (feature / control)<div className="text-gray-100">{m.mainCalls} / {m.canaryCalls}</div></div>
        <div>Last evaluated<div className="text-gray-100" data-testid="qm-evaluated">{m.lastEvaluated}</div></div>
        <div>Threshold<div className="text-gray-100">{m.maxDelta} points, at least {m.minCalls} calls per arm</div></div>
      </div>
      {m.trip ? (
        <div className="border border-red-500/30 bg-red-500/10 rounded p-2 text-[11px] text-red-200" data-testid="qm-trip" role="status">
          Switched off automatically: {m.trip.reason}, {m.trip.at}. The numbers that caused it are in the table below (the window since the last re-enable).
          <div className="mt-2">
            <button type="button" disabled={!isAdmin || !m.canReenable} title={isAdmin ? '' : MANAGE_REASON} data-testid="qm-reenable"
              onClick={() => setConfirm(true)} className="px-3 py-1 rounded border border-white/20 text-gray-100 hover:text-white disabled:opacity-40">Re-enable after review</button>
          </div>
        </div>
      ) : null}
      {m.reset ? <div className="text-[10px] text-gray-500" data-testid="qm-reset">Last re-enabled {m.reset.at} by {m.reset.by}. Only data since then is judged.</div> : null}
      <div>
        <div className="text-[11px] text-gray-300 mb-1" data-testid="qm-verdict">{m.verdict}
          <InfoTip className="ml-1" label="How the comparison works" testid="qm-howto">
            Conversations are split deterministically: the canary slice never gets the feature, the rest do, and a conversation never changes side. Rates are counted from the requests the proxy sees (new tool calls, repeats, errors); no content is stored. A difference counts only with the minimum number of calls on both sides, more than the threshold, and a one-sided significance of 5%.
          </InfoTip>
        </div>
        {m.rows.length ? (
          <table className="w-full text-[11px] font-mono" data-testid="qm-table">
            <thead><tr><th className={TH}>Signal</th><th className={TH}>Feature arm</th><th className={TH}>Control (canary)</th><th className={TH}>Difference</th></tr></thead>
            <tbody>
              {m.rows.map((r) => (
                <tr key={r.name} className={`border-t border-white/5 ${r.worse ? 'text-red-300' : 'text-gray-300'}`} data-testid={`qm-row-${r.name}`}>
                  <td className="py-1 pr-3">{r.label}{r.gates ? '' : ' (shown only)'}</td>
                  <td className="pr-3">{r.main} <span className="text-gray-500">{r.mainCi}, n={r.nMain}</span></td>
                  <td className="pr-3">{r.base} <span className="text-gray-500">{r.baseCi}, n={r.nBase}</span></td>
                  <td>{r.delta} {r.deltaCi ? <span className="text-gray-500">({r.deltaCi})</span> : null}{r.need ? <span className="text-gray-500"> {r.need}</span> : null}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <NoData reason="No rework signals recorded yet. They appear once the feature is in shadow or on and requests flow through the proxy." compact />}
      </div>
      <div>
        <div className="text-xs font-bold text-white mb-1">Nightly quality run</div>
        <History rows={m.history} />
      </div>
      {confirm ? (
        <ConfirmDialog title="Re-enable stale-result truncation?" confirmLabel="Re-enable"
          body={<>You are turning a feature back on that the monitor switched off ({m.trip && m.trip.reason}). Only data from now on is judged, and it trips again if it is still worse. The action is written to the audit log.</>}
          onConfirm={() => sendJson(`/api/quality-monitor/${m.feature}/reenable`, 'POST')}
          onClose={(r) => { setConfirm(false); if (r) onChanged() }} />
      ) : null}
    </div>
  )
}

/* Guard > Quality monitor: does a lossy feature make agents redo work, and has the monitor switched it off? From
   GET /api/quality-monitor; every number is computed on the server. */
function QualityMonitorTabBody() {
  const [{ loading, data, error }, reload] = useLoad(() => fetchJson('/api/quality-monitor'), [])
  const models = ((data && data.features) || []).map(featureModel).filter(Boolean)
  return (
    <div className="space-y-3 text-xs font-mono" data-testid="quality-monitor">
      <div className="text-gray-400">Lossy features against a control slice <InfoTip label="About the quality monitor">Lossy features are compared with a small control slice of conversations that never get them. If the feature arm does clearly more rework or errors, it switches itself off and waits for an admin.</InfoTip></div>
      <LoadNotes loads={[['quality monitor', { loading, data, error }]]} />
      {error ? <div className="text-red-400">Could not load: {error}</div> : null}
      {loading && !data ? <div className="text-cyan-400 animate-pulse">Loading…</div> : null}
      {data && data.scoped_empty ? <NoData reason="This scope resolves to no workspace, so there is nothing to show." compact /> : null}
      {models.map((m) => <Feature key={m.feature} m={m} onChanged={reload} />)}
    </div>
  )
}

import CapabilityGate from '../ds/CapabilityGate'
export default function QualityMonitorTab() {
  return <CapabilityGate id="feature:quality-monitor" what="Quality monitor"><QualityMonitorTabBody /></CapabilityGate>
}
