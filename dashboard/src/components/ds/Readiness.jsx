import React, { useEffect, useRef, useState } from 'react'
import { fetchJson, errText, fmtWhen } from '../../runsShared'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import WhyDo from './WhyDo'
import ConfirmDialog from './ConfirmDialog'
import useUnsavedChanges from './useUnsavedChanges'
import { readContextKey, isScopeChange } from '../../api'
import { MANAGE_REASON } from './Wf'
import { CHIP_LABEL, CHIP_TONE, SETTINGS_URL, chipOf, chipTitle, versionRows, spendLine, settingsModel, settingsBody } from '../../ds/readiness'

/* Task readiness (plan B10, slice R5). The chip, a run's assessments per instruction version, the evaluator spend line
   and the settings panel. Wording: a warning is a finding, never a stop; Late says the agent had already started. */

/* The Runs chip. Props: readiness ({chip, verdict, status, cost_usd, latency_ms, wait_ms, version_seq}) or null. */
export function ReadinessChip({ readiness, className = '' }) {
  const c = chipOf(readiness)
  if (!c) return null
  return (
    <span className={`ml-1.5 px-1 rounded border text-xs font-mono ${CHIP_TONE[c]} ${className}`} data-testid="readiness-chip"
      data-chip={c} title={chipTitle(readiness)} aria-label={`Readiness: ${CHIP_LABEL[c]}`}>{CHIP_LABEL[c]}</span>
  )
}

/* The readiness filter for a runs table. Props: value ('' | chip | 'none'), onChange. */
export function ReadinessFilter({ value, onChange }) {
  return (
    <label className="text-xs font-mono text-gray-400 flex items-center gap-1.5">
      Readiness
      <select value={value} onChange={e => onChange(e.target.value)} data-testid="readiness-filter"
        className="bg-white/3 border border-white/5 rounded px-1.5 py-1 text-xs text-gray-300 focus-ring">
        <option value="">All</option>
        {Object.entries(CHIP_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        <option value="none">Not assessed</option>
      </select>
    </label>
  )
}

/* A run's assessments, newest first (GET /api/runs/{id}/quality `readiness`). Obsolete rows are shown as history,
   never as the current chip. Props: list. */
export function ReadinessVersions({ list }) {
  const rows = versionRows(list)
  if (!rows.length) return <div className="text-xs text-gray-500 font-mono" data-testid="readiness-versions-empty">No readiness assessment for this run (readiness off, or recorded before it existed).</div>
  return (
    <table className="w-full text-xs font-mono" data-testid="readiness-versions">
      <thead><tr className="text-gray-500 text-left border-b border-white/5">
        <th className="py-1 pr-3">When</th><th className="pr-3">Version</th><th className="pr-3">Mode</th><th className="pr-3">Result</th>
        <th className="pr-3">Codes</th><th className="pr-3">Questions</th><th className="pr-3 text-right">Cost</th>
        <th className="pr-3 text-right">Latency</th><th>Agent had started</th>
      </tr></thead>
      <tbody>
        {rows.map(r => (
          <tr key={r.key} className={`border-b border-white/5 ${r.current ? 'text-gray-300' : 'text-gray-500'}`} data-status={r.status}>
            <td className="py-1.5 pr-3 whitespace-nowrap">{fmtWhen(r.time)}</td><td className="pr-3">{r.version}</td>
            <td className="pr-3">{r.mode}</td>
            <td className="pr-3">{r.chip ? CHIP_LABEL[r.chip] : r.status}</td>
            <td className="pr-3">{r.codes || '-'}</td>
            <td className={`pr-3 ${r.questionsState === 'shown' ? '' : 'text-gray-500 italic'}`} data-questions={r.questionsState}>{r.questionsText}</td>
            <td className="pr-3 text-right">{r.cost}</td><td className="pr-3 text-right">{r.latency}</td><td>{r.acted}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

/* The LLM spend panel's readiness line. Props: hours. Nothing while nothing was assessed. */
export function ReadinessSpendLine({ hours = 24, filtered = false }) {
  const [sum, setSum] = useState(null)
  useEffect(() => {
    let dead = false
    fetchJson(`/api/readiness/summary?hours=${hours}`).then(d => { if (!dead) setSum(d) }, () => { if (!dead) setSum(null) })
    return () => { dead = true }
  }, [hours])
  const line = spendLine(sum, { filtered })
  if (!line) return null
  return <p className="text-xs font-mono text-gray-400 mb-3" data-testid="readiness-spend-line">{line}</p>
}

/* Settings: the readiness mode of this workspace (GET/PUT /api/settings/readiness). The admin minimum is shown locked;
   weaker modes cannot be chosen. */
export function ReadinessSettings() {
  const isAdmin = useStore(s => s.user && s.user.role === 'admin')
  const [view, setView] = useState({ data: null, error: '' })
  const [choice, setChoice] = useState('')
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const pending = useRef(false)
  const [confirm, setConfirm] = useState(false)
  const epoch = useStore(s => s.scopeEpoch)
  const context = readContextKey()
  const current = useRef(context)
  current.current = context
  const dirty = choice !== ((view.data?.override && view.data.override.mode) || '')
  useUnsavedChanges(dirty || busy)
  useEffect(() => {
    let active = true
    setView({ data: null, error: '' }); setChoice(''); setMsg(null); setConfirm(false)
    fetchJson(SETTINGS_URL).then(d => {
      if (active && current.current === context) { setView({ data: d, error: '' }); setChoice(d.override?.mode || '') }
    }, e => { if (active && !isScopeChange(e)) setView({ data: null, error: errText(e) }) })
    return () => { active = false }
  }, [context, epoch])
  const m = settingsModel(view.data)
  const save = async () => {
    if (pending.current) return
    const { body, error } = settingsBody(choice, view.data)
    if (error) throw new Error(error)
    pending.current = true; setBusy(true); setMsg(null)
    try {
      const r = await apiFetch(SETTINGS_URL, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error((j.errors || [j.error || `HTTP ${r.status}`]).join('; '))
      if (current.current !== context) return
      setView({ data: j, error: '' }); setChoice(j.override?.mode || '')
      setMsg({ ok: true, text: 'Saved workspace configuration. Existing assessments are unchanged. Verify the next assessment on Runs.' })
      return j
    } finally { pending.current = false; if (current.current === context) setBusy(false) }
  }

  return (
    <section className="bg-cc-surface rounded-xl border border-cc-border bg-gradient-to-br from-white/[0.04] to-transparent p-4 flex flex-col gap-3 h-full" data-testid="readiness-settings">
      <h3 className="text-sm font-bold text-white">Task readiness</h3>
      <WhyDo why="Checks whether an instruction is clear and possible before or while the agent works on it. Warnings are findings, not stops."
        action={{ label: 'Open Runs', to: '/runs' }} />
      {view.error ? <p className="text-xs text-red-400 font-mono" role="status">Readiness settings not available ({view.error}).</p>
        : !m ? <div className="skeleton h-12" /> : (
          <div className="flex flex-col gap-3 flex-1 text-xs font-mono">
            <dl className="divide-y divide-white/5 rounded-lg border border-white/10 bg-black/20 px-3">
              <div className="flex flex-wrap items-center justify-between gap-2 py-2 text-gray-300">
                <span>Install default: <span className="text-white">{m.install}</span></span>
                <span>Admin minimum: <span className="text-white" data-testid="readiness-minimum">{m.minimum}</span> <span className="px-1.5 py-0.5 rounded-full border border-white/15 bg-white/5 cc-text-label">(locked)</span></span>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 py-2 text-gray-300">
                <span>In effect here: <span className="text-white" data-testid="readiness-effective">{m.effective}</span></span>
                <span className="px-2 py-0.5 rounded-full border border-cyan-400/40 bg-cyan-500/10 text-cyan-200 cc-text-label">({m.scope})</span>
              </div>
              <div className="flex flex-wrap items-center justify-between gap-2 py-2">
                <label className="text-gray-300" htmlFor="readiness-mode">This workspace</label>
                <select id="readiness-mode" value={choice} onChange={e => setChoice(e.target.value)} disabled={busy || !isAdmin}
                  className="bg-cc-surface-2 border border-cc-border rounded px-2 py-1 text-xs text-gray-200 focus-ring max-w-full" data-testid="readiness-mode">
                  <option value="">Use the install default</option>
                  {m.choices.map(c => <option key={c.value} value={c.value} disabled={c.disabled}>{c.label}{c.disabled ? ' (below the minimum)' : ''}</option>)}
                </select>
              </div>
            </dl>
            {msg ? <p className={msg.ok ? 'text-emerald-300' : 'text-amber-300'} role="status">{msg.text}</p> : null}
            <div className="mt-auto flex flex-wrap items-center gap-2 border-t border-white/10 pt-3">
              <button type="button" onClick={() => setConfirm(true)} disabled={busy || !dirty || !isAdmin} title={isAdmin ? undefined : MANAGE_REASON}
                className="px-3 py-1.5 rounded-lg border border-cyan-500/40 bg-cyan-500/10 text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed">{busy ? 'Saving...' : 'Save readiness mode'}</button>
              {!isAdmin ? <span className="text-gray-400">{MANAGE_REASON}</span> : null}
              <p role="status" className={`ml-auto ${dirty ? 'text-amber-200' : 'text-gray-300'}`}>{busy ? 'Saving...' : dirty ? 'Unsaved changes. Readiness configuration has not changed.' : 'No unsaved changes.'}</p>
            </div>
          </div>
        )}
      {confirm ? <ConfirmDialog title="Review readiness change" confirmLabel="Save readiness mode" onConfirm={save} onClose={() => setConfirm(false)}
        body={<><p>This workspace: {m?.effective} ? {choice || 'inherited install default'}.</p><p>Async warnings do not hold requests. Review mode can add evaluator latency. Turning readiness off does not disable authorization, guardrails, secret scanning or quotas.</p></>} /> : null}
    </section>
  )
}
