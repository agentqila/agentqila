import React, { useState } from 'react'
import { DisabledAction, Pill, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { clearInstanceSetting, draftProblem, draftValue, saveInstanceSetting } from '../../ds/instanceSettings'

const BTN = 'cc-btn small primary'
const FIELD = 'ise-field'

const same = (a, b) => (Array.isArray(a) || Array.isArray(b) ? JSON.stringify(a) === JSON.stringify(b) : String(a ?? '') === String(b ?? ''))
const initialDraft = item => (item.kind === 'secret_url' ? '' : item.kind === 'origins' ? String(item.value || '').split(',').map(s => s.trim()).filter(Boolean) : String(item.value ?? ''))

// One editable instance setting: a dropdown for a flag or a fixed choice, a text box for free text, a number input for an integer, a tag list for origins; Save, Reset to
// default, and the truth about whether it applies live or after a restart. item = one entry of GET /api/settings/instance.
export default function InstanceSettingEditor({ item, onSaved }) {
  const isAdmin = useIsAdmin()
  const [draft, setDraft] = useState(() => initialDraft(item))
  const [add, setAdd] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  const restart = item.applies === 'restart' || item.pending_restart
  const pill = restart ? <Pill tone="warn" title={item.pending_restart ? 'Saved, not used by the running process yet' : 'Applies after a restart'}>Restart needed</Pill> : null
  if (item.locked) return <div className="ise-msg" data-testid="instance-locked">Set by environment variable; change it there. {pill}</div>
  if (!isAdmin) return <DisabledAction label="Change" reason={MANAGE_REASON} />
  const problem = draftProblem(item, draft)
  // Save is for a change: an untouched draft (or an empty URL box) has nothing to send
  const dirty = !same(draft, initialDraft(item))
  const typed = item.kind === 'secret_url' ? !!String(draft || '').trim() : true
  const done = r => { setBusy(false); if (r.error) setMsg(r.error); else { setMsg('Saved'); if (r.body) setDraft(initialDraft((r.body.items || []).find(i => i.name === item.name) || item)) } }
  const save = async () => { setBusy(true); setMsg(''); done(await saveInstanceSetting(apiFetch, item.name, draftValue(item, draft), onSaved)) }
  const reset = async () => { setBusy(true); setMsg(''); done(await clearInstanceSetting(apiFetch, item.name, onSaved)) }
  const addOrigin = () => { const o = add.trim(); if (o && !draft.includes(o)) setDraft([...draft, o]); setAdd('') }
  return (
    <div className="ise" data-testid="instance-editor">
      <div className="ise-row">
        {item.kind === 'flag' || item.kind === 'choice' ? (
          <select aria-label={item.label} className={FIELD} value={draft} onChange={e => setDraft(e.target.value)}>
            {(item.options || []).map(o => <option key={o} value={o}>{o}</option>)}
          </select>
        ) : item.kind === 'text' ? (
          <input type="text" aria-label={item.label} className={`${FIELD} wide`} maxLength={item.max ?? undefined} value={draft} onChange={e => setDraft(e.target.value)} />
        ) : item.kind === 'secret_url' ? (
          <input type="url" autoComplete="off" aria-label={item.label} className={`${FIELD} wide`} maxLength={item.max ?? undefined}
            placeholder={item.has_value ? `${item.value} (set; type a new URL to replace)` : 'https://hooks.example.com/...'} value={draft} onChange={e => setDraft(e.target.value)} />
        ) : item.kind === 'int' ? (
          <input type="number" aria-label={item.label} className={FIELD} min={item.min ?? undefined} max={item.max ?? undefined} step="1" value={draft} onChange={e => setDraft(e.target.value)} />
        ) : (
          <ul className="flex flex-wrap gap-1" aria-label={item.label}>
            {draft.map(o => <li key={o} className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full border border-white/20 cc-text-label text-gray-200">{o}
              <button type="button" aria-label={`Remove ${o}`} onClick={() => setDraft(draft.filter(x => x !== o))}>x</button></li>)}
            <li className="inline-flex gap-1">
              <input type="text" aria-label="Add origin" placeholder="https://host" className={`${FIELD} w-48`} value={add} onChange={e => setAdd(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); addOrigin() } }} />
              <button type="button" className={BTN} onClick={addOrigin} disabled={!add.trim()}>Add</button>
            </li>
          </ul>
        )}
        <button type="button" className={BTN} onClick={save} disabled={busy || !!problem || !dirty || !typed} title={!dirty ? 'Nothing changed yet' : undefined}>Save</button>
        {item.source === 'ui' ? <button type="button" className="cc-link-btn" onClick={reset} disabled={busy}>{item.kind === 'secret_url' ? 'Remove' : 'Reset to default'}</button> : null}
        {pill}
      </div>
      {problem && dirty ? <div className="ise-msg bad" role="alert" data-testid="instance-problem">{problem}</div> : null}
      {msg ? <div role="status" className={`ise-msg ${msg === 'Saved' ? 'ok' : 'bad'}`} data-testid="instance-msg">{msg}</div> : null}
    </div>
  )
}
