import React from 'react'
import { Link } from 'react-router-dom'
import { isSecret } from '../../../ds/settingsStory'

// One registry setting of the settings story: plain title, one "why" line, the control for its kind, and a chip for where the value
// comes from. Locked rows are read only with the reason; managed-elsewhere rows are a link; a secret URL shows only set / not set.
// draft: the string being edited (undefined = the live value); onDraft(text) edits it; onSave(value) saves now ("Looks right").

const INPUT = 'w-full max-w-md bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40 disabled:opacity-60'
const CHIP = { default: 'default', ui: 'set here', 'env var': 'set by the environment' }
const ON = /^(on|true|yes|1|enabled?)$/i

export const initialDraft = s => (s.kind === 'secret_url' ? '' : String(s.value ?? ''))

function Chip({ source }) {
  const text = CHIP[source] || source
  const tone = source === 'ui' ? 'border-cyan-500/30 text-cyan-200' : source === 'env var' ? 'border-amber-500/30 text-amber-200' : 'border-white/15 text-gray-400'
  return <span className={`inline-flex items-center rounded-full border px-2 py-0.5 cc-text-meta ${tone}`} data-testid="setting-source">{text}</span>
}

function Switch({ s, value, onChange, disabled, label }) {
  const opts = s.options || []
  const onV = opts.find(o => ON.test(o)) ?? opts[0]
  const offV = opts.find(o => o !== onV) ?? ''
  const on = value === onV
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} disabled={disabled} onClick={() => onChange(on ? offV : onV)}
      className={`relative inline-flex h-5 w-9 items-center rounded-full transition-colors disabled:opacity-60 ${on ? 'bg-cyan-500/70' : 'bg-white/15'}`}>
      <span className={`inline-block h-4 w-4 rounded-full bg-white transition-transform ${on ? 'translate-x-4' : 'translate-x-0.5'}`} />
    </button>
  )
}

function Control({ s, value, onChange, disabled, label, labels = {} }) {
  const opts = s.options || []
  if (s.kind === 'flag' && opts.length === 2) return <Switch s={s} value={value} onChange={onChange} disabled={disabled} label={label} />
  if (s.kind === 'flag' || s.kind === 'choice') return (
    <select aria-label={label} className={INPUT} value={value} disabled={disabled} onChange={e => onChange(e.target.value)}>
      {opts.map(o => <option key={o} value={o}>{labels[o] ?? o}</option>)}
    </select>
  )
  if (s.kind === 'int') return <input type="number" aria-label={label} className={`${INPUT} max-w-[10rem]`} min={s.min ?? undefined} max={s.max ?? undefined} step="1" value={value} disabled={disabled} onChange={e => onChange(e.target.value)} />
  if (s.kind === 'secret_url') return (
    <div className="space-y-1">
      <div className="text-xs text-gray-300" data-testid="secret-state">{s.has_value ? 'Set' : 'Not set'}</div>
      <input type="url" autoComplete="off" aria-label={`${label}: new address`} className={INPUT} disabled={disabled} value={value}
        placeholder={s.has_value ? 'Type a new address to replace it (leave empty to keep it)' : 'https://…'} onChange={e => onChange(e.target.value)} />
    </div>
  )
  return <input type="text" aria-label={label} className={INPUT} maxLength={s.kind === 'text' ? s.max ?? undefined : undefined} value={value} disabled={disabled}
    placeholder={s.kind === 'origins' ? 'https://one.example, https://two.example' : undefined} onChange={e => onChange(e.target.value)} />
}

export default function SettingRow({ item, draft, onDraft, onSave, error, disabledReason, saved }) {
  const s = item.setting
  const value = draft === undefined ? initialDraft(s) : draft
  const restart = s.applies === 'restart' || s.pending_restart
  const confirmable = item.essential && s.source === 'default' && !s.locked && s.editable !== false && !s.managed_at && !saved
  let body
  if (s.managed_at) {
    body = <Link to={s.managed_at} className="text-sm text-cyan-300 hover:underline" data-testid="setting-managed">Change it on its own page</Link>
  } else if (s.locked) {
    body = (
      <div className="text-sm text-gray-300" data-testid="setting-locked">
        {isSecret(s) ? (s.has_value ? 'Set' : 'Not set') : String(s.value ?? '') || 'empty'}
        <span className="ml-2 cc-text-meta text-gray-500">Read only: set by the environment, so it is changed there.</span>
      </div>
    )
  } else {
    body = <Control s={s} value={value} onChange={onDraft || (() => {})} disabled={!!disabledReason} label={item.plain} labels={item.option_labels || {}} />
  }
  return (
    <div className="py-3 border-t border-white/5 first:border-t-0 grid gap-1.5 sm:grid-cols-[minmax(12rem,18rem)_1fr]" data-testid="setting-row" data-ref={item.ref}>
      <div>
        <div className="text-sm text-gray-100">{item.plain}</div>
        {item.why && <div className="text-xs text-gray-500 mt-0.5">{item.why}</div>}
      </div>
      <div className="space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          {body}
          {!s.managed_at && <Chip source={s.source} />}
          {confirmable && onSave && (
            <button type="button" className="text-xs text-cyan-300 hover:underline disabled:opacity-50" disabled={!!disabledReason}
              onClick={() => onSave(initialDraft(s))} title="Keep the shown value and mark it as checked">Looks right</button>
          )}
          {saved && <span className="cc-text-meta text-emerald-300" role="status">Saved</span>}
        </div>
        {restart && <div className="cc-text-meta text-amber-300">{s.pending_restart ? 'Saved; takes effect after a restart' : 'takes effect after a restart'}</div>}
        {disabledReason && !s.locked && !s.managed_at && <div className="cc-text-meta text-gray-500">{disabledReason}</div>}
        {error && <div className="cc-text-meta text-red-300" role="alert">{error}</div>}
        <details className="cc-text-meta text-gray-600">
          <summary className="cursor-pointer select-none">Technical name</summary>
          <code className="font-mono">{s.name}</code>
        </details>
      </div>
    </div>
  )
}
