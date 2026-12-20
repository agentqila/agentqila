import React, { useEffect, useState } from 'react'
import InfoTip from './InfoTip'
import Collapsible from './Collapsible'
import ConfirmDialog from './ConfirmDialog'
import Modal from './Modal'
import NoData from './NoData'
import LoadNotes from './LoadNotes'
import useLoad from './useLoad'
import useTableFilter from './TableFilter'
import { Pill, DisabledAction, TH, TD } from './Wf'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import {
  EXPECT_DAY_CHOICES, EXPECT_CAP_CHOICES, EXPECT_DEFAULT_DAYS, EXPECT_DEFAULT_CAP, EXPECT_CONFIRM_TEXT, EXPECT_REASON, WEEKDAYS,
  windowText, expectProblems, previewQuery, expectBody, previewModel, bandText, expiryInfo, suppressedText, reviewCount,
  ownerOptions, fmtTime, ASSIGN_REASON,
} from '../../ds/incidentsBoard'
import Alert from './Alert'

const LABEL = 'text-[11px] font-mono text-gray-500'
const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono focus:outline-none focus:border-cyan-500/40'
const HOURS = Array.from({ length: 25 }, (_, i) => i)

const errorText = (r, body) => {
  const code = body && (body.error || body.detail)
  if (r.status === 403) return 'Your role may not do this.'
  if (r.status === 404) return 'It no longer exists.'
  if (r.status === 409 && code === 'preview_not_computable') return 'Type the confirmation word to continue.'
  if (r.status === 409) return 'It was changed by someone else just now. Close this and reload.'
  if (code === 'reason_required') return 'Say why: a reason is required.'
  if (code === 'bad_days') return 'Choose 1 to 180 days.'
  if (code === 'owner_not_found') return 'That person or group could not be found, or is disabled.'
  return String(code || `The change was not saved (HTTP ${r.status}).`)
}

async function post(path, body) {
  const r = await apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let out = null
  try { out = await r.json() } catch { out = null }
  if (!r.ok) throw new Error(errorText(r, out))
  return out
}

/* "This is expected": what is covered (series, scope, band), when (recurrence), for how long, why, and what it would
   have hidden over the last 30 days. Two steps: this form, then a confirmation that restates it. */
export function ExpectDialog({ inc, onClose, onDone }) {
  const s = inc.summary || {}
  const unit = s.unit || ''
  const [form, setForm] = useState({ reason: '', days: EXPECT_DEFAULT_DAYS, cap_factor: EXPECT_DEFAULT_CAP, recurring: false, weekdays: [], start_hour: 9, end_hour: 17 })
  const [typed, setTyped] = useState('')
  const [step, setStep] = useState('form')
  const [touched, setTouched] = useState(false)
  const [pv, setPv] = useState(null)
  const set = (k, v) => setForm(f => ({ ...f, [k]: v }))
  const q = previewQuery(form)
  useEffect(() => {
    let live = true
    setPv(null)
    const t = setTimeout(() => {
      fetchJson(`/api/incidents/${inc.id}/expect/preview?${q}`).then(d => { if (live) setPv(d) }, e => { if (live) setPv({ error: e.message || 'unavailable' }) })
    }, 250)
    return () => { live = false; clearTimeout(t) }
  }, [inc.id, q])
  const model = previewModel(pv)
  const band = pv && pv.band
  const problems = expectProblems(form)
  const confirmed = !model.needsConfirm || typed.trim() === EXPECT_CONFIRM_TEXT
  const toggleDay = (d) => set('weekdays', form.weekdays.includes(d) ? form.weekdays.filter(x => x !== d) : [...form.weekdays, d])
  const scopeText = !inc.scope || inc.scope === 'all' ? 'all traffic' : inc.scope
  const summary = `${s.title || inc.series} for ${scopeText}${band ? `, ${bandText(band, unit)}` : ''}, ${windowText(form.recurring ? { days: form.weekdays, start_hour: form.start_hour, end_hour: form.end_hour } : null)}, for ${form.days} days`
  if (step === 'confirm') {
    return (
      <ConfirmDialog title={`Mark ${inc.number} as expected`} confirmLabel="Mark as expected" onClose={(r) => { if (r) onDone && onDone(r); else onClose() }}
        onConfirm={() => post(`/api/incidents/${inc.id}/expect`, expectBody(form, model.needsConfirm))}
        body={<div className="space-y-2 text-xs font-mono" data-testid="expect-confirm">
          <p>From now on, until it expires or you revoke it, this will be kept out of the incident list: <span className="text-white">{summary}</span>.</p>
          <p className="text-gray-400">Anything larger than the band still opens an incident, marked "exceeds expectation". Security stops are never hidden. This incident is resolved. Recorded in the audit log with your name and this reason: "{form.reason.trim()}".</p>
          <p className="text-gray-400" data-testid="expect-confirm-preview">{model.text}</p>
        </div>} />
    )
  }
  return (
    <Modal title={`This is expected: ${inc.number}`} onClose={onClose} testid="expect-dialog" wide>
      <div className="px-5 py-4 space-y-4 text-xs font-mono">
        <section data-testid="expect-scope" className="space-y-1">
          <div className="text-gray-100 font-bold">What it covers</div>
          <div className="text-gray-300">Measure: {s.title || inc.series}. Scope: {scopeText}. It covers values {band ? bandText(band, unit) : 'up to a cap worked out from what was seen'}, and nothing larger.</div>
          <label className="flex items-center gap-2 text-gray-400">Cap
            <select aria-label="How far above what you saw still counts as expected" className={INPUT} value={form.cap_factor} onChange={e => set('cap_factor', Number(e.target.value))}>
              {EXPECT_CAP_CHOICES.map(c => <option key={c} value={c}>{c} times the largest value seen{c === EXPECT_DEFAULT_CAP ? ' (default)' : ''}</option>)}
            </select>
            <InfoTip label="The cap">A larger value than this on the same measure is not hidden: it opens an incident marked "exceeds expectation". That is what stops a known change from hiding a real problem.</InfoTip>
          </label>
        </section>
        <section className="space-y-1" data-testid="expect-when">
          <div className="text-gray-100 font-bold">When</div>
          <label className="flex items-center gap-2 text-gray-300"><input type="radio" name="when" checked={!form.recurring} onChange={() => set('recurring', false)} /> Any time</label>
          <label className="flex items-center gap-2 text-gray-300"><input type="radio" name="when" checked={form.recurring} onChange={() => set('recurring', true)} /> Only on certain days and hours (UTC)</label>
          {form.recurring ? (
            <div className="ml-5 space-y-1" data-testid="expect-window">
              <div className="flex flex-wrap gap-2">{WEEKDAYS.map((n, i) => (
                <label key={n} className="flex items-center gap-1 text-gray-400"><input type="checkbox" checked={form.weekdays.includes(i)} onChange={() => toggleDay(i)} aria-label={n} /> {n.slice(0, 3)}</label>))}
                <span className={LABEL}>(none ticked means every day)</span></div>
              <div className="flex items-center gap-2 text-gray-400">From
                <select aria-label="Start hour" className={INPUT} value={form.start_hour} onChange={e => set('start_hour', Number(e.target.value))}>{HOURS.slice(0, 24).map(h => <option key={h} value={h}>{String(h).padStart(2, '0')}:00</option>)}</select>
                to
                <select aria-label="End hour" className={INPUT} value={form.end_hour} onChange={e => set('end_hour', Number(e.target.value))}>{HOURS.slice(1).map(h => <option key={h} value={h}>{String(h).padStart(2, '0')}:00</option>)}</select>
                UTC <InfoTip label="Past midnight">An end hour earlier than the start hour runs past midnight into the next day. The whole detection window must fall inside it.</InfoTip></div>
            </div>) : null}
        </section>
        <section className="space-y-1">
          <label className="flex items-center gap-2 text-gray-100 font-bold">Expires after
            <select aria-label="Expires after" className={INPUT} value={form.days} onChange={e => set('days', Number(e.target.value))}>
              {EXPECT_DAY_CHOICES.map(d => <option key={d} value={d}>{d} days{d === EXPECT_DEFAULT_DAYS ? ' (default)' : ''}</option>)}
            </select>
            <InfoTip label="Why it expires">Every expectation expires (at most 180 days) and is listed for review in its last week, so a forgotten one cannot hide problems for long.</InfoTip>
          </label>
        </section>
        <section className="space-y-1">
          <label className="block text-gray-100 font-bold" htmlFor="expect-reason">Why is this expected?</label>
          <textarea id="expect-reason" className={`${INPUT} w-full`} rows={2} maxLength={500} placeholder="For example: load test of the new agent until Friday" value={form.reason}
            onChange={e => { set('reason', e.target.value); setTouched(true) }} />
          {touched && problems.length ? <div className="text-amber-300" role="status">{problems.join(' ')}</div> : null}
        </section>
        <section className="rounded border border-white/10 p-3 space-y-1" data-testid="expect-preview" data-kind={model.kind}>
          <div className="text-gray-100 font-bold">What it would have done over the last 30 days</div>
          {model.kind === 'unavailable' || model.kind === 'error' ? <NoData id="inc.expect-preview" compact /> : null}
          <div className={model.kind === 'ok' ? 'text-emerald-200' : 'text-gray-300'} data-testid="expect-preview-text">{model.text}</div>
          {model.needsConfirm ? (
            <label className="block text-gray-400" data-testid="expect-typed">Because this cannot be checked, type <code className="text-cyan-300">{EXPECT_CONFIRM_TEXT}</code> to confirm:{' '}
              <input aria-label="Typed confirmation" className={INPUT} value={typed} onChange={e => setTyped(e.target.value)} /></label>) : null}
        </section>
      </div>
      <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/5">
        <button type="button" onClick={onClose} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Cancel</button>
        <button type="button" disabled={problems.length > 0 || !confirmed || model.kind === 'loading'} onClick={() => setStep('confirm')} data-testid="expect-review"
          className="px-3 py-1.5 rounded text-xs font-semibold disabled:opacity-50 bg-cyan-500/20 border border-cyan-500/30 text-cyan-200">Review</button>
      </div>
    </Modal>
  )
}

/* A confirmation with a reason (and optionally a number of days): revoke or renew an expectation. */
function ReasonConfirm({ title, confirmLabel, danger, withDays, body, run, onClose }) {
  const [reason, setReason] = useState('')
  const [days, setDays] = useState(EXPECT_DEFAULT_DAYS)
  return (
    <ConfirmDialog title={title} confirmLabel={confirmLabel} danger={danger} onClose={onClose}
      onConfirm={() => { if (!reason.trim()) return Promise.reject(new Error('Say why: a reason is required.')); return run(reason.trim(), days) }}
      body={<div className="space-y-2 text-xs font-mono">
        <p>{body}</p>
        {withDays ? <label className="flex items-center gap-2 text-gray-300">New expiry: after
          <select aria-label="New expiry" className={INPUT} value={days} onChange={e => setDays(Number(e.target.value))}>{EXPECT_DAY_CHOICES.map(d => <option key={d} value={d}>{d} days</option>)}</select> from now</label> : null}
        <label className="block text-gray-300">Reason (required)
          <textarea aria-label="Reason" className={`${INPUT} w-full mt-1`} rows={2} maxLength={500} value={reason} onChange={e => setReason(e.target.value)} /></label>
      </div>} />
  )
}

/* The review list: what is being ignored, until when, who set it, what it suppressed, with revoke and renew. */
export function ExpectationsInForce({ canAct, version, onChanged }) {
  const [d, reload] = useLoad(() => fetchJson('/api/expectations'), [version], { soft: { expectations: [] } })
  const [dialog, setDialog] = useState(null)
  const rows = (d.data && d.data.expectations) || []
  const f = useTableFilter(rows, ['series', 'series_title', 'scope', 'reason', 'created_by'], { noun: 'expectation' })
  const warn = reviewCount(rows)
  const done = (r) => { setDialog(null); if (r) { reload(); onChanged && onChanged() } }
  return (
    <Collapsible title="Expectations in force" summary={rows.length ? `${rows.length} in force${warn ? `, ${warn} to review` : ''}` : 'none'} testid="expectations-in-force" defaultOpen>
      <div className="space-y-2">
        <LoadNotes loads={[['expectations', d]]} />
        <p className={LABEL}>What is being kept out of the incident list on purpose. Each one expires; review it before it lapses. The detections it hides are still stored (marked suppressed), nothing is lost.{' '}
          <InfoTip label="What an expectation is">An expectation says "this measure being this high, in this scope, at these times, is known". Values beyond its band still open an incident.</InfoTip></p>
        {warn ? <div className="text-xs font-mono text-amber-300" role="status" data-testid="expectations-review-warning">{warn} expectation{warn === 1 ? '' : 's'} lapse{warn === 1 ? 's' : ''} within a week or already did. Renew or let {warn === 1 ? 'it' : 'them'} lapse.</div> : null}
        {d.loading && !d.data ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading expectations…</div>
          : !rows.length ? <div className="text-xs font-mono text-gray-400" data-testid="expectations-none">Nothing is being ignored. Open an incident and choose "This is expected" for a known change, such as a load test.</div>
          : (<>
            {f.bar}
            <table className="w-full text-xs font-mono" data-testid="expectations-table">
              <thead><tr><th className={TH}>What is ignored</th><th className={TH}>When</th><th className={TH}>Expires</th><th className={TH}>Set by</th><th className={TH}>Suppressed</th><th className={TH}>Beyond it</th><th className={TH} /></tr></thead>
              <tbody>{f.shown.map(e => {
                const x = expiryInfo(e)
                return (
                  <tr key={e.id} className="border-t border-white/5" data-testid="expectation-row" data-expectation={e.id}>
                    <td className={TD}><div className="text-gray-100">{e.series_title || e.series} <span className="text-gray-500">#{e.id}</span></div>
                      <div className="text-gray-400">{!e.scope || e.scope === 'all' ? 'all traffic' : e.scope}, {bandText({ side: e.side, limit: e.limit }, e.unit)}</div>
                      <div className="text-gray-500">{e.reason}</div></td>
                    <td className={TD}>{windowText(e.window)}</td>
                    <td className={TD}><Pill tone={x.tone}>{x.text}</Pill><div className="text-gray-500">{fmtTime(e.expires_at)}</div></td>
                    <td className={TD}>{e.created_by}<div className="text-gray-500">{fmtTime(e.created_at)}</div></td>
                    <td className={TD}>{suppressedText(e)}</td>
                    <td className={TD}>{e.exceeded ? `${e.exceeded} opened an incident` : 'none'}</td>
                    <td className={TD}>{canAct && e.status !== 'revoked' ? (
                      <span className="flex gap-1">
                        <button type="button" onClick={() => setDialog({ kind: 'renew', e })} className="px-2 py-1 rounded border border-white/10 text-gray-200 hover:text-white">Renew</button>
                        <button type="button" onClick={() => setDialog({ kind: 'revoke', e })} className="px-2 py-1 rounded border border-red-500/30 text-red-200 hover:text-white">Revoke</button></span>)
                      : e.status === 'revoked' ? null : <DisabledAction label="Revoke" reason={EXPECT_REASON} />}</td>
                  </tr>)
              })}</tbody>
            </table></>)}
      </div>
      {dialog && dialog.kind === 'revoke' ? <ReasonConfirm title={`Revoke expectation #${dialog.e.id}`} confirmLabel="Revoke" danger onClose={done}
        body="From now on this measure is judged like any other: if it goes out of its usual range, an incident opens. Detections already stored stay as they are. Recorded in the audit log."
        run={async (reason) => { await post(`/api/expectations/${dialog.e.id}/revoke`, { reason }); return true }} /> : null}
      {dialog && dialog.kind === 'renew' ? <ReasonConfirm title={`Renew expectation #${dialog.e.id}`} confirmLabel="Renew" withDays onClose={done}
        body="Sets the expiry to this many days from now (180 at most). Recorded in the audit log."
        run={async (reason, days) => { await post(`/api/expectations/${dialog.e.id}/renew`, { reason, days }); return true }} /> : null}
    </Collapsible>
  )
}

/* Give an incident an owner: a person or a group, or clear it. */
export function AssignDialog({ inc, onClose, onDone }) {
  const [d] = useLoad(() => fetchJson('/api/incidents/owners'), [])
  const [pick, setPick] = useState('')
  const opts = ownerOptions(d.data && d.data.owners)
  const none = !d.loading && !opts.users.length && !opts.groups.length
  const kind = opts.groups.some(g => g.value === pick) ? 'group' : 'user'
  return (
    <ConfirmDialog title={`Assign ${inc.number}`} confirmLabel={pick === '__clear' ? 'Clear the owner' : 'Assign'} onClose={(r) => { if (r) onDone && onDone(r); else onClose() }}
      onConfirm={() => {
        if (!pick) return Promise.reject(new Error('Choose a person or a group.'))
        if (pick === '__clear') return post(`/api/incidents/${inc.id}/assign`, { owner_type: 'unassigned' })
        return post(`/api/incidents/${inc.id}/assign`, { owner_type: kind, owner_id: pick })
      }}
      body={<div className="space-y-2 text-xs font-mono" data-testid="assign-dialog">
        {d.error ? <Alert>Could not load the people and groups: {d.error}</Alert> : null}
        {none ? <NoData id="inc.owners-empty" compact /> : null}
        <label className="block text-gray-300">Owner
          <select aria-label="Owner" className={`${INPUT} w-full mt-1`} value={pick} onChange={e => setPick(e.target.value)}>
            <option value="">Choose…</option>
            {opts.users.length ? <optgroup label="People">{opts.users.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</optgroup> : null}
            {opts.groups.length ? <optgroup label="Groups">{opts.groups.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</optgroup> : null}
            {inc.owner_type === 'user' || inc.owner_type === 'group' ? <option value="__clear">No owner (unassigned)</option> : null}
          </select></label>
        <p className="text-gray-500">Recorded in the audit log. <InfoTip label="About taking ownership">Recorded in the audit log and the incident history. Alerts for this incident then name the owner.</InfoTip></p>
      </div>} />
  )
}

export { ASSIGN_REASON }
