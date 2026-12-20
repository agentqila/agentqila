import { useCallback, useEffect, useState } from 'react'
import { apiFetch } from '../../api'
import { useIsAdmin, MANAGE_REASON, DisabledAction } from '../../components/ds/Wf'
import { applyPreset, changeLine, lockedChanges, savableChanges, startupChanges } from '../../ds/presets'

// "Start from a preset": a dropdown whose options come from the core's preset table (GET /api/settings/presets), the diff of what
// choosing it changes, and Apply for the registry settings among them. Governance mode and egress are set when the stack starts
// (`aq up --preset NAME`), so they are listed, not saved here. A shared preset on a loopback-only install is refused with the reason.
export default function PresetPicker({ inst, onSaved }) {
  const isAdmin = useIsAdmin()
  const [presets, setPresets] = useState([])
  const [pick, setPick] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const load = useCallback(() => apiFetch('/api/settings/presets', { keepSession: true }).then(r => (r.ok ? r.json() : null)).then(b => setPresets(b?.presets || [])).catch(() => setPresets([])), [])
  useEffect(() => { if (isAdmin) load() }, [isAdmin, load])
  if (!presets.length) return null
  const p = presets.find(x => x.id === pick)
  const save = savableChanges(p, inst)
  const apply = async () => {
    setBusy(true); setMsg('')
    const r = await applyPreset(apiFetch, p, inst, onSaved)
    setBusy(false); setMsg(r.error || `Applied ${r.saved.length} setting${r.saved.length === 1 ? '' : 's'}`)
    load()
  }
  return (
    <div className="space-y-1.5 text-xs font-mono" data-testid="preset-picker">
      <label className="flex items-center gap-2">
        <span className="text-gray-400">Start from a preset</span>
        <select aria-label="Preset" className="ise-field" value={pick} onChange={e => { setPick(e.target.value); setMsg('') }}>
          <option value="">Choose a preset</option>
          {presets.map(x => <option key={x.id} value={x.id}>{x.id}</option>)}
        </select>
      </label>
      {p ? (
        <div className="space-y-1" data-testid="preset-diff">
          <div className="text-gray-300">{p.summary}</div>
          {p.refusal ? <div className="ise-msg bad" role="alert" data-testid="preset-refusal">{p.refusal}</div> : null}
          {!p.changes.length ? <div className="text-gray-400">No changes from the current settings.</div> : (
            <ul className="list-disc pl-4 text-gray-300">
              {save.map(c => <li key={c.name}>{changeLine(c)}</li>)}
              {lockedChanges(p, inst).map(c => <li key={c.name}>{changeLine(c)} (locked by an environment variable; not changed here)</li>)}
              {startupChanges(p, inst).map(c => <li key={c.name}>{changeLine(c)} (set when the stack starts: aq up --preset {p.id})</li>)}
            </ul>
          )}
          {p.audit_protect ? <div className="text-gray-400">Also: audit protection, run `aq db audit-protect` once.</div> : null}
          {isAdmin
            ? <button type="button" className="cc-btn small primary" onClick={apply} disabled={busy || !!p.refusal || !save.length}>Apply {save.length ? `(${save.length})` : ''}</button>
            : <DisabledAction label="Apply" reason={MANAGE_REASON} />}
          {msg ? <span className="ise-msg" role="status">{msg}</span> : null}
        </div>
      ) : null}
    </div>
  )
}
