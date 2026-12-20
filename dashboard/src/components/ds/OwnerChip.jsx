import useLoad from './useLoad'
import { accountApi } from '../../workspaceApi'
import { ownerChipView, ownerOptions } from '../../ds/ownerChip'

const TONE = {
  ok: 'border-emerald-400/40 bg-emerald-400/10 text-emerald-300',
  info: 'border-cyan-400/40 bg-cyan-400/10 text-cyan-300',
  warn: 'border-amber-400/40 bg-amber-400/10 text-amber-300',
  plain: 'border-white/10 bg-white/5 text-gray-300',
}

/** The "Role / owner" chip of a token, service account or agent (the server's chip: Rust `ownership::chip`). The words are
 *  always printed; the tone only reinforces them. */
export default function OwnerChip({ chip, testid }) {
  const v = ownerChipView(chip)
  if (!v) return <span className="text-gray-600">—</span>
  return (
    <span data-testid={testid || `owner-chip-${chip.state || chip.role}`} title={v.title}
      className={`inline-flex items-center px-2 py-0.5 rounded-full border cc-text-meta whitespace-nowrap max-w-[16rem] truncate ${TONE[v.tone]}`}>{v.text}</span>
  )
}

/** The owner picker: a dropdown of the active users. `value` is a user id or ''; `onChange(id)` gets '' for "No owner". */
export function OwnerSelect({ value, onChange, disabled = false, label = 'Owner', testid = 'owner-select' }) {
  const [{ data, loading, error }] = useLoad(() => accountApi.principals({ kind: 'user' }), [])
  const options = ownerOptions(data)
  // an owner who is no longer active still shows, so the page never lies about who is recorded
  const known = options.some(o => o.value === (value || ''))
  return (
    <span className="inline-flex flex-wrap items-center gap-1">
      <select aria-label={label} data-testid={testid} disabled={disabled || loading || !!error} value={value || ''}
        onChange={e => onChange(e.target.value)}
        className="bg-white/5 border border-white/30 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none focus:border-cyan-500/40 disabled:opacity-50 max-w-[16rem]">
        {!known ? <option value={value}>{value} (inactive)</option> : null}
        {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
      {loading ? <span className="cc-text-meta text-gray-500" role="status">Loading users…</span> : null}
      {error ? <span className="cc-text-meta text-amber-300" role="alert">Users could not be loaded.</span> : null}
    </span>
  )
}
