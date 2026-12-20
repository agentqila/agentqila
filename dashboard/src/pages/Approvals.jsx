import React, { useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import useLoad from '../components/ds/useLoad'
import LoadNotes from '../components/ds/LoadNotes'
import { Pill, Section, TH, TD, DisabledAction } from '../components/ds/Wf'
import EmptyState from '../components/ds/EmptyState'
import NoData from '../components/ds/NoData'
import InfoTip from '../components/ds/InfoTip'
import Collapsible from '../components/ds/Collapsible'
import ConfirmDialog from '../components/ds/ConfirmDialog'
import useTableFilter from '../components/ds/TableFilter'
import { apiFetch } from '../api'
import { fetchJson } from '../runsShared'
import {
  VIEWS, DEFINITIONS, statusInfo, buttonsFor, chipCounts, byChip, emptyState, listUrl, fmtTime, eventLine, twoKeyModel,
  changeError, checkDialog, approvalIdParam,
} from '../ds/approvalsView'
import { approvalsStory } from '../ds/tabStories'
import StoryTip from '../components/ds/StoryTip'
import PageFrame from '../components/ds/PageFrame'

const LABEL = 'text-[11px] font-mono text-gray-500'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'
const FIELD = 'w-full rounded border border-white/10 bg-black/30 px-2 py-1.5 text-xs font-mono text-gray-200'

function Definitions() {
  return (
    <Collapsible title="What these words mean" summary="approval, two-person rule, separation of duties, two-key" testid="approval-definitions">
      <dl className="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs font-mono">
        {Object.entries(DEFINITIONS).map(([k, d]) => (
          <div key={k} data-testid={`definition-${k}`}>
            <dt className="text-gray-100 font-bold">{d.term} <InfoTip label={`What ${d.term} means`}>{d.plain} For example: {d.example}</InfoTip></dt>
            <dd className="text-gray-400 mt-1">{d.plain}</dd>
          </div>))}
      </dl>
    </Collapsible>
  )
}

/* The reason (and, for a delegate, the person) is collected here; the dialog sends it to the server, which asks the
   policy engine before anything is changed. */
function ActionDialog({ request, action, onClose, onDone }) {
  const [reason, setReason] = useState('')
  const [to, setTo] = useState('')
  const send = async () => {
    const problem = checkDialog(action.id, reason, to)
    if (problem) throw new Error(problem)
    const r = await apiFetch(`/api/approvals/${encodeURIComponent(request.id)}/${action.id}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason: reason.trim(), expected_version: request.version, ...(action.needsTo ? { to: to.trim() } : {}) }),
    })
    let body = null
    try { body = await r.json() } catch { body = null }
    if (!r.ok) throw new Error(changeError(r.status, body))
    onDone && onDone(body)
    return body
  }
  return (
    <ConfirmDialog title={`${action.label}: ${request.name}`} confirmLabel={action.confirm} danger={!!action.danger} onConfirm={send} onClose={onClose}
      body={(
        <div className="space-y-2">
          <p>{action.body}</p>
          {action.needsTo ? (
            <label className="block text-xs font-mono text-gray-400">Delegate to
              <input className={FIELD} value={to} onChange={e => setTo(e.target.value)} data-testid="approval-to" aria-label="Person to delegate to" />
            </label>) : null}
          <label className="block text-xs font-mono text-gray-400">Reason (required)
            <textarea className={FIELD} rows={3} value={reason} onChange={e => setReason(e.target.value)} data-testid="approval-reason" aria-label="Reason" />
          </label>
        </div>)} />
  )
}

function Detail({ id, onChanged }) {
  const [d, reload] = useLoad(() => fetchJson(`/api/approvals/${encodeURIComponent(id)}`), [id])
  const [dialog, setDialog] = useState(null)
  if (d.loading && !d.data) return <div className="text-xs text-cyan-400 font-mono animate-pulse" data-testid="approval-loading">Loading the request…</div>
  if (d.error) return <div className="text-xs text-red-300 font-mono" role="alert">This request could not be opened: {d.error}</div>
  const { request: r, can, two_key: tk } = d.data
  const buttons = buttonsFor(can)
  const key = twoKeyModel(tk)
  const done = () => { setDialog(null); reload(); onChanged && onChanged() }
  return (
    <div className="space-y-3" data-testid="approval-detail" data-request={r.id}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className="text-sm text-white font-bold">{r.name}</span>
        <Pill tone={statusInfo(r.status).tone} title={statusInfo(r.status).help}>{statusInfo(r.status).label}</Pill>
        {r.environment ? <Pill tone="info" title="The environment of the asset">{r.environment}</Pill> : null}
      </div>
      <div className="text-xs font-mono text-gray-300" data-testid="approval-explain">{r.explain}</div>
      <div className="text-[11px] font-mono text-gray-500">{r.kind} · scope {r.scope} · submitted by {r.submitter} · version {r.version}</div>
      {key ? (
        <div className="text-xs font-mono" data-testid="approval-two-key">
          <div className={H}>Two keys <InfoTip label="Two-key">{DEFINITIONS.two_key.plain}</InfoTip></div>
          <ul className="mt-1 space-y-0.5">{key.rows.map(k => <li key={k.org} className="text-gray-300">{k.org}: {k.held ? <>key held by <span className="text-white">{k.by}</span></> : <span className="text-amber-300">key missing</span>}</li>)}</ul>
        </div>) : null}
      <div className="text-xs font-mono"><div className={H}>History</div>
        <ul className="mt-1 space-y-0.5" data-testid="approval-events">{(r.events || []).map((e, i) => { const l = eventLine(e); return <li key={i} className="text-gray-400">{l.when} · {l.actor} · {l.action}{l.reason ? <span className="text-gray-500"> · {l.reason}</span> : null}</li> })}</ul></div>
      <div className="flex gap-2 flex-wrap items-center" data-testid="approval-actions">
        {buttons.map(b => b.allowed
          ? <button key={b.id} type="button" onClick={() => setDialog(b)} data-testid={`approval-${b.id}`}
              className="px-3 py-1.5 rounded border border-white/10 bg-white/5 text-gray-100 hover:bg-white/10 text-xs font-mono">{b.label}</button>
          : <DisabledAction key={b.id} label={b.label} reason={b.text || 'The server did not allow this.'} danger={!!b.danger} />)}
        {!buttons.length ? <span className={LABEL}>No action applies to a request in this state.</span> : null}
      </div>
      {dialog ? <ActionDialog request={r} action={dialog} onClose={() => setDialog(null)} onDone={done} /> : null}
    </div>
  )
}

function Queue({ rows, selected, onSelect }) {
  const f = useTableFilter(rows, ['name', 'scope', 'submitter', 'status', 'environment'], { noun: 'request', label: 'Filter requests' })
  return (
    <div className="space-y-2">
      <p className="text-xs text-gray-500 font-mono" data-testid="approvals-level-note">Decided per catalog node by each approver's grant. Requests are not recorded per department or workspace, so there is no level to switch here.</p>
      {f.bar}
      <table className="w-full text-xs font-mono" data-testid="approval-table">
        <thead><tr><th className={TH}>Request</th><th className={TH}>Status</th><th className={TH}>Scope</th><th className={TH}>Submitted by</th><th className={TH}>Environment</th><th className={TH} /></tr></thead>
        <tbody>{f.shown.map(r => (
          <tr key={r.id} className={`border-t border-white/5 ${selected === r.id ? 'bg-cyan-500/5' : ''}`} data-testid="approval-row">
            <td className={TD}><span className="text-gray-100">{r.name}</span> <span className="text-gray-500">{r.kind}</span></td>
            <td className={TD}><Pill tone={statusInfo(r.status).tone} title={statusInfo(r.status).help}>{statusInfo(r.status).label}</Pill></td>
            <td className={TD}>{r.scope}</td><td className={TD}>{r.submitter}</td><td className={TD}>{r.environment || ''}</td>
            <td className={TD}><button type="button" aria-pressed={selected === r.id} onClick={() => onSelect(selected === r.id ? null : r.id)}
              className="px-2 py-1 rounded border border-white/10 text-gray-200 hover:text-white">Review</button></td>
          </tr>))}</tbody>
      </table>
    </div>
  )
}

/* The approval queue: who is asking to register what, and what you may do about it. The page decides nothing: the
   server asks the policy engine and says, for each button, whether it is allowed and why not. */
export default function Approvals() {
  const [view, setView] = useState('pending')
  const [chip, setChip] = useState('all')
  const [params] = useSearchParams()
  const [selected, setSelected] = useState(() => approvalIdParam(params.get('id')))  // /approvals?id=<request id> opens that request (Overview links here)
  const [list, reload] = useLoad(() => fetchJson(listUrl(view)), [view], { soft: null })
  const rows = useMemo(() => (list.data && list.data.requests) || [], [list.data])
  const backend = list.data && list.data.backend
  const shown = byChip(rows, chip)
  const empty = emptyState(backend, view, rows.length > 0)
  const story = list.data ? approvalsStory({ backend, rows, view: VIEWS.find(v => v.id === view), open: byChip(rows, 'open') }) : null
  return (
    <div className="space-y-4" data-testid="approvals-page">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Approvals</h1>} about="Requests to register an agent, tool or server, and who may approve them."
        chips={<StoryTip story={story} onSelect={setSelected} testid="approvals-story" />} />
      <LoadNotes loads={[['approval queue', list]]} />
      <Definitions />
      <Section title="Queue" testid="approval-queue"
        hint={<>Who decides is asked of the policy engine for each request <InfoTip label="Who may approve">You may approve a request only if the approve permission reaches its scope through the catalog, your organization, your groups and the asset's environment. The buttons below show what the server allows you.</InfoTip></>}>
        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex gap-1" role="tablist" aria-label="Which requests">
            {VIEWS.map(v => (
              <button key={v.id} type="button" role="tab" aria-selected={view === v.id} title={v.help} onClick={() => { setView(v.id); setSelected(null) }}
                className={`px-3 py-1 text-xs font-mono rounded ${view === v.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{v.label}</button>))}
          </div>
          <div className="flex gap-1 flex-wrap items-center ml-auto" role="group" aria-label="Status">
            <span className={LABEL}>Status</span>
            {chipCounts(rows).map(c => (
              <button key={c.id} type="button" aria-pressed={chip === c.id} onClick={() => setChip(c.id)}
                className={`px-2 py-1 text-xs font-mono rounded ${chip === c.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>{c.label} ({c.count})</button>))}
          </div>
        </div>
        {list.loading && !list.data ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading the queue…</div>
          : shown.length ? <Queue rows={shown} selected={selected} onSelect={setSelected} />
          : list.data ? (
            <div data-testid="approvals-empty">
              <EmptyState testid="approvals-empty-state" title={empty.title} body={empty.body} />
              {empty.kind === 'no-backend' ? <NoData id="approvals.backend" className="mt-2" /> : null}
            </div>)
          : null}
      </Section>
      {selected ? (
        <section className="glass-card p-4" data-testid="approval-detail-card" aria-label="Review this request">
          <Detail id={selected} onChanged={reload} />
        </section>) : null}
    </div>
  )
}
