import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import InfoTip from './InfoTip'
import Collapsible from './Collapsible'
import ConfirmDialog from './ConfirmDialog'
import NoData from './NoData'
import useLoad from './useLoad'
import useTableFilter from './TableFilter'
import { Pill, DisabledAction, TH, TD } from './Wf'
import { useStore } from '../../store'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { ExpectDialog, ExpectationsInForce, AssignDialog } from './IncidentExpect'
import {
  DEFINITIONS, STATUS, chipCounts, byChip, fmtTime, detectorState, emptyText, canChange, CHANGE_REASON, actionsFor,
  explainModel, eventWord, statusInfo, severityInfo, ownerLabel, OWNER_FILTERS, listUrl, canExpect, EXPECT_REASON, ASSIGN_REASON,
  detectionState, readDetectorStatus,
} from '../../ds/incidentsBoard'
import Alert from './Alert'
import RunChip from './RunChip'
import { ADMIN_PAGES, adminModeOf } from '../../ds/navLayout'

const LABEL = 'text-[11px] font-mono text-gray-500'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'

function Definitions() {
  return (
    <Collapsible title="What these words mean" summary="anomaly, incident" testid="incident-definitions" defaultOpen={false}>
      <dl className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs font-mono">
        {Object.entries(DEFINITIONS).map(([k, d]) => (
          <div key={k} data-testid={`definition-${k}`}>
            <dt className="text-gray-100 font-bold">{d.term} <InfoTip label={`Example of an ${k}`}>Example: {d.example}</InfoTip></dt>
            <dd className="text-gray-400 mt-1">{d.plain}</dd>
          </div>))}
      </dl>
      <p className={LABEL}>Status <InfoTip label="What the statuses mean">{STATUS.map(s => `${s.label}: ${s.help}`).join(' ')}</InfoTip> Open, then Acknowledged by a person, then Resolved by a person or by itself.</p>
    </Collapsible>
  )
}

/* The honest state line: off, warming up, failing, or watching; never a bare "No data". */
function StateLine({ state, status, onRetry, settingsTo }) {
  const tone = { off: 'warn', unreadable: 'bad', unavailable: 'bad', warming: 'info', error: 'bad', watching: 'ok', loading: 'plain' }[state.kind] || 'plain'
  const short = (status && status.too_little_history) || []
  return (
    <section className="glass-card p-4 space-y-2" data-testid="detector-state" data-state={state.kind}>
      <div className="flex items-center gap-2 flex-wrap"><Pill tone={tone}>{state.kind === 'watching' ? 'On' : state.kind === 'off' ? 'Off' : state.kind}</Pill><span className="text-sm text-white font-bold" data-testid="detector-headline">{state.headline}</span></div>
      {state.detail ? <div className="text-xs font-mono text-gray-400">{state.detail}</div> : null}
      {state.kind === 'unreadable' && onRetry ? <button type="button" className="rounded border border-white/20 px-2 py-0.5 text-xs text-gray-200 hover:bg-white/10" onClick={onRetry} data-testid="detector-retry">Retry</button> : null}
      {state.kind === 'off' && status ? (
        <div className="space-y-1 text-xs font-mono text-gray-400" data-testid="detector-enable">
          <NoData id="inc.detector" />
          <div>An organisation admin turns it on in Admin, Platform settings, Incident detector; no restart is needed. <InfoTip label="How it was checked">{status.replay}</InfoTip></div>
          <div className="text-gray-500">{status.replay}</div>
        </div>) : null}
      <div className="text-xs font-mono"><Link to={settingsTo} className="text-cyan-300 hover:underline" data-testid="detector-settings-link">Incident detector settings (Admin)</Link></div>
      {(state.kind === 'warming' || state.kind === 'watching') && short.length ? (
        <details className="text-xs font-mono text-gray-400" data-testid="too-little-history">
          <summary className="cursor-pointer">{short.length} series with too little history <InfoTip label="Why some series are not watched">A series is watched only after it has enough history to know what is normal for it: {status.needs}.</InfoTip></summary>
          <table className="mt-1 w-full"><thead><tr><th className={TH}>Series</th><th className={TH}>Have</th><th className={TH}>Needs</th></tr></thead>
            <tbody>{short.map(s => <tr key={s.series} className="border-t border-white/5"><td className={TD}>{s.title}</td><td className={TD}>{s.have} {s.unit}</td><td className={TD}>{s.needed} {s.unit}</td></tr>)}</tbody></table>
        </details>) : null}
    </section>
  )
}

function actionError(r, body) {
  const code = body && (body.error || body.detail)
  if (r.status === 403) return 'Your role may not change incidents.'
  if (r.status === 409) return 'This incident was changed by someone else just now. Close this and reload.'
  if (r.status === 404) return 'This incident no longer exists.'
  return String(code || `The change was not saved (HTTP ${r.status}).`)
}

function Explain({ id, canAct, canExp, onChanged }) {
  const [d, reload] = useLoad(() => fetchJson(`/api/incidents/${id}`), [id])
  const [dialog, setDialog] = useState(null)
  if (d.loading && !d.data) return <div className="text-xs text-cyan-400 font-mono animate-pulse" data-testid="explain-loading">Loading the explanation…</div>
  if (d.error) return <Alert>Could not load this incident: {d.error}</Alert>
  const inc = d.data
  const m = explainModel(inc)
  const acts = actionsFor(inc)
  const change = (action) => async () => {
    const r = await apiFetch(`/api/incidents/${inc.id}/${action}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
    let body = null
    try { body = await r.json() } catch { body = null }
    if (!r.ok) throw new Error(actionError(r, body))
    reload()
    onChanged && onChanged()
    return body
  }
  return (
    <div className="space-y-3" data-testid="incident-explain" data-incident={inc.id}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-sm text-white font-bold">{inc.number}</span><span className="text-sm text-gray-200">{inc.title}</span>
        <Pill tone={statusInfo(inc.status).tone} title={statusInfo(inc.status).help}>{statusInfo(inc.status).label}</Pill>
        <Pill tone={severityInfo(inc.severity).tone} title={severityInfo(inc.severity).help}>{severityInfo(inc.severity).label}</Pill>
        {inc.exceeds_expectation ? <Pill tone="warn" title="An expectation covers this measure, but this value went beyond its band">Exceeds expectation</Pill> : null}
        {inc.escalated ? <Pill tone="bad" title="Open and unacknowledged for longer than the escalation time; the alert was sent once">Escalated</Pill> : null}
      </div>
      <div className="text-xs font-mono text-gray-300" data-testid="explain-owner">Owner: <span className="text-white" data-testid="explain-owner-name">{ownerLabel(inc)}</span>{' '}
        <InfoTip label="Owner">Who is responsible for this incident. Acknowledging makes you the owner unless someone was assigned. Alerts name the owner.</InfoTip></div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs font-mono">
        <div><div className={H}>What happened</div><p className="text-gray-300 mt-1" data-testid="explain-what">{m.what}</p></div>
        <div><div className={H}>Versus what</div><p className="text-gray-300 mt-1" data-testid="explain-versus">{m.versus}</p>
          <table className="mt-1 w-full"><tbody>{m.rows.map(([k, v]) => <tr key={k} className="border-t border-white/5"><td className={`${TD} text-gray-500`}>{k}</td><td className={`${TD} text-gray-200`}>{v}</td></tr>)}</tbody></table></div>
        <div><div className={H}>Why it matters</div><p className="text-gray-300 mt-1" data-testid="explain-why">{m.why}</p></div>
        <div><div className={H}>What to do</div>
          <ul className="list-disc ml-4 text-gray-300 mt-1" data-testid="explain-todo">{m.todo.map((t, i) => <li key={i}>{t}</li>)}</ul>
          <div className="mt-1 text-gray-500">If this was planned, such as a load test, use "This is expected" below instead of letting it open again.</div></div>
      </div>
      <div className="text-xs font-mono" data-testid="explain-runs"><span className={H}>Linked runs</span>{' '}
        {inc.run_id ? <><RunChip runId={inc.run_id} className="mr-2" /></> : null}
        {m.runs.length ? m.runs.map(r => <Link key={r.id} to={r.to} className="text-cyan-300 hover:underline mr-2" title={r.id}>{r.id.slice(0, 8)}</Link>) : <span className="text-gray-500">none linked (the runs that ended in the window are linked when the data has them)</span>}</div>
      <div className="text-xs font-mono"><div className={H}>History</div>
        <ul className="mt-1 space-y-0.5" data-testid="explain-events">{m.events.map(e => <li key={e.id} className="text-gray-400">{e.when} · {eventWord(e.kind)} · <span className="text-gray-500">{e.actor}</span></li>)}</ul></div>
      <div className="flex gap-2 flex-wrap items-center" data-testid="incident-actions">
        {canAct ? (<>
          {acts.acknowledge ? <button type="button" onClick={() => setDialog('acknowledge')} className="px-3 py-1.5 rounded border border-amber-500/30 bg-amber-500/10 text-amber-200 text-xs font-mono">Acknowledge</button> : null}
          {acts.resolve ? <button type="button" onClick={() => setDialog('resolve')} className="px-3 py-1.5 rounded border border-emerald-500/30 bg-emerald-500/10 text-emerald-200 text-xs font-mono">Resolve</button> : null}
          {acts.assign ? <button type="button" onClick={() => setDialog('assign')} data-testid="assign-button" className="px-3 py-1.5 rounded border border-white/10 bg-white/5 text-gray-200 text-xs font-mono">Assign</button> : null}
          {!acts.acknowledge && !acts.resolve ? <span className={LABEL}>Resolved. A new matching anomaly within 24 hours reopens it.</span> : null}
        </>) : (<>{acts.acknowledge ? <DisabledAction label="Acknowledge" reason={CHANGE_REASON} /> : null}{acts.resolve ? <DisabledAction label="Resolve" reason={CHANGE_REASON} /> : null}{acts.assign ? <DisabledAction label="Assign" reason={ASSIGN_REASON} /> : null}</>)}
        {canExp ? <button type="button" onClick={() => setDialog('expect')} data-testid="expect-button" className="px-3 py-1.5 rounded border border-cyan-500/30 bg-cyan-500/10 text-cyan-200 text-xs font-mono">This is expected</button>
          : <DisabledAction label="This is expected" reason={EXPECT_REASON} />}
      </div>
      {dialog === 'expect' ? <ExpectDialog inc={inc} onClose={() => setDialog(null)} onDone={() => { setDialog(null); reload(); onChanged && onChanged() }} /> : null}
      {dialog === 'assign' ? <AssignDialog inc={inc} onClose={() => setDialog(null)} onDone={() => { setDialog(null); reload(); onChanged && onChanged() }} /> : null}
      {dialog === 'acknowledge' ? <ConfirmDialog title={`Acknowledge ${inc.number}`} confirmLabel="Acknowledge" onConfirm={change('acknowledge')} onClose={() => setDialog(null)}
        body="You become its owner. It stays on the list until it is resolved. This is recorded in the audit log with your name." /> : null}
      {dialog === 'resolve' ? <ConfirmDialog title={`Resolve ${inc.number}`} confirmLabel="Resolve" onConfirm={change('resolve')} onClose={() => setDialog(null)}
        body="Marks the problem as dealt with. If the same measure goes out of range again within 24 hours, it reopens. This is recorded in the audit log with your name." /> : null}
    </div>
  )
}

function IncidentTable({ rows, selected, onSelect }) {
  const f = useTableFilter(rows.map(r => ({ ...r, owner_label: ownerLabel(r) })), ['number', 'title', 'owner_label', 'series', 'severity', 'status'], { noun: 'incident' })
  return (
    <div className="space-y-2">
      {f.bar}
      <table className="w-full text-xs font-mono" data-testid="incident-table">
        <thead><tr><th className={TH}>Incident</th><th className={TH}>Run</th><th className={TH}>Severity</th><th className={TH}>Status</th><th className={TH}>Owner</th><th className={TH}>First seen</th><th className={TH}>Last seen</th><th className={TH}>Runs</th><th className={TH} /></tr></thead>
        <tbody>{f.shown.map(r => (
          <tr key={r.id} className={`border-t border-white/5 ${selected === r.id ? 'bg-cyan-500/5' : ''}`} data-testid="incident-row">
            <td className={TD}><span className="text-gray-100">{r.number}</span> <span className="text-gray-300">{r.title}</span>
              {r.exceeds_expectation ? <>{' '}<Pill tone="warn" title="An expectation covers this measure, but this value went beyond its band">Exceeds expectation</Pill></> : null}
              {r.escalated ? <>{' '}<Pill tone="bad" title="Open and unacknowledged for longer than the escalation time">Escalated</Pill></> : null}</td>
            <td className={TD} data-testid="incident-run">{r.run_id ? <RunChip runId={r.run_id} /> : <span className="text-gray-600">no run</span>}</td>
            <td className={TD}><Pill tone={severityInfo(r.severity).tone} title={severityInfo(r.severity).help}>{severityInfo(r.severity).label}</Pill></td>
            <td className={TD}><Pill tone={statusInfo(r.status).tone} title={statusInfo(r.status).help}>{statusInfo(r.status).label}</Pill></td>
            <td className={TD} data-testid="incident-owner">{ownerLabel(r) === 'unassigned' ? <span className="text-gray-600">unassigned</span> : ownerLabel(r)}</td>
            <td className={TD}>{fmtTime(r.first_seen)}</td><td className={TD}>{fmtTime(r.last_seen)}</td><td className={TD}>{r.runs || 0}</td>
            <td className={TD}><button type="button" aria-pressed={selected === r.id} onClick={() => onSelect(selected === r.id ? null : r.id)}
              className="px-2 py-1 rounded border border-white/10 text-gray-200 hover:text-white">Explain</button></td>
          </tr>))}</tbody>
      </table>
    </div>
  )
}

function Detections() {
  const [d] = useLoad(() => fetchJson('/api/anomaly/detections'), [])
  const rows = (d.data && d.data.anomalies) || []
  const f = useTableFilter(rows.map(a => ({ ...a, state_text: detectionState(a).text || a.state })), ['series', 'scope', 'state', 'state_text'], { noun: 'detection' })
  if (d.loading) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading detections…</div>
  if (d.error) return <Alert>Could not load detections: {d.error}</Alert>
  if (!rows.length) return <div className="text-xs font-mono text-gray-500" data-testid="detections-none">No detections stored. <InfoTip label="About detections">Each one is a single measure that left its usual range; the ones close together are joined into an incident. Detections that an expectation covers are stored too, marked suppressed.</InfoTip></div>
  return (
    <div className="space-y-2" data-testid="detections">
      {f.bar}
      <table className="w-full text-xs font-mono"><thead><tr><th className={TH}>Measure</th><th className={TH}>Scope</th><th className={TH}>Window</th><th className={TH}>Run</th><th className={TH}>Observed</th><th className={TH}>Usual</th><th className={TH}>Incident</th><th className={TH}>State</th></tr></thead>
        <tbody>{f.shown.map(a => <tr key={a.id} className="border-t border-white/5"><td className={TD}>{a.series}</td><td className={TD}>{a.scope}</td><td className={TD}>{fmtTime(a.window_start)}</td>
          <td className={TD} data-testid="detection-run">{a.run_id ? <RunChip runId={a.run_id} /> : <span className="text-gray-600">no run</span>}</td>
          <td className={TD}>{Number(a.observed).toPrecision(3)}</td><td className={TD}>{Number(a.baseline).toPrecision(3)}</td><td className={TD}>{a.incident_id ? `INC-${a.incident_id}` : ''}</td>
          <td className={TD} data-testid="detection-state">{detectionState(a).text ? <Pill tone={detectionState(a).tone}>{detectionState(a).text}</Pill> : null}</td></tr>)}</tbody></table>
    </div>
  )
}

/* The detector's incidents: definitions, the detector's state, the list with status chips and a filter box, an Explain
   panel per incident, acknowledge / resolve behind a confirmation. Everything on it is read from /api/incidents and
   /api/anomaly/status; the sentences come from the server's Rust core. */
export default function IncidentsBoard() {
  const role = useStore(s => s.user && s.user.role)
  const permissions = useStore(s => s.permissions)
  const settingsTo = ADMIN_PAGES['incident-detector'][adminModeOf(useStore(s => s.catalogContext))]
  const allowed = canChange(role, permissions)
  const mayExpect = canExpect(role, permissions)
  const [status, reloadStatus] = useLoad(() => readDetectorStatus(fetchJson), [])
  const [owner, setOwner] = useState('')
  const [version, setVersion] = useState(0)
  const [list, reloadList] = useLoad(() => fetchJson(listUrl(owner)).catch(e => ({ incidents: null, error: e.message })), [owner])
  const reload = () => { reloadList(); setVersion(v => v + 1) }
  const [chip, setChip] = useState('all')
  const [tab, setTab] = useState('incidents')
  const [selected, setSelected] = useState(null)
  const rows = (list.data && list.data.incidents) || []
  const unresolved = rows.filter(r => r.status !== 'resolved').length
  const state = detectorState(status.loading ? null : status.data || { core: 'available', on: false, has_history: false }, unresolved)
  const shown = byChip(rows, chip)
  return (
    <div className="space-y-4" data-testid="incidents-board">
      <Definitions />
      <StateLine state={state} status={status.data} onRetry={reloadStatus} settingsTo={settingsTo} />
      <section className="glass-card p-4 space-y-3" data-testid="incident-list-card">
        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex gap-1" role="tablist" aria-label="Incidents or detections">
            {[['incidents', 'Incidents'], ['detections', 'Detections']].map(([id, label]) => (
              <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
                className={`px-3 py-1 text-xs font-mono rounded ${tab === id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{label}</button>))}
          </div>
          <InfoTip label="Incidents and detections">An incident groups the detections of one measure that are close in time. Detections are the raw single findings.</InfoTip>
          {tab === 'incidents' ? (
            <div className="flex gap-1 flex-wrap items-center ml-auto" role="group" aria-label="Status">
              <span className={LABEL}>Status</span>
              {chipCounts(rows).map(c => (
                <button key={c.id} type="button" aria-pressed={chip === c.id} onClick={() => setChip(c.id)}
                  className={`px-2 py-1 text-xs font-mono rounded ${chip === c.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{c.label} ({c.count})</button>))}
            </div>) : null}
        </div>
        {tab === 'incidents' ? (
          <div className="flex gap-1 flex-wrap items-center" role="group" aria-label="Owner" data-testid="owner-filter">
            <span className={LABEL}>Owner</span>
            {OWNER_FILTERS.map(f => (
              <button key={f.id || 'all'} type="button" aria-pressed={owner === f.id} onClick={() => setOwner(f.id)}
                className={`px-2 py-1 text-xs font-mono rounded ${owner === f.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{f.label}</button>))}
          </div>) : null}
        {tab === 'detections' ? <Detections /> : list.loading && !list.data ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading incidents…</div>
          : list.data && list.data.error ? <Alert>Could not load incidents: {list.data.error}</Alert>
          : shown.length ? <IncidentTable rows={shown} selected={selected} onSelect={setSelected} />
          : <div className="text-xs font-mono text-gray-400" data-testid="incidents-empty">{emptyText(state, rows.length > 0 || owner !== "")}</div>}
      </section>
      {tab === 'incidents' && selected ? (
        <section className="glass-card p-4" data-testid="incident-explain-card" aria-label="Explain this incident">
          <Explain id={selected} canAct={allowed} canExp={mayExpect} onChanged={reload} />
        </section>) : null}
      <ExpectationsInForce canAct={mayExpect} version={version} onChanged={reloadList} />
    </div>
  )
}
