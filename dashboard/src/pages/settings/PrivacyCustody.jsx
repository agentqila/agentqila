import React, { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import PageFrame from '../../components/ds/PageFrame'
import { Pill, Section } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import { SettingsTabs } from './SettingsPages'
import * as c from '../../ds/privacyCustodyView'

const INPUT = 'bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50'
const TONE = { requested: 'info', approved: 'ok', released: 'ok', expired: 'warn' }

async function readJson(path, init) {
  const r = await apiFetch(path, init)
  const j = await r.json().catch(() => ({}))
  return { ok: r.ok, status: r.status, body: j }
}

async function load() {
  const r = await readJson('/api/privacy/reident')
  if (r.status === 403) throw new Error('Needs a signed-in member of this workspace')
  if (!r.ok) throw new Error(r.body.error || `HTTP ${r.status}`)
  return r.body
}

function RequestForm({ onDone }) {
  const [pseudonym, setPseudonym] = useState('')
  const [reason, setReason] = useState('')
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const problem = pseudonym || reason ? c.requestProblem(pseudonym, reason) : null
  async function submit(e) {
    e.preventDefault()
    setBusy(true); setMsg(null)
    try {
      const r = await readJson('/api/privacy/reident', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(c.requestBody(pseudonym, reason)) })
      if (r.ok) { setPseudonym(''); setReason(''); setMsg({ ok: true, text: 'Request recorded. Two custodians other than you must approve it.' }); onDone() }
      else setMsg({ ok: false, text: c.errorText(r.body.error) })
    } catch { setMsg({ ok: false, text: 'Could not reach the server.' }) } finally { setBusy(false) }
  }
  return (
    <form onSubmit={submit} className="space-y-2" data-testid="reident-form">
      <div className="flex gap-2 items-center flex-wrap">
        <label className="cc-text-label text-gray-400 flex items-center gap-1">Pseudonym
          <input className={INPUT} aria-label="Pseudonym" value={pseudonym} maxLength={16} onChange={e => setPseudonym(e.target.value)} placeholder="16 characters" autoComplete="off" spellCheck={false} />
        </label>
        <label className="cc-text-label text-gray-400 flex items-center gap-1">Reason
          <input className={INPUT} aria-label="Reason" value={reason} maxLength={c.MAX_REASON} onChange={e => setReason(e.target.value)} placeholder="why this person must be identified" size={40} />
        </label>
        <button type="submit" className={BTN} disabled={busy || !pseudonym || !reason || !!problem}>Request re-identification</button>
      </div>
      <p className="cc-text-meta text-gray-500">{c.REASON_NOTE}</p>
      {problem ? <p role="status" className="cc-text-meta text-yellow-300">{problem}</p> : null}
      {msg ? <p role="status" className={`cc-text-meta ${msg.ok ? 'text-green-300' : 'text-red-300'}`}>{msg.text}</p> : null}
    </form>
  )
}

function Requests({ rows, onChanged }) {
  const [busyId, setBusyId] = useState('')
  const [msg, setMsg] = useState(null)
  async function approve(id) {
    setBusyId(id); setMsg(null)
    try {
      const r = await readJson(`/api/privacy/reident/${encodeURIComponent(id)}/approve`, { method: 'POST' })
      if (r.ok) onChanged(); else setMsg(c.errorText(r.body.error))
    } catch { setMsg('Could not reach the server.') } finally { setBusyId('') }
  }
  if (!rows.length) return <p className="cc-text-meta text-gray-500">No re-identification requests in this workspace.</p>
  return (
    <div className="space-y-2">
      <table className="w-full" data-testid="reident-list">
        <thead><tr className="cc-text-label text-gray-500 text-left"><th className="font-normal pr-3">Pseudonym</th><th className="font-normal pr-3">Reason</th><th className="font-normal pr-3">Requested by</th><th className="font-normal pr-3">Status</th><th className="font-normal pr-3">Expiry</th><th className="font-normal pr-3">Action</th></tr></thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.id} className="border-t border-white/5 align-top" data-testid={`reident-${r.id}`}>
              <td className="py-1.5 pr-3 text-xs font-mono text-gray-200">{r.pseudonym}</td>
              <td className="py-1.5 pr-3 text-xs text-gray-300">{r.reason}</td>
              <td className="py-1.5 pr-3 text-xs text-gray-300">{r.requestedBy}</td>
              <td className="py-1.5 pr-3 text-xs"><Pill tone={TONE[r.state] || 'info'}>{r.statusLabel}</Pill>{r.progress ? <div className="cc-text-label text-gray-500">{r.progress}</div> : null}</td>
              <td className="py-1.5 pr-3 text-xs font-mono text-gray-400">{r.expiryText}</td>
              <td className="py-1.5 pr-3 text-xs">
                {r.canApprove ? <button type="button" className={BTN} disabled={busyId === r.id} onClick={() => approve(r.id)} aria-label={`Approve request for ${r.pseudonym}`}>Approve</button>
                  : r.whyNot ? <span className="cc-text-label text-gray-500">{r.whyNot}</span> : null}
              </td>
            </tr>))}
        </tbody>
      </table>
      {msg ? <p role="alert" className="cc-text-meta text-red-300">{msg}</p> : null}
    </div>
  )
}

export default function PrivacyCustodyPage() {
  const [{ data, loading, error }, reload] = useLoad(load)
  const me = useStore(s => s.user?.username)
  const permissions = useStore(s => s.permissions)
  const rows = data ? c.requestRows(data.requests, { me, permissions }) : []
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Settings: re-identification custody</h1>} title="Settings: re-identification custody" about="Ask to link a pseudonym back to a person, and approve such a request as a custodian. Pseudonymised data is still personal data." testid="settings-page">
      <SettingsTabs />
      <p className="rounded-lg border border-yellow-400/30 p-3 text-xs text-yellow-100" data-testid="custody-note">{c.CUSTODY_NOTE}</p>
      {error ? <p className="text-xs text-gray-500 font-mono" role="status">Unavailable: {error}</p> : loading || !data ? <div className="skeleton h-20" /> : (
        <>
          <Section title="Request re-identification" hint="Needs a pseudonym stored in this workspace and a reason." testid="custody-request">
            {c.mayRequest(permissions) ? <RequestForm onDone={reload} /> : <p className="cc-text-meta text-gray-500">Your role cannot request re-identification.</p>}
          </Section>
          <Section title="Requests" hint="Newest first. No name is shown, only the pseudonym." testid="custody-requests">
            <Requests rows={rows} onChanged={reload} />
          </Section>
        </>)}
      <InfoTip label="About custody">Approving needs the custodian role and a person other than the requester. The server checks both again on every step.</InfoTip>
    </PageFrame>
  )
}
