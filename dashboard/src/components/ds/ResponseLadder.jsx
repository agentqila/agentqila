import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import useLoad from './useLoad'
import { Pill, NoCell, TH, TD } from './Wf'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { fmtTime } from '../../ds/incidentsBoard'
import { LADDER_URL, LADDER_ORG_URL, ladderModel, draftFor, draftBody, isDirty, failureText, sourceLabel, NO_AGENT_TIERS } from '../../ds/responseLadder'

const INPUT = 'bg-black/30 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 font-mono'
const TONE = { default: 'plain', org: 'info', workspace: 'ok' }

async function send(path, body) {
  const r = await apiFetch(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let out = null
  try { out = await r.json() } catch { out = null }
  return { status: r.status, ok: r.ok, body: out || {} }
}

// The editor: one row per tier, a mode dropdown and a delay (minutes) per step, over the level being edited. The options,
// bounds and units come from the Rust schema in the view; the server validates every save.
function Editor({ view, level, setLevel, onSaved, onClose }) {
  const [draft, setDraft] = useState(() => draftFor(view, level))
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const { tiers, steps, modes, after_min: bound } = view.schema
  const row = view[level === 'org' ? 'org' : 'workspace'] || {}
  useEffect(() => { setDraft(draftFor(view, level)) }, [view, level])
  const set = (t, s, patch) => setDraft(d => ({ ...d, [t]: { ...d[t], [s]: { ...d[t][s], ...patch, own: true } } }))
  const dirty = isDirty(view, level, draft)
  const save = async (config) => {
    setBusy(true); setMsg(null)
    const r = await send(level === 'org' ? LADDER_ORG_URL : LADDER_URL, { expected_version: row.version || 0, config })
    setBusy(false)
    if (r.ok) { onSaved(r.body, config.tiers ? 'Saved.' : 'Reset: this level now inherits.'); return }
    if (r.status === 409 && r.body.current) onSaved(r.body.current, null)
    setMsg(failureText(r.status, r.body, view))
  }
  return (
    <div className="space-y-2 border-t border-white/10 pt-2" data-testid="ladder-editor">
      <div className="flex items-end gap-3 flex-wrap">
        <label className="cc-text-label text-gray-500 font-mono flex flex-col gap-1">Edit
          <select value={level} onChange={e => setLevel(e.target.value)} className={INPUT} data-testid="ladder-level" disabled={!view.can_edit_org || !view.can_edit_workspace}>
            {view.can_edit_workspace ? <option value="workspace" className="bg-gray-900">This workspace (can only tighten the organization)</option> : null}
            {view.can_edit_org ? <option value="org" className="bg-gray-900">The organization</option> : null}
          </select></label>
        <div className="cc-text-label text-gray-500 font-mono" data-testid="ladder-version">
          Version {row.version || 0}{row.updated_by ? `, last changed by ${row.updated_by}${row.updated_at ? ` ${fmtTime(row.updated_at)}` : ''}` : ', never changed'}</div>
      </div>
      <table className="w-full text-xs font-mono">
        <thead><tr><th className={TH}>Criticality</th>{steps.map(s => <th key={s.id} className={TH}>{s.label}</th>)}</tr></thead>
        <tbody>{tiers.map(t => (
          <tr key={t.id} className="border-t border-white/5 text-gray-300" data-testid={`ladder-edit-${t.id}`}>
            <td className={TD}><b>{t.label}</b></td>
            {steps.map(s => {
              const c = draft[t.id][s.id]
              const id = `lad-${t.id}-${s.id}`
              return (
                <td key={s.id} className={TD}>
                  <div className="flex items-center gap-1 flex-wrap">
                    <select id={`${id}-mode`} aria-label={`${t.label}, ${s.label}: mode`} value={c.mode} className={INPUT} data-testid={`${id}-mode`}
                      onChange={e => set(t.id, s.id, { mode: e.target.value, after_min: e.target.value === 'off' ? 0 : c.after_min })}>
                      {s.modes.map(m => <option key={m} value={m} className="bg-gray-900">{(modes.find(x => x.id === m) || {}).label || m}</option>)}</select>
                    {c.mode !== 'off' ? (<>
                      <span className="text-gray-500">after</span>
                      <input id={`${id}-after`} type="number" inputMode="numeric" step="1" min={bound.min} max={bound.max} value={c.after_min}
                        aria-label={`${t.label}, ${s.label}: minutes before it applies`} className={`${INPUT} w-16`} data-testid={`${id}-after`}
                        onChange={e => set(t.id, s.id, { after_min: e.target.value === '' ? '' : Number(e.target.value) })} />
                      <span className="text-gray-500">{bound.unit === 'minutes' ? 'min' : bound.unit}</span>
                    </>) : null}
                  </div>
                </td>)
            })}
          </tr>))}</tbody>
      </table>
      <div className="cc-text-label text-gray-500 font-mono">Delay is minutes after the anomaly is raised ({bound.min} to {bound.max}). {(view.schema.rules || []).join(' ')}</div>
      {msg ? <div role="alert" className="text-xs text-amber-300 font-mono" data-testid="ladder-message">{msg}</div> : null}
      <div className="flex gap-2 items-center">
        <button type="button" disabled={busy || !dirty} onClick={() => save(draftBody(view, level, draft))} data-testid="ladder-save"
          className="px-3 py-1 text-xs font-mono rounded border border-cyan-500/40 text-cyan-300 hover:bg-cyan-500/10 disabled:opacity-50 disabled:cursor-not-allowed">{busy ? 'Saving' : 'Save'}</button>
        <button type="button" disabled={busy || !(Object.keys((row.config || {}).tiers || {}).length)} onClick={() => save({})} data-testid="ladder-reset"
          title="Remove this level's settings so it inherits again" className="px-3 py-1 text-xs font-mono rounded border border-white/10 text-gray-300 hover:text-white disabled:opacity-50 disabled:cursor-not-allowed">Reset to inherited</button>
        <button type="button" onClick={onClose} data-testid="ladder-close" className="px-3 py-1 text-xs font-mono text-gray-400 hover:text-white">Close</button>
      </div>
    </div>
  )
}

/** The first-level response ladder: every cell shows its value and where it comes from (default, organization,
 *  workspace). A workspace or organization admin gets Configure; everyone else reads it with a note. */
export default function ResponseLadder() {
  const [res, reload] = useLoad(() => fetchJson(LADDER_URL).catch(e => ({ __error: e.message })), [])
  const [view, setView] = useState(null)
  const [open, setOpen] = useState(false)
  const [level, setLevel] = useState('workspace')
  const [done, setDone] = useState('')
  useEffect(() => { if (res.data) setView(res.data.__error ? null : res.data) }, [res.data])
  if (res.loading && !view) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading the ladder…</div>
  const m = ladderModel(view)
  if (!m) return <div className="text-xs text-red-400 font-mono" data-testid="ladder-error">Could not load the ladder{res.data && res.data.__error ? `: ${res.data.__error}` : ''}. <button type="button" className="underline text-cyan-300" onClick={reload}>Retry</button></div>
  const canEdit = m.canEditWorkspace || m.canEditOrg
  const startLevel = m.canEditWorkspace ? 'workspace' : 'org'
  return (
    <div className="space-y-2" data-testid="ladder">
      <div className="flex items-center gap-2 flex-wrap">
        <Pill tone={m.customised ? 'ok' : 'plain'}>{m.customised ? 'Customised' : 'Built-in defaults'}</Pill>
        {canEdit && !open ? <button type="button" onClick={() => { setLevel(startLevel); setOpen(true); setDone('') }} data-testid="ladder-configure"
          className="px-2.5 py-1 text-xs font-mono rounded border border-cyan-500/40 text-cyan-300 hover:bg-cyan-500/10">Configure</button> : null}
        {done ? <span role="status" className="text-xs text-emerald-300 font-mono" data-testid="ladder-done">{done}</span> : null}
      </div>
      <table className="w-full text-xs font-mono" data-testid="ladder-table">
        <thead><tr><th className={TH}>Criticality of the agent</th>{m.steps.map((s, i) => <th key={s.id} className={TH}>{i + 1}. {s.label}</th>)}</tr></thead>
        <tbody>{m.rows.map(r => (
          <tr key={r.id} className="border-t border-white/5 text-gray-300" data-testid={`ladder-row-${r.id}`}>
            <td className={TD}><b>{r.label}</b> <span className="text-gray-500">{r.who}</span></td>
            {r.cells.map(c => (
              <td key={c.step} className={TD} data-testid={`ladder-cell-${r.id}-${c.step}`}>
                <div>{c.text}</div>
                <div className="mt-0.5"><Pill tone={TONE[c.source] || 'plain'} title={`This value comes from the ${sourceLabel(c.source).toLowerCase()} level`}>{c.sourceText}</Pill></div>
              </td>))}
          </tr>))}</tbody>
      </table>
      {!canEdit ? <div className="cc-text-label text-gray-500 font-mono" data-testid="ladder-readonly">{m.note || 'Only an admin can change this. Ask an admin.'}</div> : null}
      <div className="text-xs font-mono text-gray-400" data-testid="ladder-no-agents"><NoCell id="anom.criticality" label={NO_AGENT_TIERS} /> <Link to="/agents" className="text-cyan-300 hover:underline">Open Agents</Link></div>
      {open && canEdit ? <Editor view={view} level={level} setLevel={setLevel} onClose={() => setOpen(false)}
        onSaved={(v, text) => { setView(v); setDone(text || ''); if (text) setOpen(false) }} /> : null}
    </div>
  )
}
