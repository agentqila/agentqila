import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import Alert from '../ds/Alert'
import LoadingSkeleton from '../LoadingSkeleton'
import { bannersFor, humanize } from './judgesLogic'

// Building blocks shared by the four Judges pages. They render the same in Classic and Modern: only the surrounding chrome differs.

export const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono disabled:opacity-60'
export const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
export const BTN_MAIN = 'px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-300 text-xs font-mono hover:bg-cyan-500/25 disabled:opacity-50 disabled:cursor-not-allowed'
export const BTN_MONEY = 'px-3 py-1.5 rounded bg-amber-500/15 border border-amber-500/40 text-amber-200 text-xs font-mono hover:bg-amber-500/25 disabled:opacity-50 disabled:cursor-not-allowed'

/** Judging off / kill switch / read-only banners, from the schema answer. */
export function Banners({ schema }) {
  const list = bannersFor(schema)
  if (!list.length) return null
  return (
    <div className="space-y-2" data-testid="judges-banners">
      {list.map((b) => (
        <Alert key={b.id} tone={b.tone} title={b.text} testid={`judges-banner-${b.id}`}
          action={b.link ? <Link to={b.link.to} className="text-cyan-300 hover:underline text-xs font-mono">{b.link.label}</Link> : null}>
          {b.detail}
        </Alert>
      ))}
    </div>
  )
}

/** One page's frame: title, one-line purpose, banners, then the body. */
export function PageShell({ title, intro, schema, testid, children }) {
  return (
    <section className="space-y-4" data-testid={testid}>
      <div>
        <h2 className="text-sm font-semibold text-gray-100">{title}</h2>
        {intro ? <p className="text-xs text-gray-400 mt-0.5">{intro}</p> : null}
      </div>
      <Banners schema={schema} />
      {children}
    </section>
  )
}

/** Loading skeleton, or the error with a Retry button, or the children. `q` is {loading, error}. */
export function LoadState({ q, onRetry, rows = 4, children }) {
  if (q && q.loading) return <div data-testid="judges-loading" aria-busy="true"><LoadingSkeleton rows={rows} /></div>
  if (q && q.error) {
    return (
      <Alert tone="error" title="Could not load this page" testid="judges-error"
        action={<button type="button" className={BTN} onClick={onRetry} data-testid="judges-retry">Retry</button>}>{q.error}</Alert>
    )
  }
  return children
}

export function ErrorList({ lines, testid = 'judges-errors' }) {
  if (!lines || !lines.length) return null
  return <Alert tone="error" testid={testid}><ul className="list-disc pl-4">{lines.map((l, i) => <li key={i}>{l}</li>)}</ul></Alert>
}

export function Field({ label, hint, htmlFor, children }) {
  return (
    <div className="space-y-0.5">
      <label htmlFor={htmlFor} className="block text-xs text-gray-300">{label}</label>
      {children}
      {hint ? <p className="cc-text-meta text-gray-500">{hint}</p> : null}
    </div>
  )
}

/** A native select over `rows` ({value, label}) built from the schema. A saved value outside the list stays selectable and is flagged. */
export function Select({ id, value, rows, onChange, disabled, blank = '', testid }) {
  const known = rows.some((r) => r.value === value)
  return (
    <select id={id} className={INPUT} value={value} disabled={disabled} data-testid={testid || id} onChange={(e) => onChange(e.target.value)}>
      {blank ? <option value="">{blank}</option> : null}
      {!known && value ? <option value={value}>{`${value} (not in the list)`}</option> : null}
      {rows.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
    </select>
  )
}

/** A checkbox group over `rows`; `value` is the list of checked values. */
export function CheckGroup({ id, legend, rows, value, onChange, disabled }) {
  const toggle = (v, on) => onChange(on ? [...value.filter((x) => x !== v), v] : value.filter((x) => x !== v))
  return (
    <fieldset className="space-y-1" data-testid={`${id}-group`}>
      <legend className="block text-xs text-gray-300">{legend}</legend>
      <ul className="flex flex-wrap gap-x-3 gap-y-1">
        {rows.map((r) => (
          <li key={r.value} className="text-xs text-gray-200">
            <label className="inline-flex items-center gap-1 font-mono">
              <input type="checkbox" checked={value.includes(r.value)} disabled={disabled} onChange={(e) => toggle(r.value, e.target.checked)} />
              {r.label}
            </label>
          </li>
        ))}
      </ul>
    </fieldset>
  )
}

/** A list the user types as chips (agents, models, tags, labels): Enter or Add puts the text in the list. */
export function ChipInput({ id, label, value, onChange, disabled, placeholder = 'type a value, press Enter' }) {
  const [draft, setDraft] = useState('')
  const add = () => {
    const t = draft.trim()
    if (t && !value.includes(t)) onChange([...value, t])
    setDraft('')
  }
  return (
    <div className="space-y-1" data-testid={`${id}-chips`}>
      <label htmlFor={id} className="block text-xs text-gray-300">{label}</label>
      {value.length ? (
        <ul className="flex flex-wrap gap-1">
          {value.map((v) => (
            <li key={v} className="inline-flex items-center gap-1 rounded bg-white/10 px-1.5 py-0.5 text-xs font-mono text-gray-200">
              {v}
              {disabled ? null : <button type="button" aria-label={`Remove ${v}`} className="text-gray-400 hover:text-white" onClick={() => onChange(value.filter((x) => x !== v))}>×</button>}
            </li>
          ))}
        </ul>
      ) : null}
      {disabled ? null : (
        <span className="inline-flex gap-1">
          <input id={id} className={INPUT} value={draft} placeholder={placeholder} onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); add() } }} />
          <button type="button" className={BTN} onClick={add}>Add</button>
        </span>
      )}
    </div>
  )
}

/** The rows a test or an apply judges: a question, an answer and optional context per item. Judged text is never stored. */
export function ItemsEditor({ items, onChange, disabled }) {
  const set = (i, k, v) => onChange(items.map((x, n) => (n === i ? { ...x, [k]: v } : x)))
  return (
    <div className="space-y-2" data-testid="items-editor">
      {items.map((it, i) => (
        <div key={i} className="glass-card p-2 space-y-1">
          <div className="flex items-center justify-between cc-text-meta text-gray-500 font-mono">
            <span>item {i + 1}</span>
            {disabled ? null : <button type="button" className={BTN} onClick={() => onChange(items.filter((_, n) => n !== i))}>Remove</button>}
          </div>
          <textarea aria-label={`Item ${i + 1} question`} className={`${INPUT} w-full`} rows={2} placeholder="question (input)" value={it.input} disabled={disabled} onChange={(e) => set(i, 'input', e.target.value)} />
          <textarea aria-label={`Item ${i + 1} answer`} className={`${INPUT} w-full`} rows={2} placeholder="answer (response)" value={it.response} disabled={disabled} onChange={(e) => set(i, 'response', e.target.value)} />
          <textarea aria-label={`Item ${i + 1} context`} className={`${INPUT} w-full`} rows={1} placeholder="context (optional)" value={it.context || ''} disabled={disabled} onChange={(e) => set(i, 'context', e.target.value)} />
        </div>
      ))}
      {disabled ? null : <button type="button" className={BTN} onClick={() => onChange([...items, { input: '', response: '', context: '' }])}>Add an item</button>}
    </div>
  )
}

export function Th({ children }) {
  return <th className="px-3 py-2 text-left cc-text-meta font-mono uppercase text-gray-500">{children}</th>
}
export function Td({ children, className = 'text-gray-300', title }) {
  return <td title={title} className={`px-3 py-2 text-xs ${className}`}>{children}</td>
}

export const Pill = ({ children, tone = 'text-gray-300' }) => <span className={`font-mono cc-text-meta ${tone}`}>{children}</span>

export { humanize }
