import React, { useMemo, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import ScopeBar from '../components/ds/ScopeBar'
import InfoTip from '../components/ds/InfoTip'
import { withScope } from '../ds/scope'
import { pageScope, isScoped, scopeQuery, scopedMissText, runLinks, SCOPE_VIEWS } from '../ds/pageScope'
import useLoad from '../components/ds/useLoad'
import { NoData, NoCell, Pill, Section, TH, TD } from '../components/ds/Wf'
import { fetchJson, fmtUsd } from '../runsShared'
import useTableFilter from '../components/ds/TableFilter'
import { candidateRuns, RESPONSE_HOME } from '../ds/anomaliesView'
import ResponseLadder from '../components/ds/ResponseLadder'
import RunChip from '../components/ds/RunChip'
import { fmtUnit, fmtTime, statusInfo, severityInfo, detectorState, readDetectorStatus } from '../ds/incidentsBoard'
import { ALL_SCOPES, anomalyRows, filterAnomalies, viewCounts, scopeOptions, factorText, scopeAgent, anomalyHeadline } from '../ds/anomaliesLive'
import PageFrame from '../components/ds/PageFrame'

// One row per detection of the install-wide detector, joined with its incident (numbers and status are the server's).
function AnomalyTable({ rows }) {
  const fa = useTableFilter(rows, ['series', 'scope', 'incident', 'status', 'severity'], { noun: 'anomaly' })
  return (
    <div className="space-y-2" data-testid="anomaly-table">
      {fa.bar}
      <table className="w-full text-xs font-mono">
        <thead><tr><th className={TH}>What changed</th><th className={TH}>Scope</th><th className={TH}>Now</th><th className={TH}>Own baseline</th><th className={TH}>Change</th><th className={TH}>Since</th><th className={TH}>Status</th><th className={TH}>Run</th><th className={TH}>Go to</th></tr></thead>
        <tbody>{fa.shown.map(r => {
          const ag = scopeAgent(r.scope)
          const si = statusInfo(r.status)
          return (
            <tr key={r.id} className="border-t border-white/5 text-gray-300" data-testid="anomaly-card">
              <td className={TD}>{r.series}</td>
              <td className={TD}>{ag ? <Link to={`/runs?agent=${encodeURIComponent(ag.agent)}`} className="text-cyan-300 hover:underline" title={`Runs of ${ag.agent}`}>{r.scope}</Link> : r.scope}</td>
              <td className={TD}>{fmtUnit(r.unit, r.observed) || (r.observed == null ? '' : Number(r.observed).toPrecision(3))}</td>
              <td className={TD}>{fmtUnit(r.unit, r.baseline) || (r.baseline == null ? '' : Number(r.baseline).toPrecision(3))}</td>
              <td className={TD}>{factorText(r.factor) || 'no baseline'}</td>
              <td className={TD}>{fmtTime(r.since)}</td>
              <td className={TD}>{r.status === 'suppressed' ? <Pill tone="info">Covered by an expectation</Pill> : <Pill tone={si.tone}>{si.label}{r.severity ? `, ${severityInfo(r.severity).label}` : ''}</Pill>}</td>
              <td className={TD} data-testid="anomaly-run">{r.runId ? <RunChip runId={r.runId} /> : <span className="text-gray-500" title="This detection is about an aggregate; no run was recorded for it">no run</span>}</td>
              <td className={TD}>{r.incidentId != null ? <Link to={`/incidents/${r.incidentId}`} className="text-cyan-300 hover:underline">{r.incident}</Link> : <span className="text-gray-500">no incident</span>}</td>
            </tr>)
        })}</tbody>
      </table>
    </div>
  )
}

export default function Anomalies() {
  const [view, setView] = useState('unresolved')
  const [dscope, setDscope] = useState(ALL_SCOPES)
  // the install-wide detector: its state, its stored detections and the incidents they belong to
  const [status, reloadStatus] = useLoad(() => readDetectorStatus(fetchJson), [])
  const [dets] = useLoad(() => fetchJson('/api/anomaly/detections').catch(e => ({ anomalies: null, error: e.message })), [])
  const [incs] = useLoad(() => fetchJson('/api/incidents').catch(() => ({ incidents: [] })), [])
  const rows = useMemo(() => anomalyRows(dets.data && dets.data.anomalies, incs.data && incs.data.incidents), [dets.data, incs.data])
  const counts = viewCounts(rows)
  const shown = filterAnomalies(rows, view, dscope)
  const st = status.data
  const dstate = detectorState(status.loading ? null : st, rows.filter(r => r.status === 'open' || r.status === 'acknowledged').length)
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params), [params])
  const setScope = sc => setParams(withScope(params, sc))
  const scoped = isScoped(scope)
  const qs = scopeQuery(scope)
  // overall: the Runs list of the last 7 days, exactly as before; a scope: the root runs of the scope (lifetime), GET /api/scope/runs
  const [runs] = useLoad(() => (scoped ? fetchJson(`/api/scope/runs?${qs}`).catch(e => ({ runs: null, error: e.message }))
    : fetchJson(`/api/runs?since=${encodeURIComponent(new Date(Date.now() - 7 * 864e5).toISOString())}&limit=200&sort=cost`).catch(() => null)), [qs])
  const cand = useMemo(() => candidateRuns(runs.data && runs.data.runs), [runs.data])
  const behind = useMemo(() => runLinks(((runs.data && runs.data.runs) || []).map(r => r.run_id), scoped && runs.data ? runs.data.runs_total : 0), [runs.data, scoped])
  return (
    <div className="space-y-4" data-testid="anomalies-page">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Anomalies</h1>} about={<>Compared with its own baseline <InfoTip label="How anomalies are found">An agent is compared with its own recent behaviour, not with other agents. Anything far outside its baseline is listed here.</InfoTip></>} />
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.anomalies} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        rangeNote="Candidates cover the last 7 days."
        note={scoped ? 'Only the candidate list is narrowed to these runs. The detector measures the whole install, not a run, so the anomalies below stay overall; use the Scope filter there.' : 'Overall. Pick a run or Session ID to narrow the candidate list to it.'} />
      <div className="text-sm text-gray-300 font-mono" data-testid="anomalies-headline">{status.loading ? 'Loading the detector state' : anomalyHeadline(st || { on: false }, rows)}
        {st && st.read_error ? <> <button type="button" className="underline text-cyan-300" onClick={reloadStatus} data-testid="detector-retry">Retry</button></> : null}</div>

      <Section title="First-level response, by criticality" hint={<>Warn, pause, stop <InfoTip label="About the response ladder">Warn, then pause (debug hold), then stop with checkpoint</InfoTip></>} testid="anomaly-ladder"
        guide={{ answers: 'What happens automatically at each criticality?', watch: 'Critical agents set to ask owner' }}>
        <ResponseLadder />
        <div className="text-[11px] text-gray-500 font-mono">Pause and stop <InfoTip label="What pause and stop do">Pause holds the next request, nothing is lost. Stop saves a checkpoint first, so the run can be resumed. Each step can be set to automatic or to ask the owner.</InfoTip></div>
      </Section>

      <Section title="Anomalies" testid="anomaly-list" hint="Measures far from their own history, from the install-wide detector." right={
        <div className="flex gap-2 flex-wrap items-center">
          <label className="text-[11px] text-gray-500 font-mono flex items-center gap-1">Status
            <select value={view} onChange={e => setView(e.target.value)} className="bg-transparent border border-white/10 rounded px-1 py-1 text-xs text-gray-200" data-testid="anomaly-status-filter">
              {counts.map(f => <option key={f.id} value={f.id} className="bg-gray-900">{f.label} ({f.count})</option>)}</select></label>
          <label className="text-[11px] text-gray-500 font-mono flex items-center gap-1">Scope
            <select value={dscope} onChange={e => setDscope(e.target.value)} className="bg-transparent border border-white/10 rounded px-1 py-1 text-xs text-gray-200" data-testid="anomaly-scope-filter">
              {scopeOptions(rows).map(o => <option key={o} value={o} className="bg-gray-900">{o === ALL_SCOPES ? 'All scopes' : o}</option>)}</select></label>
        </div>}>
        {dets.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading anomalies…</div>
          : dets.data && dets.data.error ? <div className="text-xs text-red-400 font-mono">Could not load anomalies: {dets.data.error}</div>
          : shown.length ? <AnomalyTable rows={shown} />
          : <div className="text-xs font-mono text-gray-400" data-testid="anomalies-empty">
            {rows.length ? 'No anomaly matches these filters.' : dstate.kind === 'watching' ? 'Nothing unusual: every measure it watches is inside its usual range.' : `${dstate.headline}. ${dstate.detail}`}
            {st && st.why_not_running ? <div className="text-gray-500" data-testid="anomalies-why">{st.why_not_running}</div> : null}
          </div>}
        <div className="text-xs font-mono text-gray-400" data-testid="anomalies-to-incidents">Install-wide detector <InfoTip label="About the install-wide detector">The install-wide detector (a measure far from its own history, grouped into incidents) has its own page: Incidents.</InfoTip>: settings, grouping and the review of each one live on <Link to="/incidents" className="text-cyan-300 hover:underline">Incidents</Link>. The detector measures the install and per-agent cost per run; it has no per-run scope.</div>
        <div className="flex gap-3 flex-wrap items-center pt-1">
          <div className="text-xs font-mono text-gray-300" data-testid="anomalies-response-home"><NoCell id="anom.actions" label="Pause / Stop / Mark expected: not on this page" /> {RESPONSE_HOME.text} <Link to={RESPONSE_HOME.to} className="text-cyan-300 font-bold hover:underline">{RESPONSE_HOME.label} →</Link></div>
          <NoCell id="anom.checkpoint" label="Resume from checkpoint: no checkpoints saved" />
        </div>
      </Section>

      <Section title="Anomalies over time" testid="anomaly-trend">
        <NoData id="anom.trend" />
      </Section>

      <Section title="Candidate signals from existing run facts" testid="anomaly-candidates"
        hint={scoped ? 'Not anomalies: there is no per-agent baseline yet. These only say where to look first, among the runs of the scope (over their whole life).' : 'Not anomalies: there is no per-agent baseline yet. These only say where to look first (last 7 days, up to 200 runs).'}
        guide={{ answers: 'Which recent runs are the largest, so worth a look while detection is off?', watch: 'a run far larger than the rest', action: { label: 'Open Runs', to: '/runs' } }}>
        {scoped && runs.data && runs.data.error ? <div className="text-xs text-red-400 font-mono" data-testid="anomalies-scope-error">{scopedMissText(scope.kind, runs.data.error, 'runs')}</div> : null}
        {runs.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</div> : !cand.total ? <div className="text-xs text-gray-500 font-mono">{scoped ? 'No runs in this scope.' : 'No runs in the last 7 days.'}</div> : (
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {[['Most turns', cand.byTurns, v => `${v.toLocaleString('en-US')} turns`], ['Highest cost', cand.byCost, v => fmtUsd(v)]].map(([title, rows, fmt]) => (
              <div key={title}>
                <div className="text-[11px] text-gray-400 font-mono mb-1">{title}</div>
                {!rows.length ? <div className="text-xs text-gray-500 font-mono">none</div> : rows.map(r => (
                  <div key={r.run_id} className="flex justify-between gap-2 text-xs font-mono text-gray-300 border-t border-white/5 py-1">
                    <Link to={`/runs/${r.run_id}`} className="text-cyan-300 hover:underline truncate" title={r.run_id}>{String(r.title).slice(0, 60)}</Link><span>{fmt(r.value)}</span>
                  </div>))}
              </div>))}
          </div>)}
        {scoped && behind.links.length ? <div className="text-[11px] text-gray-500 font-mono" data-testid="anomalies-runs-behind">Runs in this scope: {behind.links.map(l => <Link key={l.id} to={l.to} className="text-cyan-300 hover:underline mr-2" title={l.id}>{l.short}</Link>)} {behind.note}</div> : null}
      </Section>
    </div>
  )
}
