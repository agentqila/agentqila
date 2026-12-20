import { useState } from 'react'
import Alert from './Alert'
import InfoTip from './InfoTip'
import useLoad from './useLoad'
import { useStore } from '../../store'
import { catalogApi } from '../../workspaceApi'
import { canRequestException, editRequest, exceptionActions, exceptionBody, exceptionChip, lockChip, policyValueText, setByChip } from '../../ds/registryView'

// An asset's effective policy: each setting it has today, its value, the Rule in words (Rust), who set it and the lock that applies
// (mandatory, or overridable down to a level). Rust (usage_registry effective_policy, policy_model) words and decides all of it. A
// locked setting offers Request exception; an admin can Edit a setting and decide the open exceptions. Fixed-set settings are
// dropdowns whose options come from the server (`options`); the owner is free text.

const TONE = { ok: 'text-emerald-300 border-emerald-400/40', warn: 'text-amber-300 border-amber-400/40', muted: 'text-gray-300 border-white/20', bad: 'text-red-300 border-red-400/40' }
const BTN = 'rounded border border-white/20 px-2 py-1 text-xs text-gray-200 hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const FIELD = 'rounded border border-white/20 bg-[#0b1220] px-2 py-1 text-xs text-gray-200'

function Chip({ chip, testid }) {
  return <span data-testid={testid} title={chip.title || ''} className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 cc-text-meta ${TONE[chip.tone] || TONE.muted}`}>
    <span aria-hidden="true">{chip.icon}</span>{chip.text}</span>
}

// One inline form per setting: `request` (an exception) or `edit` (a governance change). Either ends in a server answer shown as it is.
function SettingForm({ assetId, setting, mode, onDone, onCancel }) {
  const [reason, setReason] = useState('')
  const [days, setDays] = useState('14')
  const [value, setValue] = useState(setting.value == null ? '' : String(setting.value))
  const [state, setState] = useState({ busy: false, error: '' })
  const options = Array.isArray(setting.options) ? setting.options : null
  const submit = async (e) => {
    e.preventDefault()
    setState({ busy: true, error: '' })
    try {
      if (mode === 'request') await catalogApi.requestException(exceptionBody(assetId, setting.key, reason, days))
      else await catalogApi.registryWrite(editRequest(assetId, setting.key, value, reason))
      onDone()
    } catch (err) { setState({ busy: false, error: err && err.message ? String(err.message) : 'The change failed.' }) }
  }
  return <form onSubmit={submit} className="mt-2 flex flex-wrap items-end gap-2" data-testid={`policy-form-${mode}-${setting.key}`}>
    {mode === 'edit' ? <label className="cc-text-label text-gray-400 block">New value
      {options ? <select className={`${FIELD} block`} value={value} onChange={(e) => setValue(e.target.value)} aria-label={`New ${setting.label}`}>
        {!options.includes(value) ? <option value="">Not set</option> : null}{options.map((o) => <option key={o} value={o}>{o}</option>)}</select>
        : <input className={`${FIELD} block`} value={value} onChange={(e) => setValue(e.target.value)} aria-label={`New ${setting.label}`} maxLength={255} />}</label> : null}
    <label className="cc-text-label text-gray-400 block">Reason
      <input className={`${FIELD} block w-56`} value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} required aria-label="Reason" /></label>
    {mode === 'request' ? <label className="cc-text-label text-gray-400 block">For how many days
      <input className={`${FIELD} block w-20`} type="number" min="1" max="365" value={days} onChange={(e) => setDays(e.target.value)} aria-label="Days the exception lasts" /></label> : null}
    <button type="submit" className={BTN} disabled={state.busy || !reason.trim()}>{mode === 'request' ? 'Send request' : 'Save'}</button>
    <button type="button" className={BTN} onClick={onCancel}>Cancel</button>
    {state.error ? <span role="alert" className="cc-text-meta text-amber-300">{state.error}</span> : null}
  </form>
}

function Exceptions({ list, isAdmin, onChange }) {
  const [err, setErr] = useState('')
  if (!list.length) return null
  const decide = async (id, action) => { setErr(''); try { await catalogApi.decideException(id, action); onChange() } catch (e) { setErr(e && e.message ? String(e.message) : 'The change failed.') } }
  return <div className="space-y-1" data-testid="policy-exceptions">
    <h3 className="cc-text-label uppercase tracking-wider text-gray-400 font-mono">Exceptions</h3>
    <ul className="space-y-1">{list.map((x) => <li key={x.id} className="flex flex-wrap items-center gap-2 cc-text-meta text-gray-200" data-testid={`exception-${x.id}`}>
      <Chip chip={exceptionChip(x)} testid={`exception-state-${x.id}`} /><span>{x.label || x.key}</span>
      <span className="text-gray-400">asked by {x.requested_by}{Number.isFinite(x.days_left) ? ` · ${x.days_left} day${x.days_left === 1 ? '' : 's'} left` : ''}</span>
      <span className="text-gray-300 break-words">{x.reason}</span>
      {exceptionActions(x, isAdmin).map((a) => <button key={a} type="button" className={BTN} onClick={() => decide(x.id, a)} data-testid={`exception-${a}-${x.id}`}>{a[0].toUpperCase() + a.slice(1)}</button>)}</li>)}</ul>
    {err ? <p role="alert" className="cc-text-meta text-amber-300">{err}</p> : null}
  </div>
}

export default function EffectivePolicy({ assetId }) {
  const [{ data, loading, error }, reload] = useLoad(() => catalogApi.effectivePolicy(assetId), [assetId])
  const isAdmin = useStore((s) => (s.user && s.user.role === 'admin') || (s.catalogContext && s.catalogContext.role === 'admin') || false)
  const [open, setOpen] = useState(null) // {key, mode}
  if (error) return <Alert>{error}</Alert>
  if (!data) return loading ? <div className="cc-text-label text-cyan-400 font-mono animate-pulse">Loading…</div> : null
  const settings = Array.isArray(data.settings) ? data.settings : []
  const done = () => { setOpen(null); reload() }
  return <section className="space-y-3" data-testid="effective-policy" aria-label="Effective policy">
    <div className="flex items-center gap-2"><p className="cc-text-label text-gray-400">Each value, the rule it means, where it comes from and whether a higher level locks it.</p>
      <InfoTip label="About effective policy">{data.note || ''}</InfoTip></div>
    <div className="overflow-x-auto"><table className="min-w-full text-sm">
      <thead><tr className="text-left cc-text-meta uppercase tracking-wider text-gray-400"><th scope="col" className="py-1 pr-4">Setting</th><th scope="col" className="py-1 pr-4">Value</th><th scope="col" className="py-1 pr-4">Rule</th><th scope="col" className="py-1 pr-4">Set by</th><th scope="col" className="py-1 pr-4">Lock</th><th scope="col" className="py-1">Actions</th></tr></thead>
      <tbody>{settings.map((s) => {
        const editable = s.key !== 'access' && data.governance_available !== false
        return <tr key={s.key} className="border-t border-white/10 align-top" data-testid={`policy-${s.key}`}>
          <th scope="row" className="py-2 pr-4 text-left font-normal text-gray-200">{s.label}</th>
          <td className="py-2 pr-4 font-mono text-gray-100 break-all">{policyValueText(s.value)}</td>
          <td className="py-2 pr-4 text-gray-200 max-w-xs" data-testid={`policy-rule-${s.key}`}>{s.rule || ''}</td>
          <td className="py-2 pr-4"><Chip testid={`policy-setby-${s.key}`} chip={setByChip(s.set_by)} /></td>
          <td className="py-2 pr-4"><Chip testid={`policy-lock-${s.key}`} chip={lockChip(s.lock)} /></td>
          <td className="py-2">
            <span className="inline-flex flex-wrap gap-1">
              {canRequestException(s) ? <button type="button" className={BTN} onClick={() => setOpen({ key: s.key, mode: 'request' })} data-testid={`policy-request-${s.key}`}>Request exception</button> : null}
              {isAdmin && editable ? <button type="button" className={BTN} onClick={() => setOpen({ key: s.key, mode: 'edit' })} data-testid={`policy-edit-${s.key}`}>Edit</button> : null}
            </span>
            {open && open.key === s.key ? <SettingForm assetId={assetId} setting={s} mode={open.mode} onDone={done} onCancel={() => setOpen(null)} /> : null}
          </td></tr>
      })}</tbody>
    </table></div>
    <Exceptions list={Array.isArray(data.exceptions) ? data.exceptions : []} isAdmin={isAdmin} onChange={reload} />
    {data.governance_available === false ? <p className="cc-text-label text-amber-300" role="status">Approval, environment, classification, visibility and owner are not available: this install has not run the governance migration.</p> : null}
  </section>
}
