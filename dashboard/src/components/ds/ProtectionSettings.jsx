import React, { useEffect, useRef, useState } from 'react'
import InfoTip from './InfoTip'
import { fetchJson, errText } from '../../runsShared'
import { apiFetch } from '../../api'
import WhyDo from './WhyDo'
import ConfirmDialog from './ConfirmDialog'
import useUnsavedChanges from './useUnsavedChanges'
import { useStore } from '../../store'
import { readContextKey, isScopeChange } from '../../api'
import { PROTECTION_URL, protectionModel, protectionBody } from '../../ds/protectionSettings'

/* Workspace Protection (Settings > General): privacy mode, content storage, debug logs of THIS workspace. The effective
   value is the strictest level that sets it (install floor, organization, this workspace); this screen can only tighten.
   No key is typed here: Encrypted needs a key configured outside the dashboard (CC_ENCRYPTION_KEY or the key service). */
export function ProtectionSettings() {
  const [view, setView] = useState({ data: null, error: '' })
  const [choice, setChoice] = useState({})
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const pending = useRef(false)
  const [confirm, setConfirm] = useState(null)
  const epoch = useStore(s => s.scopeEpoch)
  const context = readContextKey()
  const current = useRef(context)
  current.current = context
  const baseline = Object.fromEntries(Object.entries(view.data?.fields || {}).map(([k, f]) => [k, f.workspace || '']))
  const dirty = JSON.stringify(choice) !== JSON.stringify(baseline)
  useUnsavedChanges(dirty || busy)
  const load = d => {
    setView({ data: d, error: '' })
    setChoice(Object.fromEntries(Object.entries(d.fields || {}).map(([k, f]) => [k, f.workspace || ''])))
  }
  useEffect(() => {
    let active = true
    setView({ data: null, error: '' }); setChoice({}); setMsg(null); setConfirm(null)
    fetchJson(PROTECTION_URL).then(d => { if (active && current.current === context) load(d) }, e => {
      if (active && !isScopeChange(e)) setView({ data: null, error: errText(e) })
    })
    return () => { active = false }
  }, [context, epoch])
  const m = protectionModel(view.data)
  const put = async sel => {
    if (pending.current) return
    const { body, error } = protectionBody(sel)
    if (error) throw new Error(error)
    pending.current = true; setBusy(true); setMsg(null)
    try {
      const r = await apiFetch(PROTECTION_URL, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error((j.errors || [j.error || `HTTP ${r.status}`]).join('; '))
      if (current.current !== context) return
      load(j); setMsg({ ok: true, text: 'Saved workspace configuration. Applies to new content only; existing records are unchanged. Check Privacy and platform status to verify runtime protection.' })
      return j
    } finally { pending.current = false; if (current.current === context) setBusy(false) }
  }
  const requestSave = sel => {
    const ranks = { privacy_mode: ['standard', 'encrypted', 'sealed'], content_storage: ['on', 'off'], debug_logs: ['on', 'off'] }
    const rows = Object.entries(view.data?.fields || {}).map(([field, f]) => {
      const next = (sel && sel[field]) || f.minimum
      return { field, before: f.effective, next, weaker: ranks[field]?.indexOf(next) < ranks[field]?.indexOf(f.effective) }
    })
    setConfirm({ selection: sel, rows, weaker: rows.some(r => r.weaker) })
  }

  return (
    <section className="bg-cc-surface rounded-xl border border-cc-border bg-gradient-to-br from-white/[0.04] to-transparent p-4 flex flex-col gap-3 h-full" data-testid="protection-settings">
      <h3 className="text-sm font-bold text-white">Protection</h3>
      <WhyDo why="How this workspace's content is kept: the privacy mode, whether text is stored at all, and the debug log. The strictest level wins; this workspace can only tighten."
        action={{ label: 'Open Privacy', to: '/settings/privacy' }} />
      {view.error ? <p className="text-xs text-red-400 font-mono" role="status">Protection settings not available ({view.error}).</p>
        : !m ? <div className="skeleton h-12" /> : (
          <div className="flex flex-col gap-3 flex-1 text-xs font-mono">
            {!m.installKnown ? <p className="text-amber-300" role="status">The proxy did not report its settings; the install floor shown is this dashboard's own configuration.</p> : null}
            <table className="w-full text-left block md:table">
              <thead className="text-gray-400 hidden md:table-header-group"><tr><th className="py-1 font-normal">Setting</th><th className="font-normal">In effect</th><th className="font-normal">Comes from</th><th className="font-normal">Lowest allowed</th><th className="font-normal">This workspace</th></tr></thead>
              <tbody className="block md:table-row-group">
                {m.rows.map(r => (
                  <tr key={r.field} className="block md:table-row border-t border-white/5 py-2 md:py-0" data-testid={`protection-${r.field}`}>
                    <td className="block md:table-cell py-1 font-semibold text-white">{r.label}</td>
                    <td className="block md:table-cell text-gray-100" data-testid={`protection-${r.field}-effective`}>{r.effective}</td>
                    <td className="block md:table-cell"><span className="inline-block px-2 py-0.5 rounded-full border border-cyan-400/40 bg-cyan-500/10 text-cyan-200 cc-text-label" data-testid={`protection-${r.field}-source`}>{r.source}</span></td>
                    <td className="block md:table-cell text-gray-300">{r.minimumLabel}</td>
                    <td className="block md:table-cell">
                      <select aria-label={`${r.label} for this workspace`} value={choice[r.field] || ''} disabled={busy || !m.canEdit}
                        onChange={e => setChoice({ ...choice, [r.field]: e.target.value })}
                        className="bg-cc-surface-2 border border-cc-border rounded px-2 py-1 text-xs text-gray-200 focus-ring max-w-full">
                        <option value="">Inherit</option>
                        {r.choices.map(c => <option key={c.value} value={c.value} disabled={c.disabled}>{c.label}{c.disabled ? ` (${c.reason})` : ''}</option>)}
                      </select>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="text-gray-300 rounded-lg border border-white/10 bg-black/20 px-3 py-2" data-testid="protection-key">Encryption key: <span className={m.keyPresent ? 'text-emerald-300' : 'text-amber-300'}>{m.keyPresent ? 'present' : 'not present'}</span>
              {m.keyPresent ? null : ' (Encrypted cannot be chosen: content would be withheld, not stored. The key is set outside the dashboard.)'}</div>
            <p className="text-gray-300">Masking and encryption <InfoTip label="About masking and encryption">Masking controls display; encryption controls stored content. Neither changes existing records or the model provider's handling.</InfoTip></p>
            {msg ? <p className={msg.ok ? 'text-emerald-300' : 'text-amber-300'} role="status">{msg.text}</p> : null}
            <div className="mt-auto flex flex-wrap items-center gap-2 border-t border-white/10 pt-3">
              <button type="button" onClick={() => requestSave({ ...choice })} disabled={busy || !dirty || !m.canEdit} title={m.canEdit ? undefined : m.denyReason}
                className="px-3 py-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/10 text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed">{busy ? 'Saving...' : 'Save protection'}</button>
              <button type="button" onClick={() => requestSave(null)} disabled={busy || !m.canEdit} title={m.canEdit ? undefined : m.denyReason}
                className="px-3 py-1.5 rounded-lg border border-cc-border text-gray-200 disabled:opacity-50 disabled:cursor-not-allowed">Revert to inherited</button>
              {!m.canEdit ? <span className="text-gray-400">{m.denyReason}</span> : null}
              {m.updatedBy ? <span className="text-gray-400">Last changed by {m.updatedBy}</span> : null}
              <p className={`w-full ${dirty ? 'text-amber-200' : 'text-gray-300'}`} role="status">{busy ? 'Saving workspace configuration...' : dirty ? 'Unsaved changes. Runtime protection has not changed.' : 'No unsaved changes.'}</p>
            </div>
          </div>
        )}
      {confirm ? <ConfirmDialog title={confirm.weaker ? 'Reduce content protection?' : 'Review protection change'}
        danger={confirm.weaker} confirmLabel="Save protection" onClose={() => setConfirm(null)} onConfirm={() => put(confirm.selection)}
        body={<div className="space-y-2"><p>This workspace only. New content is affected; existing records are not changed or deleted.</p>
          {confirm.weaker ? <p className="text-amber-300">This reduces protection relative to the current workspace configuration.</p> : null}
          <ul>{confirm.rows.map(r => <li key={r.field}>{r.field}: {r.before} to {r.next}</li>)}</ul>
          <p>No secrets or encryption keys are entered here. The server still enforces the inherited floor.</p></div>} /> : null}
    </section>
  )
}
