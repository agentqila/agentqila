import { Pill } from '../../../components/ds/Wf'

export const INPUT = 'w-full bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40 disabled:opacity-50'
export const SELECT = 'w-full bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 disabled:opacity-50'
export const BTN = 'px-2.5 py-1 rounded bg-white/5 border border-white/10 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
export const PRIMARY = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-200 text-xs font-mono hover:bg-cyan-500/25 disabled:opacity-50 disabled:cursor-not-allowed'

/** A labelled field: the label is tied to the control by id, the hint is read with it. */
export function Field({ id, label, hint, children }) {
  return (
    <div className="space-y-1">
      <label htmlFor={id} className="block text-xs text-gray-300">{label}</label>
      {children}
      {hint ? <p id={`${id}-hint`} className="cc-text-label text-gray-500">{hint}</p> : null}
    </div>
  )
}

/** A dropdown over a fixed set from the schema. options: [{value, label}]. */
export function Choice({ id, label, hint, value, options, onChange, blank, disabled }) {
  return (
    <Field id={id} label={label} hint={hint}>
      <select id={id} className={SELECT} value={value} disabled={disabled} aria-describedby={hint ? `${id}-hint` : undefined} onChange={e => onChange(e.target.value)} data-testid={id}>
        {blank ? <option value="">{blank}</option> : null}
        {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </Field>
  )
}

/** A verdict line: tone word first, so the meaning never rests on colour. */
export function Verdict({ tone, children, testid }) {
  const t = tone === 'ok' ? 'text-emerald-200' : tone === 'error' ? 'text-red-200' : tone === 'warn' ? 'text-amber-200' : 'text-gray-300'
  return <p role="status" className={`text-xs ${t}`} data-testid={testid} data-tone={tone}>{children}</p>
}

export const Badge = ({ tone, children, title, testid }) => <span data-testid={testid}><Pill tone={tone || 'plain'} title={title}>{children}</Pill></span>
