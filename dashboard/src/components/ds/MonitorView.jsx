import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import InfoTip from './InfoTip'
import ControlTowerPage from './widgets/ControlTowerPage'
import ControlTowerLevels from './ControlTowerLevels'
import { statusInfo, freshnessBadge, drillPage, signalRows, stateCounts, stateLabel, burnText, runsText, peopleText,
  filterOptions, alertRows, viewPath, applicationPage, collapseLocal, trackedRows, ALERT_ACTIONS } from '../../ds/monitorView'

/* One monitoring model at four levels (D-E2). The server computes every status, reason and alert in Rust and bounds
   the answer by the caller's scope; this component only draws it: status as shape + colour + text, an as-of +
   freshness badge on each panel, drill-down links one level down, an alerts panel. The time range and severity are
   dropdowns whose options come from the server's closed lists. Props: level ('org' | 'department' | 'workspace' |
   'application'), id (absent for org), ws (the workspace, for application links), compact (no heading). */

function Status({ status, reason, explanation }) {
  const s = statusInfo(status, reason, explanation)
  return <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-xs whitespace-nowrap ${s.cls}`}
    title={explanation || s.label} aria-label={s.aria} data-testid="monitor-status" data-status={s.id}>
    <span aria-hidden="true">{s.shape}</span>{s.label}</span>
}

function Fresh({ view }) {
  const b = freshnessBadge(view)
  return <span className={`inline-flex rounded border px-1.5 py-0.5 cc-text-meta whitespace-nowrap ${b.cls}`} title={b.title}
    aria-label={`Freshness: ${b.label}, ${b.title}`} data-testid="monitor-freshness">{b.label}</span>
}

function Panel({ title, view, children, tip }) {
  return <section className="glass-card p-3 space-y-2 min-w-0" aria-label={title}>
    <header className="flex flex-wrap items-center gap-2">
      <h4 className="text-sm font-bold text-white truncate">{title}</h4>
      {tip ? <InfoTip label={`About ${title}`}>{tip}</InfoTip> : null}
      <span className="ml-auto"><Fresh view={view} /></span>
    </header>
    {children}
  </section>
}

function Children({ rows, label, ws }) {
  if (!rows || !rows.length) return <p className="text-xs text-gray-400">None in your scope.</p>
  return <table className="w-full text-xs table-fixed">
    <caption className="sr-only">{label}</caption>
    <thead><tr className="text-left text-gray-400"><th className="w-2/5">Name</th><th>Status</th><th>Spend</th><th>Runs</th></tr></thead>
    <tbody>{rows.map(r => {
      const to = drillPage(r.drill)
      return <tr key={r.id} className="border-t border-white/5">
        <td className="truncate pr-2" title={r.name}>{to ? <Link className="text-cyan-300 underline" to={to}>{r.name}</Link> : r.name}</td>
        <td><Status status={r.status} reason={r.reason} explanation={r.explanation} /></td>
        <td className="truncate" title={burnText(r.figures)}>{burnText(r.figures)}</td>
        <td className="truncate" title={runsText(r.figures)}>{runsText(r.figures)}</td>
      </tr>
    })}</tbody>
  </table>
}

/** The organization roll-up is the Control tower (its own page layout); the department, workspace and application monitors keep this one. */
export default function MonitorView(props) {
  return props.level === 'org' ? <ControlTowerPage collapsed={!!props.collapsed} /> : <LevelMonitor {...props} />
}

function LevelMonitor({ level, id, ws, compact = false, collapsed = false }) {
  const [options, setOptions] = useState(null)
  const [win, setWin] = useState('7d')
  const [severity, setSeverity] = useState('')
  const [view, setView] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let live = true
    apiFetch('/api/monitor/options').then(r => r.ok ? r.json() : null).then(o => { if (live) setOptions(o) }, () => {})
    return () => { live = false }
  }, [])
  useEffect(() => {
    let live = true
    const path = viewPath(level, id, win)
    setView(null); setError('')
    if (!path) return undefined
    apiFetch(path).then(async r => {
      const body = await r.json().catch(() => ({}))
      if (!live) return
      if (!r.ok) setError(r.status === 404 ? 'Not in your monitoring scope.' : r.status === 403 ? 'This view needs an organization-wide role.' : (body.error || 'Could not load the roll-up.'))
      else setView(collapsed ? collapseLocal(body) : body)
    }, () => { if (live) setError('Could not load the roll-up.') })
    return () => { live = false }
  }, [level, id, win])
  const [tracked, setTracked] = useState({ rows: [], tick: 0, note: '' })
  useEffect(() => {
    if (collapsed) return undefined  // local mode: no scheduled evaluator (shared mode only)
    let live = true
    apiFetch('/api/monitor/alert-states').then(r => r.ok ? r.json() : null)
      .then(b => { if (live) setTracked(t => ({ ...t, rows: (b && b.alerts) || [] })) }, () => {})
    return () => { live = false }
  }, [level, id, tracked.tick, collapsed])
  const actOn = (row, action) => apiFetch(`/api/monitor/alert-states/${encodeURIComponent(row.key)}/${action}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_version: row.version }) })
    .then(async r => { const b = await r.json().catch(() => ({}))
      setTracked(t => ({ ...t, tick: t.tick + 1, note: r.ok ? '' : r.status === 403 ? 'Only an org admin or the department admin can change this alert.' : (b.error || 'The change failed.') }))
    }, () => setTracked(t => ({ ...t, note: 'The change failed.' })))
  const trackedHere = trackedRows(tracked.rows, level, id)
  const opts = filterOptions(options)
  const select = 'rounded border border-white/20 bg-transparent px-2 py-1 text-xs text-gray-200'
  const wsOf = view && (view.workspace_id || (level === 'workspace' ? id : ws))
  const sig = signalRows(view)
  const alerts = alertRows((view && view.alerts || []).filter(a => !severity || a.severity === severity), wsOf, collapsed)
  return <div className="space-y-3" data-testid={`monitor-${level}`}>
    <div className="flex flex-wrap items-center gap-2">
      {!compact ? <h3 className="font-bold text-white">{view?.name || (level === 'org' ? 'Control tower' : 'Monitor')}</h3> : null}
      {view ? <Status status={view.status} reason={view.reason} explanation={view.explanation} /> : null}
      <label className="ml-auto text-xs text-gray-400">Time range <select className={select} value={win} onChange={e => setWin(e.target.value)}>
        {opts.windows.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
      {view?.drill_up && drillPage(view.drill_up) ? <Link className="text-xs text-cyan-300 underline" to={drillPage(view.drill_up, collapsed)}>Up one level</Link> : null}
    </div>
    {!collapsed && !compact && (level === 'department' || level === 'workspace') ? <ControlTowerLevels at={{ level, id }} /> : null}
    {error ? <p role="alert" className="text-sm text-amber-300">{error}</p> : null}
    {!view && !error ? <p className="text-xs text-gray-400">Loading roll-up…</p> : null}
    {view ? <>
      {view.explanation ? <p className="text-xs text-gray-400">{view.explanation}</p> : null}
      <div className="grid gap-3 md:grid-cols-2">
        <Panel title="Signals" view={view} tip="Each signal's status, reason and explanation are computed on the server from aggregate facts. A signal with missing facts is Unknown, never Healthy.">
          <ul className="space-y-1">{sig.rows.map(r => <li key={r.key} className="flex items-start gap-2 text-xs min-w-0">
            <span className="w-28 shrink-0 text-gray-300">{r.label}</span><Status status={r.id} reason={r.reason} explanation={r.explanation} />
            <span className="truncate text-gray-400" title={r.explanation}>{r.explanation}</span></li>)}</ul>
          {sig.notReported.length ? <p className="cc-text-meta text-gray-500">Not reported here: {sig.notReported.join(', ')}</p> : null}
        </Panel>
        <Panel title="Alerts" view={view} tip="Raised by the alert rules on the server over this view's facts: stale applications, budget at 80/100 %, degraded capabilities, repeated would-deny, expiring credentials, failed evaluation gates, privacy-mode and delegated-admin changes.">
          <label className="text-xs text-gray-400">Severity <select className={select} value={severity} onChange={e => setSeverity(e.target.value)}>
            {opts.severities.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
          {alerts.length ? <ul className="space-y-1" data-testid="monitor-alerts">{alerts.map(a => <li key={a.key} className="flex items-start gap-2 text-xs min-w-0">
            <span className={a.cls} aria-label={a.severity} title={a.severity}>{a.shape}</span>
            <span className="text-gray-200 whitespace-nowrap">{a.rule}</span>
            {a.to ? <Link className="truncate text-cyan-300 underline" to={a.to} title={a.explanation}>{a.subject}</Link> : <span className="truncate text-gray-400" title={a.explanation}>{a.subject}</span>}
          </li>)}</ul> : <p className="text-xs text-gray-400">No alerts.</p>}
          {trackedHere.length ? <div className="space-y-1 border-t border-white/10 pt-2" data-testid="monitor-tracked-alerts">
            <p className="cc-text-meta text-gray-400">Tracked by the scheduled evaluation</p>
            <ul className="space-y-1">{trackedHere.map(r => <li key={r.key} className="flex items-center gap-2 text-xs min-w-0">
              <span className="text-gray-200 whitespace-nowrap">{r.rule}</span>
              <span className="truncate text-gray-400" title={`First seen ${r.firstSeen}, last seen ${r.lastSeen}`}>{r.subject}</span>
              <span className="text-gray-500 whitespace-nowrap">{r.state}</span>
              <span className="ml-auto flex gap-1">{r.actions.map(a => <button key={a} type="button" onClick={() => actOn(r, a)}
                className="rounded border border-white/20 px-1.5 text-gray-200 hover:bg-white/10" title={ALERT_ACTIONS[a].tip}
                aria-label={`${ALERT_ACTIONS[a].label} ${r.rule} for ${r.subject}`} data-testid={`alert-${a}`}><span aria-hidden="true">{ALERT_ACTIONS[a].icon}</span></button>)}</span>
            </li>)}</ul>
            {tracked.note ? <p role="alert" className="text-xs text-amber-300">{tracked.note}</p> : null}
          </div> : null}
        </Panel>
        {view.figures ? <Panel title="Spend, runs and policy" view={view}>
          <dl className="grid grid-cols-[8rem_1fr] gap-x-2 gap-y-1 text-xs">
            <dt className="text-gray-400">Budget</dt><dd className="truncate" title={burnText(view.figures)}>{burnText(view.figures)}</dd>
            <dt className="text-gray-400">Runs</dt><dd>{runsText(view.figures)}</dd>
            <dt className="text-gray-400">Denied / would deny</dt><dd>{view.figures.denied} / {view.figures.would_deny}</dd>
            <dt className="text-gray-400">Evaluation runs</dt><dd>{view.figures.eval_runs} ({view.figures.eval_failed} failed)</dd>
            <dt className="text-gray-400">Agents</dt><dd>{view.figures.agents_connected} of {view.figures.agents_expected} connected</dd>
            <dt className="text-gray-400">Proxy applications</dt><dd>{view.figures.proxy_applications} ({view.figures.proxy_application_runs} runs)</dd>
            <dt className="text-gray-400">Re-identification</dt><dd>{view.figures.pending_reident} pending</dd>
          </dl>
        </Panel> : null}
        {view.application_states ? <Panel title="Applications by integration state" view={view}>
          <ul className="grid grid-cols-2 gap-1 text-xs">{stateCounts(view).map(s => <li key={s.key} className="flex justify-between gap-2"><span className="text-gray-400 truncate">{s.label}</span><span>{s.count}</span></li>)}</ul>
        </Panel> : null}
        {view.people ? <Panel title="People and identity" view={view} tip="Person-level counts are withheld when an aggregate-only workspace in this group has fewer people than its floor.">
          <p className="text-xs text-gray-300">{peopleText(view.people)}</p>
        </Panel> : null}
        {view.privacy_modes ? <Panel title="Workspaces by telemetry mode" view={view}>
          <ul className="text-xs">{Object.entries(view.privacy_modes).map(([m, c]) => <li key={m} className="flex justify-between"><span className="text-gray-400">{m.replaceAll('_', ' ')}</span><span>{c}</span></li>)}</ul>
        </Panel> : null}
        {view.connection ? <Panel title="Connection" view={view}>
          <dl className="grid grid-cols-[8rem_1fr] gap-x-2 gap-y-1 text-xs">
            <dt className="text-gray-400">State</dt><dd><Status status={view.connection.status} reason={view.connection.reason} explanation={stateLabel(view.connection.state)} /> {stateLabel(view.connection.state)}</dd>
            <dt className="text-gray-400">Last heartbeat</dt><dd>{Number.isFinite(view.connection.heartbeat_age_s) ? `${view.connection.heartbeat_age_s}s ago` : 'none'}</dd>
            <dt className="text-gray-400">Last run</dt><dd>{Number.isFinite(view.connection.last_run_age_s) ? `${view.connection.last_run_age_s}s ago` : 'none'}</dd>
            <dt className="text-gray-400">Config drift</dt><dd>{view.config?.drifting_instances ?? 0} instances behind version {view.config?.version}</dd>
            <dt className="text-gray-400">Runs in range</dt><dd>{view.runs?.window ?? 0}</dd>
          </dl>
        </Panel> : null}
        {view.use ? <Panel title="Tool and MCP use vs use list" view={view}>
          <p className="text-xs text-gray-300">{view.use.allow} allowed · {view.use.deny} denied · {view.use.would_deny} would deny</p>
          <ul className="text-xs max-h-40 overflow-auto">{view.use.tools.map(t => <li key={`${t.tool}:${t.verdict}`} className="flex justify-between gap-2"><span className="truncate" title={t.tool}>{t.tool}</span><span className="text-gray-400 whitespace-nowrap">{t.verdict.replaceAll('_', ' ')} {t.count}</span></li>)}</ul>
        </Panel> : null}
      </div>
      {view.departments && view.departments.length ? <Panel title="Departments" view={view}><Children rows={view.departments} label="Departments" ws={wsOf} /></Panel> : null}
      {view.workspaces ? <Panel title="Workspaces" view={view}><Children rows={view.workspaces} label="Workspaces" ws={wsOf} /></Panel> : null}
      {view.onboarding_queue ? <Panel title="Onboarding queue" view={view}>
        {view.onboarding_queue.length ? <ul className="text-xs">{view.onboarding_queue.map(a => <li key={a.id} className="flex gap-2"><Link className="text-cyan-300 underline truncate" to={applicationPage(a.id, a.workspace_id)}>{a.name}</Link><span className="text-gray-400">{stateLabel(a.state)}</span></li>)}</ul> : <p className="text-xs text-gray-400">Nothing waiting.</p>}
      </Panel> : null}
      {view.conformance ? <Panel title="Department policy conformance" view={view}>
        {view.conformance.length ? <ul className="text-xs">{view.conformance.map(a => <li key={a.id} className="flex gap-2"><Link className="text-cyan-300 underline truncate" to={applicationPage(a.id, a.workspace_id)}>{a.name}</Link><span className="text-gray-400">{a.config_drift} drifting · {a.would_deny} would deny</span></li>)}</ul> : <p className="text-xs text-gray-400">Every application conforms.</p>}
      </Panel> : null}
      {Array.isArray(view.applications) && level === 'workspace' ? <Panel title="Applications" view={view}>
        {view.applications.length ? <ul className="text-xs space-y-1">{view.applications.map(a => <li key={a.id} className="flex items-center gap-2 min-w-0">
          <Link className="text-cyan-300 underline truncate" to={applicationPage(a.id, id)} title={`${a.name} / ${a.environment}`}>{a.name} / {a.environment}</Link>
          <Status status={a.status} reason={a.reason} explanation={stateLabel(a.state)} /><span className="text-gray-400 whitespace-nowrap">{a.runs} runs · {a.agents_connected}/{a.agents_expected} agents</span></li>)}</ul> : <p className="text-xs text-gray-400">No applications.</p>}
      </Panel> : null}
    </> : null}
  </div>
}
