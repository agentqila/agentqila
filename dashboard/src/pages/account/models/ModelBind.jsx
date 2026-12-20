import { useState } from 'react'
import Alert from '../../../components/ds/Alert'
import { BTN, Choice, Field, INPUT, PRIMARY, Verdict } from './fields'
import { send } from './modelsApi'
import { STORED_NOTE, bindBody, connectionChoices, errorLines, verdictWords } from '../../../ds/modelConnections'

/** The bind form from plain props: role, connection, model, handling, cap, fallback, the check verdict, the save outcome. */
export function BindForm({ schema, choices, form, setForm, verdict, errors, notice, busy, canWrite, onCheck, onSave }) {
  const set = (k) => (v) => setForm({ ...form, [k]: v })
  const conn = choices.find(c => c.value === form.connection_id)
  const fb = choices.find(c => c.value === form.fallback_connection_id)
  const modelChoice = (id, c, value, onChange, label) => (c && c.models.length
    ? <Choice id={id} label={label} value={value} options={c.models.map(m => ({ value: m, label: m }))} blank="Choose a model" disabled={busy || !canWrite} onChange={onChange} />
    : <Field id={id} label={label} hint={c ? 'This connection lists no models; type the name.' : ''}><input id={id} className={INPUT} value={value} disabled={busy || !canWrite || !c} onChange={e => onChange(e.target.value)} data-testid={id} /></Field>)
  const v = verdictWords(verdict)
  const handling = (schema.handling || []).map(h => ({ value: h, label: `${h.replace(/_/g, ' ')}: ${(schema.handling_help || {})[h] || ''}` }))
  return (
    <form className="space-y-3" onSubmit={e => { e.preventDefault(); onSave() }} data-testid="bind-form" aria-busy={busy ? 'true' : undefined}>
      <div className="grid gap-3 md:grid-cols-2">
        <Choice id="bind-role" label="Role" value={form.role} options={(schema.roles || []).map(r => ({ value: r.id, label: r.label }))} blank="Choose a role" disabled={busy || !canWrite} onChange={set('role')} />
        <Choice id="bind-connection" label="Model connection" value={form.connection_id} options={choices} blank="Choose a connection" disabled={busy || !canWrite} onChange={v2 => setForm({ ...form, connection_id: v2, model: '' })} />
        {modelChoice('bind-model', conn, form.model, set('model'), 'Model')}
        <Choice id="bind-handling" label="Most it may be sent" hint="Leave blank to use what the role needs; the data-handling rule can lower it but never raise it." value={form.handling} options={handling} blank="Role default" disabled={busy || !canWrite} onChange={set('handling')} />
        <Field id="bind-cap" label="Daily spend cap (USD)" hint="Blank means no cap. A hosted model with an unknown price cannot be capped."><input id="bind-cap" inputMode="decimal" className={INPUT} value={form.spend_cap_usd_day} disabled={busy || !canWrite} onChange={e => set('spend_cap_usd_day')(e.target.value)} data-testid="bind-cap" /></Field>
        <Choice id="bind-fallback-connection" label="Fallback connection" hint="Used when the first one fails. It must pass the same data-handling check." value={form.fallback_connection_id} options={choices} blank="None" disabled={busy || !canWrite} onChange={v2 => setForm({ ...form, fallback_connection_id: v2, fallback_model: '' })} />
        {form.fallback_connection_id ? modelChoice('bind-fallback-model', fb, form.fallback_model, set('fallback_model'), 'Fallback model') : null}
      </div>
      {v ? (
        <div className="space-y-1" data-testid="bind-verdict" data-tone={v.tone}>
          <Verdict tone={v.tone}>{v.headline}</Verdict>
          {v.warnings.length ? <ul className="list-disc pl-4 text-xs text-amber-200/90">{v.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul> : null}
        </div>
      ) : null}
      {errors.length ? <Alert tone="error" title="Not stored" testid="bind-errors"><ul className="list-disc pl-4">{errors.map((l, i) => <li key={i}>{l}</li>)}</ul></Alert> : null}
      {notice ? <Alert tone="ok" testid="bind-notice">{notice}</Alert> : null}
      <div className="flex items-center gap-2 flex-wrap">
        <button type="button" className={BTN} disabled={busy || !form.role || !form.connection_id || !form.model} onClick={onCheck} data-testid="bind-check">Check what would happen</button>
        <button type="submit" className={PRIMARY} disabled={busy || !canWrite || !form.role || !form.connection_id || !form.model} data-testid="bind-save">Store this binding</button>
        {!canWrite ? <span className="text-xs text-gray-500">Only an administrator can store a binding.</span> : null}
      </div>
    </form>
  )
}

export const blankBind = (role = '') => ({ role, connection_id: '', model: '', handling: '', spend_cap_usd_day: '', fallback_connection_id: '', fallback_model: '' })

/** Stored bindings, with what they do not do yet said plainly. */
export function StoredBindings({ bindings, onRemove, canWrite, busy }) {
  if (!bindings.length) return <p className="text-xs text-gray-500" data-testid="bind-none">No binding is stored yet.</p>
  return (
    <ul className="space-y-1" data-testid="bind-stored">
      {bindings.map(b => (
        <li key={b.binding_id} className="flex items-center justify-between gap-2 text-xs text-gray-300 flex-wrap">
          <span>{b.role}: {b.model} on {b.connection_id}{b.fallback && b.fallback.model ? `, then ${b.fallback.model}` : ''}</span>
          {canWrite ? <button type="button" className={BTN} disabled={busy} onClick={() => onRemove(b.role)} data-testid={`bind-remove-${b.role}`} aria-label={`Remove the stored ${b.role} binding`}>Remove</button> : null}
        </li>
      ))}
    </ul>
  )
}

/** Bind a role: check first (nothing is written), then store. `initial` seeds the state (the tests render each one). */
export default function ModelBind({ schema, connections, bindings, canWrite, role, onChanged, initial = {} }) {
  const [form, setForm] = useState(initial.form || blankBind(role))
  const [verdict, setVerdict] = useState(initial.verdict || null)
  const [errors, setErrors] = useState(initial.errors || [])
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const choices = connectionChoices(connections)
  const change = (f) => { setForm(f); setVerdict(null); setNotice(''); setErrors([]) }
  const check = async () => { setBusy(true); const r = await send('POST', '/api/models/bindings/check', bindBody(form)); setBusy(false); if (r.ok) { setVerdict(r.data); setErrors([]) } else { setVerdict(null); setErrors(errorLines(r.data)) } }
  const save = async () => {
    setBusy(true); setErrors([]); setNotice('')
    const r = await send('PUT', `/api/models/bindings/${encodeURIComponent(form.role)}`, bindBody(form)); setBusy(false)
    if (r.ok) { setNotice(`Stored. ${STORED_NOTE}`); setVerdict(r.data.verdict || null); if (onChanged) onChanged() } else setErrors(errorLines(r.data))
  }
  const remove = async (r2) => { setBusy(true); await send('DELETE', `/api/models/bindings/${encodeURIComponent(r2)}`, {}); setBusy(false); if (onChanged) onChanged() }
  return (
    <section className="space-y-3" aria-label="Bind a role to a model" data-testid="model-bind">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Bind a role to a model</h2>
      <p className="text-xs text-gray-400" data-testid="bind-note">{STORED_NOTE} Check first: nothing is written until you store.</p>
      {!choices.length ? <p className="text-xs text-gray-500" data-testid="bind-need-connection">Add a model connection above first; a role is bound to one of them.</p> : null}
      <BindForm schema={schema} choices={choices} form={form} setForm={change} verdict={verdict} errors={errors} notice={notice} busy={busy} canWrite={canWrite} onCheck={check} onSave={save} />
      <h3 className="text-xs font-semibold text-gray-300">Stored bindings</h3>
      <StoredBindings bindings={bindings} canWrite={canWrite} busy={busy} onRemove={remove} />
    </section>
  )
}
