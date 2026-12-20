import { useCallback, useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { apiFetch } from '../api'
import { Pill } from '../components/ds/Wf'
import Alert from '../components/ds/Alert'
import EmptyState from '../components/ds/EmptyState'
import StatTile from '../components/ds/StatTile'
import LoadingSkeleton from '../components/LoadingSkeleton'
import { useWsTo } from '../components/ds/useHubBase'
import {
  COVERAGE_PATH, DAY_CHOICES, DEFAULT_DAYS, bypassNote, bypassText, breakdownRows, errorWords, failureView, labelRows, pctText,
  groupName, sortGroups, statusChip, targetBody, targetLine, trendPoints, trendSummary, wowText,
} from '../ds/coverageView'
import PageFrame from '../components/ds/PageFrame'
import CapabilityCoverage from '../components/ds/CapabilityCoverage'
import { parseWsPath } from '../shell'
import { useLocation } from 'react-router-dom'

// Enforcement coverage (Govern): what share of the model calls this workspace recorded went through governance, per application, with a
// trend and optional targets. Read-only except the target editor. The Rust core (cc-observe::coverage) computes every figure and status:
// this page words them. A group with no calls says "No traffic", a bypass the tripwire cannot see says "Not measured": never 0% or 100%.

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const FIELD = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'

async function getJson(path) {
  try {
    const r = await apiFetch(path, { keepSession: true })
    let data = {}
    try { data = await r.json() } catch { data = {} }
    return { status: r.status, data }
  } catch {
    return { status: 0, data: { error: 'request_failed' } }
  }
}

/** A small line of daily coverage. The summary sentence stands in for it (aria-label and the table below the detail). Gaps are gaps. */
export function Spark({ group, width = 96, height = 24 }) {
  const p = trendPoints(group)
  const summary = trendSummary(group)
  if (p.length < 2) return <span className="cc-text-label font-mono text-gray-500" data-testid="spark-none">{summary}</span>
  const lo = Math.min(...p.map(x => x.pct), 100), hi = 100
  const xs = i => 2 + (i * (width - 4)) / (p.length - 1)
  const ys = v => 2 + ((hi - v) * (height - 4)) / Math.max(hi - lo, 1)
  return (
    <svg role="img" aria-label={summary} width={width} height={height} viewBox={`0 0 ${width} ${height}`} className="inline-block text-cyan-300" data-testid="spark">
      <polyline fill="none" stroke="currentColor" strokeWidth="1.5" points={p.map((x, i) => `${xs(i).toFixed(1)},${ys(x.pct).toFixed(1)}`).join(' ')} />
    </svg>
  )
}

/** The limits sentence the server sends with every report. */
export function LimitsNote({ text }) {
  return text ? <p className="text-xs text-gray-400" data-testid="coverage-limits">{text}</p> : null
}

/** Why nothing is shown: switched off, denied, missing or failed, in words, with Retry only where it can help. */
export function FailureNotice({ status, data, onRetry }) {
  const f = failureView(status, data)
  return (
    <Alert tone={f.kind === 'error' ? 'error' : 'info'} title={f.title} testid="coverage-failure" data-kind={f.kind}
      action={f.retry ? <button type="button" className={BTN} onClick={onRetry} data-testid="coverage-retry">Retry</button> : null}>{f.body}</Alert>
  )
}

/** The headline tiles of the whole workspace (the server's workspace group). */
export function Headline({ group }) {
  const chip = statusChip(group)
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4 items-stretch" data-testid="coverage-tiles">
      <StatTile testid="tile-coverage" label="Governed calls" value={pctText(group.coverage_pct)} badge={<Pill tone={chip.tone}>{chip.text}</Pill>}
        sub={group.calls ? `${group.governed} of ${group.calls} recorded model calls. ${wowText(group)}` : 'No model calls recorded in this window.'} />
      <StatTile testid="tile-attested" label="Attributed to a verified identity" value={pctText(group.attested_pct)}
        sub="Calls whose decision was signed by the proxy or a governed client." />
      <StatTile testid="tile-bypass" label="Bypassed governance" value={bypassText(group)} sub={bypassNote(group) || 'Counted where the egress tripwire reports it.'} />
      <StatTile testid="tile-gaps" label="Ran while governance was down" value={String(group.degraded)}
        sub={`Fail-open calls. Also ${group.unsigned} unsigned and ${group.unknown} unclassified.`} />
    </div>
  )
}

/** The application table: worst first, each row a link to the detail. */
export function GroupTable({ groups, to }) {
  const rows = sortGroups(groups)
  return (
    <div className="overflow-x-auto" data-testid="coverage-table">
      <table className="w-full text-xs text-left">
        <caption className="sr-only">Enforcement coverage per application, lowest first</caption>
        <thead className="text-gray-400"><tr>
          <th scope="col" className="py-1.5 pr-3 font-semibold">Application</th><th scope="col" className="py-1.5 pr-3 font-semibold">Governed</th>
          <th scope="col" className="py-1.5 pr-3 font-semibold">Status</th><th scope="col" className="py-1.5 pr-3 font-semibold">Calls</th>
          <th scope="col" className="py-1.5 pr-3 font-semibold">Bypass</th><th scope="col" className="py-1.5 pr-3 font-semibold">Trend</th>
        </tr></thead>
        <tbody>
          {rows.map(g => {
            const chip = statusChip(g)
            return (
              <tr key={g.key} className="border-t border-white/5" data-testid={`coverage-row-${g.key}`}>
                <th scope="row" className="py-1.5 pr-3 font-medium text-gray-100">{g.key
                  ? <Link to={to(`${COVERAGE_PATH}/${encodeURIComponent(g.key)}`)} className="text-cyan-300 hover:underline">{groupName(g)}</Link>
                  : <span title="Model calls recorded with no application attached">{groupName(g)}</span>}</th>
                <td className="py-1.5 pr-3 font-mono tabular-nums">{pctText(g.coverage_pct)}</td>
                <td className="py-1.5 pr-3"><Pill tone={chip.tone}>{chip.text}</Pill></td>
                <td className="py-1.5 pr-3 font-mono tabular-nums">{g.calls}</td>
                <td className="py-1.5 pr-3 font-mono tabular-nums">{bypassText(g)}</td>
                <td className="py-1.5 pr-3"><Spark group={g} /></td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/** The target editor: the server validates every bound; this sends the form and shows its refusal in words. */
export function TargetEditor({ appKey, group, busy, message, onSave, onClear }) {
  const t = group.target || {}
  const [f, setF] = useState({ target_pct: t.target_pct ?? '', min_calls: t.min_calls ?? 10, window_days: t.window_days ?? 3, margin_pct: t.margin_pct ?? 2, alerts_on: !!t.alerts_on })
  const set = k => e => setF({ ...f, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value })
  const num = (k, label, min, max, step = 1) => (
    <label className="flex flex-col gap-1 text-xs text-gray-300">{label}
      <input type="number" className={FIELD} min={min} max={max} step={step} value={f[k]} onChange={set(k)} data-testid={`target-${k}`} />
    </label>
  )
  return (
    <form className="space-y-3" data-testid="target-editor" onSubmit={e => { e.preventDefault(); onSave(targetBody({ ...f, scope_kind: 'application', scope_id: appKey })) }}>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        {num('target_pct', 'Target (% governed)', 1, 100, 0.1)}{num('min_calls', 'Minimum calls per day', 1, 1000000)}
        {num('window_days', 'Days below target before an alert', 1, 30)}{num('margin_pct', 'Margin to clear (points)', 0, 50, 0.1)}
      </div>
      <label className="flex items-center gap-2 text-xs text-gray-300"><input type="checkbox" checked={f.alerts_on} onChange={set('alerts_on')} data-testid="target-alerts" />
        Raise an alert when coverage stays below the target</label>
      <p className="cc-text-label text-gray-500">Alerts stay off until you switch them on. A day with fewer calls than the minimum is not judged.</p>
      <div className="flex items-center gap-2">
        <button type="submit" className={BTN} disabled={busy} data-testid="target-save">Save target</button>
        {group.target ? <button type="button" className={BTN} disabled={busy} onClick={onClear} data-testid="target-clear">Remove target</button> : null}
      </div>
      {message ? <Alert tone={message.tone} testid="target-message">{message.text}</Alert> : null}
    </form>
  )
}

function RangePicker({ days, onChange }) {
  return (
    <label className="flex items-center gap-2 text-xs text-gray-300">Window
      <select className={FIELD} value={days} onChange={e => onChange(Number(e.target.value))} data-testid="coverage-days">
        {DAY_CHOICES.map(d => <option key={d} value={d}>Last {d} days</option>)}
      </select>
    </label>
  )
}

/** The list page body from plain props (the tests render it for each state). */
export function CoverageView({ overall, apps, limits, error, loading, days, onDays, onRetry, to = x => x, proxyRuns }) {
  return (
    <div className="space-y-4" data-testid="coverage-page">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Enforcement coverage</h1>} actions={<RangePicker days={days} onChange={onDays} />} />
      <p className="text-xs text-gray-400">The share of recorded model calls that went through governance. A call that was bypassed, ran while governance was unavailable, or could not be tied to a verified identity counts against it.</p>
      {error ? <FailureNotice status={error.status} data={error.data} onRetry={onRetry} /> : null}
      {loading && !error ? <div data-testid="coverage-loading" aria-busy="true"><LoadingSkeleton rows={4} /></div> : null}
      {!loading && !error && Number.isInteger(proxyRuns) && proxyRuns > 0 ? (<p className="text-xs text-gray-300 rounded border border-white/10 bg-white/5 p-3" data-testid="coverage-proxy-note"><b>{proxyRuns.toLocaleString('en-US')} runs</b> passed through the proxy in this window. They are governed by construction, so they are not counted as a percentage: the proxy cannot see a call that skipped it. The figures below come from embedded agents, which report every model call.</p>) : null}
      {!loading && !error && overall ? <Headline group={overall} /> : null}
      {!loading && !error && apps && !apps.length ? <EmptyState testid="coverage-empty" title="No applications yet" body="Coverage is built from the execution events an embedded agent reports: each model call it makes, and whether it went through governance. Calls that only pass through the proxy do not produce those events, so nothing shows until an embedded agent reports. Issue an embedded credential in a workspace and run an agent with the SDK." action={{ label: 'Open Connect', to: to('/connect') }} /> : null}
      {!loading && !error && apps && apps.length ? <GroupTable groups={apps} to={to} /> : null}
      {!loading && !error ? <LimitsNote text={limits} /> : null}
    </div>
  )
}

/** The detail body of one application. */
export function DetailView({ group, limits, error, loading, days, onDays, onRetry, to = x => x, appKey, editor }) {
  const rows = group ? breakdownRows(group) : []
  const nodes = group ? labelRows(group).slice(0, 12) : []
  const chip = group ? statusChip(group) : null
  return (
    <div className="space-y-4" data-testid="coverage-detail">
      <PageFrame
        heading={<h1 className="text-lg font-bold text-white">{group ? groupName(group) : appKey}</h1>}
        chips={<Link to={to(COVERAGE_PATH)} className="cc-text-meta text-cyan-300 hover:underline" data-testid="coverage-back">All applications</Link>}
        actions={<RangePicker days={days} onChange={onDays} />} />
      {error ? <FailureNotice status={error.status} data={error.data} onRetry={onRetry} /> : null}
      {loading && !error ? <div data-testid="coverage-loading" aria-busy="true"><LoadingSkeleton rows={4} /></div> : null}
      {group && !error ? (
        <>
          <div className="flex items-center gap-2 flex-wrap"><span className="text-2xl font-bold font-mono tabular-nums text-white" data-testid="detail-pct">{pctText(group.coverage_pct)}</span>
            <Pill tone={chip.tone}>{chip.text}</Pill><span className="text-xs text-gray-400">{wowText(group)}</span></div>
          {targetLine(group) ? <p className="text-xs text-gray-400" data-testid="detail-target">{targetLine(group)}</p> : null}
          <section className="glass-card p-4 space-y-2" aria-label="Trend" data-testid="detail-trend">
            <h2 className="text-sm font-bold text-white">Trend</h2>
            <Spark group={group} width={320} height={56} />
            <p className="text-xs text-gray-400">{trendSummary(group)}</p>
          </section>
          <section className="glass-card p-4 space-y-2" aria-label="What did not go through governance" data-testid="detail-breakdown">
            <h2 className="text-sm font-bold text-white">What did not go through governance</h2>
            <dl className="grid grid-cols-[1fr_auto] gap-x-4 gap-y-1 text-xs text-gray-300">
              {rows.map(r => <div key={r.kind} className="contents"><dt>{r.label}</dt><dd className="font-mono tabular-nums text-right" data-testid={`breakdown-${r.kind}`}>{r.count}</dd></div>)}
            </dl>
            {bypassNote(group) ? <p className="text-xs text-amber-200/80" data-testid="detail-bypass-note">{bypassNote(group)}</p> : null}
            {nodes.length ? (
              <ul className="text-xs text-gray-300 space-y-0.5" data-testid="detail-nodes">
                {nodes.map(n => <li key={`${n.bucket}:${n.label}`}><span className="font-mono">{n.label}</span> <span className="text-gray-500">({n.bucket})</span> <span className="font-mono tabular-nums">{n.count}</span></li>)}
              </ul>) : null}
            <p className="text-xs text-gray-400" data-testid="detail-fix">To bring these calls under governance, route the application through the proxy or a governed client: see the Autowire guide (docs/autowire.md).</p>
          </section>
          <section className="glass-card p-4 space-y-2" aria-label="Target" data-testid="detail-target-section">
            <h2 className="text-sm font-bold text-white">Target</h2>
            {editor}
          </section>
          <LimitsNote text={limits} />
        </>
      ) : null}
    </div>
  )
}

const mapFail = r => ({ status: r.status, data: r.data })

/** The list route. */
export default function Coverage() {
  const { application, ws: wsParam } = useParams()
  const { pathname } = useLocation()
  // /w/:ws/governance/coverage carries the workspace in the path; the unprefixed local route uses the default workspace.
  const ws = wsParam || (parseWsPath(pathname) || {}).ws || 'ws_default'
  if (application) return <CoverageDetail application={decodeURIComponent(application)} />
  return <><CoverageList /><div className="mt-6"><CapabilityCoverage key={ws} workspace={ws} /></div></>
}

function useDays() {
  const [days, setDays] = useState(DEFAULT_DAYS)
  return [days, setDays]
}

function CoverageList() {
  const to = useWsTo()
  const [days, setDays] = useDays()
  const [state, setState] = useState({ loading: true, error: null, overall: null, apps: null, limits: '' })
  const load = useCallback(() => {
    setState(s => ({ ...s, loading: true, error: null }))
    return Promise.all([getJson(`/api/governance/coverage?days=${days}&group_by=workspace`), getJson(`/api/governance/coverage?days=${days}&group_by=application`)]).then(([w, a]) => {
      if (w.status !== 200) return setState({ loading: false, error: mapFail(w), overall: null, apps: null, limits: '' })
      if (a.status !== 200) return setState({ loading: false, error: mapFail(a), overall: null, apps: null, limits: '' })
      setState({ loading: false, error: null, overall: w.data.groups[0] || null, apps: a.data.groups || [], limits: a.data.limits || '', proxyRuns: (w.data.proxy_observed || {}).runs })
    })
  }, [days])
  useEffect(() => { load() }, [load])
  return <CoverageView {...state} days={days} onDays={setDays} onRetry={load} to={to} />
}

function CoverageDetail({ application }) {
  const to = useWsTo()
  const [days, setDays] = useDays()
  const [state, setState] = useState({ loading: true, error: null, group: null, limits: '' })
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState(null)
  const load = useCallback(() => {
    setState(s => ({ ...s, loading: true, error: null }))
    return getJson(`/api/governance/coverage/${encodeURIComponent(application)}?days=${days}`).then(r => {
      if (r.status !== 200) return setState({ loading: false, error: mapFail(r), group: null, limits: '' })
      setState({ loading: false, error: null, group: r.data.groups[0] || null, limits: r.data.limits || '' })
    })
  }, [application, days])
  useEffect(() => { load() }, [load])
  const put = async body => {
    setBusy(true); setMessage(null)
    try {
      const r = await apiFetch('/api/governance/coverage/targets', { method: 'PUT', keepSession: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      let data = {}
      try { data = await r.json() } catch { data = {} }
      if (r.status === 200) { setMessage({ tone: 'ok', text: data.cleared ? 'Target removed. The change is in the audit log.' : 'Target saved. The change is in the audit log.' }); await load() }
      else if (r.status === 422) setMessage({ tone: 'error', text: errorWords(data.errors) })
      else if (r.status === 403) setMessage({ tone: 'error', text: 'Only a workspace administrator can change a target.' })
      else setMessage({ tone: 'error', text: 'The target could not be saved. Nothing was changed.' })
    } catch { setMessage({ tone: 'error', text: 'The target could not be saved. Nothing was changed.' }) }
    setBusy(false)
  }
  const editor = state.group ? (
    <TargetEditor key={`${application}:${state.group.target ? state.group.target.target_pct : 'none'}`} appKey={application} group={state.group} busy={busy} message={message}
      onSave={put} onClear={() => put({ scope_kind: 'application', scope_id: application, target_pct: null })} />) : null
  return <DetailView {...state} appKey={application} days={days} onDays={setDays} onRetry={load} to={to} editor={editor} />
}
