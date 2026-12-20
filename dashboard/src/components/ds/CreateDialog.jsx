import { useState } from 'react'
import InfoTip from './InfoTip'
import { isLong } from '../../ds/verbosity'
import Modal from './Modal'
import { validateFields } from '../../ds/forms'
import { isScopeChange } from '../../api'
import Alert from './Alert'

const INPUT = 'w-full bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 placeholder:text-gray-600 focus:outline-none focus:border-cyan-500/40'

function initial(fields, values) {
  const out = {}
  for (const f of fields) {
    if (values && values[f.name] !== undefined) out[f.name] = values[f.name]
    else if (f.default !== undefined) out[f.name] = f.default
    else out[f.name] = f.type === 'multiselect' ? [] : f.type === 'checkbox' ? false : ''
  }
  return out
}

// options: [{value, label}] or plain strings, or a function of the current values.
function optionsOf(f, values) {
  const raw = typeof f.options === 'function' ? f.options(values) : f.options
  return (raw || []).map(o => (typeof o === 'object' ? o : { value: o, label: String(o) }))
}

function MultiSelect({ id, options, value, onChange }) {
  const [q, setQ] = useState('')
  const chosen = new Set(value || [])
  const shown = q ? options.filter(o => `${o.label} ${o.value}`.toLowerCase().includes(q.toLowerCase())) : options
  const toggle = v => onChange(chosen.has(v) ? [...chosen].filter(x => x !== v) : [...chosen, v])
  return (
    <div className="rounded border border-white/10 bg-white/[0.02]">
      {options.length > 8 && (
        <input id={id} className={`${INPUT} border-0 border-b rounded-none`} placeholder="Search…" value={q}
          onChange={e => setQ(e.target.value)} />
      )}
      <div className="max-h-40 overflow-y-auto py-1">
        {shown.length === 0 && <div className="px-2 py-1 text-xs text-gray-600">Nothing to choose.</div>}
        {shown.map(o => (
          <label key={o.value} className="flex items-center gap-2 px-2 py-1 text-xs text-gray-300 hover:bg-white/5 cursor-pointer">
            <input type="checkbox" checked={chosen.has(o.value)} onChange={() => toggle(o.value)} />
            <span>{o.label}</span>
            {o.hint && <span className="text-gray-600 font-mono">{o.hint}</span>}
          </label>
        ))}
      </div>
    </div>
  )
}

function Field({ f, value, values, error, set }) {
  const id = `cd-${f.name}`
  const opts = f.type === 'select' || f.type === 'multiselect' ? optionsOf(f, values) : []
  const help = typeof f.help === 'function' ? f.help(values) : f.help
  let input
  if (f.type === 'textarea') {
    input = <textarea id={id} className={INPUT} rows={3} value={value} placeholder={f.placeholder} onChange={e => set(e.target.value)} />
  } else if (f.type === 'select') {
    input = (
      <select id={id} className={INPUT} value={value} onChange={e => set(e.target.value)}>
        {!f.required || value === '' ? <option value="">{f.placeholder || 'Choose…'}</option> : null}
        {opts.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    )
  } else if (f.type === 'multiselect') {
    input = <MultiSelect id={id} options={opts} value={value} onChange={set} />
  } else if (f.type === 'checkbox') {
    input = (
      <label className="flex items-center gap-2 text-xs text-gray-300">
        <input id={id} type="checkbox" checked={!!value} onChange={e => set(e.target.checked)} />
        <span>{f.checkboxLabel || f.label}</span>
      </label>
    )
  } else {
    input = <input id={id} className={INPUT} type={f.type === 'number' ? 'number' : 'text'} value={value}
      min={f.min} max={f.max} placeholder={f.placeholder} onChange={e => set(e.target.value)} />
  }
  return (
    <div className="grid grid-cols-[9rem_1fr] gap-3 items-start">
      <label htmlFor={id} className="text-xs text-gray-400 pt-1.5">{f.type === 'checkbox' ? '' : f.label}{f.required && f.type !== 'checkbox' ? ' *' : ''}{help && isLong(help) ? <> <InfoTip label={`About ${f.label}`} testid={`help-${f.name}`}>{help}</InfoTip></> : null}</label>
      <div>
        {input}
        {help && !isLong(help) ? <div className="mt-1 text-[11px] text-gray-600" data-testid={`help-${f.name}`}>{help}</div> : null}
        {error && <div className="mt-1 text-[11px] text-red-300" data-testid={`error-${f.name}`}>{error}</div>}
      </div>
    </div>
  )
}

// A create (or edit) form in a dialog (spec 8). fields: [{name, label, type: text | textarea | select | multiselect |
// number | checkbox, required, options, help (text, or a function of the current values), validate, default, min,
// max}]. onSubmit(values) returns a Promise; the server's error shows under the form and the dialog stays open; on
// success it closes with onClose(result).
export default function CreateDialog({ title, fields, submitLabel = 'Create', onSubmit, onClose, note, values: start, wide }) {
  const [values, setValues] = useState(() => initial(fields, start))
  const [errors, setErrors] = useState({})
  const [serverError, setServerError] = useState('')
  const [busy, setBusy] = useState(false)
  const submit = async e => {
    e.preventDefault()
    const errs = validateFields(fields, values)
    setErrors(errs)
    if (Object.keys(errs).length) return
    setBusy(true)
    setServerError('')
    try {
      const out = await onSubmit(values)
      onClose && onClose(out)
    } catch (err) {
      if (!isScopeChange(err)) setServerError(err.message || 'failed')
      setBusy(false)
    }
  }
  return (
    <Modal title={title} onClose={() => onClose && onClose()} testid="create-dialog" wide={wide}>
      <form onSubmit={submit} noValidate>
        <div className="px-5 py-4 space-y-3">
          {fields.filter(f => typeof f.visible !== 'function' || f.visible(values)).map(f => (
            <Field key={f.name} f={f} value={values[f.name]} values={values} error={errors[f.name]}
              set={v => setValues(s => ({ ...s, [f.name]: v }))} />
          ))}
          {serverError && <Alert>{serverError}</Alert>}
        </div>
        <div className="flex items-center justify-between gap-2 px-5 py-3 border-t border-white/5">
          <span className="text-[11px] text-gray-600">{note}</span>
          <span className="flex gap-2">
            <button type="button" onClick={() => onClose && onClose()} className="px-3 py-1.5 rounded bg-white/5 text-gray-300 text-xs">Cancel</button>
            <button type="submit" disabled={busy}
              className="px-3 py-1.5 rounded bg-cyan-500/20 border border-cyan-500/30 text-cyan-200 text-xs font-semibold hover:bg-cyan-500/30 disabled:opacity-50">
              {busy ? 'Working…' : submitLabel}
            </button>
          </span>
        </div>
      </form>
    </Modal>
  )
}
