import React, { useState } from 'react'
import { UNKNOWN, toggleValue } from '../../ds/enumOptions'
import { addToken } from '../../ds/clientsEditor'

// Setup inputs for enumerated values (plan 2026-11-12): a native select, a checkbox group (multi-select) and a token
// list with suggestions. Rows come from ds/enumOptions.js (choiceRows / multiRows), built from the API's lists.

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'
const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const optLabel = (o) => (o.disabled && o.reason ? `${o.label} (${o.reason})` : o.label)

/** A select over `rows` (choiceRows). A current value outside the list stays selected and is flagged below. */
export function EnumSelect({ id, value, rows, onChange, describedBy = '', numeric = false, testid }) {
  const cur = rows.find((o) => String(o.value) === String(value))
  const flag = cur && cur.unknown
  const desc = [describedBy, flag ? `${id}-unknown` : ''].filter(Boolean).join(' ') || undefined
  return (
    <span className="inline-flex flex-col gap-0.5">
      <select id={id} className={INPUT} value={String(value)} aria-describedby={desc} aria-invalid={flag ? 'true' : undefined} data-testid={testid}
        onChange={(e) => onChange(numeric && /^\d+$/.test(e.target.value) ? Number(e.target.value) : e.target.value)}>
        {rows.map((o) => <option key={String(o.value)} value={String(o.value)} disabled={o.disabled} title={o.reason || undefined}>{optLabel(o)}</option>)}
      </select>
      {flag ? <span id={`${id}-unknown`} className="text-xs text-amber-300" data-testid={`${id}-unknown`}>{String(value)} is {UNKNOWN}: it is kept as saved, and the validator decides whether it is allowed.</span> : null}
    </span>)
}

/** A group of checkboxes over `rows` (multiRows). Values outside the list stay checked and flagged. With `custom`,
    a free-text box (with `suggestions`) adds a value outside the list. */
export function MultiChoice({ id, legend, rows, value, onChange, describedBy = '', custom = null }) {
  const [draft, setDraft] = useState('')
  const add = () => { onChange(addToken(value, draft)); setDraft('') }
  const listId = `${id}-suggest`
  return (
    <fieldset className="space-y-1" aria-describedby={describedBy || undefined} data-testid={`${id}-group`}>
      <legend className="block text-xs text-gray-300">{legend}</legend>
      <ul className="flex flex-wrap gap-x-3 gap-y-1">
        {rows.map((r, n) => {
          const cid = n === 0 ? id : `${id}-${n}`
          return (
            <li key={r.value} className="text-xs text-gray-200">
              <label className="inline-flex items-center gap-1 font-mono" title={r.reason || undefined}>
                <input id={cid} type="checkbox" checked={r.checked} disabled={!!r.reason && !r.checked}
                  onChange={(e) => onChange(toggleValue(value, r.value, e.target.checked))} />
                {r.label}
                {r.unknown ? <span className="text-amber-300 font-sans" data-testid={`${id}-unknown`}> ({UNKNOWN})</span> : null}
                {r.custom ? <span className="text-gray-400 font-sans"> (custom)</span> : null}
                {r.reason && !r.checked ? <span className="text-gray-500 font-sans"> ({r.reason})</span> : null}
              </label>
            </li>)
        })}
      </ul>
      {custom ? (
        <span className="inline-flex gap-1">
          <input id={`${id}-custom`} className={INPUT} value={draft} list={custom.suggestions && custom.suggestions.length ? listId : undefined}
            aria-label={custom.label || `Add a custom ${legend}`} onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); add() } }} />
          {custom.suggestions && custom.suggestions.length ? <datalist id={listId}>{custom.suggestions.map((s) => <option key={s} value={s} />)}</datalist> : null}
          <button type="button" className={BTN} onClick={add}>Add custom</button>
        </span>) : null}
    </fieldset>)
}

/** An open token list (free text), with known values offered as suggestions when there are any. */
export function Tokens({ id, value, onChange, describedBy, suggestions = [] }) {
  const [draft, setDraft] = useState('')
  const add = () => { onChange(addToken(value, draft)); setDraft('') }
  const listId = `${id}-suggest`
  const offer = suggestions.filter((s) => !value.includes(s))
  return (
    <div className="space-y-1">
      <ul className="flex flex-wrap gap-1" aria-label="Current values">
        {value.length ? value.map((t) => (
          <li key={t} className="inline-flex items-center gap-1 rounded bg-white/5 px-1 text-xs font-mono text-gray-200">
            {t}<button type="button" className="text-xs text-gray-400 hover:text-gray-100" aria-label={`Remove ${t}`} onClick={() => onChange(value.filter((x) => x !== t))}>×</button>
          </li>)) : <li className="text-xs text-gray-500">none</li>}
      </ul>
      <span className="inline-flex gap-1">
        <input id={id} className={INPUT} value={draft} aria-describedby={describedBy} list={offer.length ? listId : undefined}
          onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); add() } }} />
        {offer.length ? <datalist id={listId}>{offer.map((s) => <option key={s} value={s} />)}</datalist> : null}
        <button type="button" className={BTN} onClick={add}>Add</button>
      </span>
    </div>
  )
}
