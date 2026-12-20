import React, { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchJson, errText } from '../../runsShared'
import { apiFetch } from '../../api'
import { usePolling } from './usePolling'
import { useWsTo, useOrgRead } from './useHubBase'
import { Section, useIsAdmin, MANAGE_REASON } from './Wf'
import { SETTINGS_URL, stuckUrl, stuckRows, stuckEmptyText, draftFrom, validateDraft, settingsSummary, checkWarning, suppressedNote } from '../../ds/stuckAlerts'

const SEV = { critical: 'border-red-400/40 text-red-300', warn: 'border-amber-400/40 text-amber-300' }

/* One list of stuck alerts (open or history). Props: rows (stuckRows), empty (stuckEmptyText; '' when rows), testid. */
export function StuckAlertList({ rows, empty, testid = 'stuck-alerts' }) {
  if (empty) return <div className="text-xs font-mono text-gray-500" data-testid={`${testid}-empty`}>{empty}</div>
  return (
    <ol className="divide-y divide-white/5" data-testid={testid}>
      {rows.map(r => (
        <li key={r.key} className="py-2 text-xs font-mono space-y-0.5" data-severity={r.severity}>
          <div className="flex flex-wrap items-center gap-2">
            <span className={`px-1.5 py-0.5 rounded border text-[10px] ${SEV[r.severity]}`}>{r.severity === 'critical' ? 'Critical' : 'Warning'}</span>
            <span className="text-gray-400">{r.detector}</span>
            <span className="text-gray-200">{r.story}</span>
          </div>
          <div className="text-gray-500">{r.resolved ? `Resolved: ${r.resolved}` : r.advice}</div>
          <div className="flex flex-wrap gap-x-3 text-[11px]">
            {r.links.map(l => <Link key={l.id} to={l.to} className="text-cyan-300 hover:underline">{l.label} →</Link>)}
            <span className="text-gray-600">{[r.client, r.workspace && `workspace ${r.workspace}`, r.threshold, r.notified].filter(Boolean).join(' · ')}</span>
          </div>
        </li>
      ))}
    </ol>
  )
}

/* The check's health and the org-wide suppression note; nothing when the check runs and nothing is suppressed. */
export function StuckCheckNotes({ data }) {
  const warn = checkWarning(data)
  const sup = suppressedNote(data)
  return (
    <>
      {warn ? <div className="text-[11px] font-mono text-amber-300" role="status" data-testid="stuck-check-warning">{warn}</div> : null}
      {sup ? <div className="text-[11px] font-mono text-gray-400" data-testid="stuck-suppressed">{sup}</div> : null}
    </>
  )
}

const FIELDS = [
  ['agent_min', 'Agent quiet (min)'], ['tool_min', 'Tool call open (min)'], ['model_min', 'No model reply (min)'],
  ['tools', 'Per tool (name=min, …)'], ['clients', 'Per client, agent quiet (name=min, …)'], ['agent_types', 'Per agent type, agent quiet (name=min, …)'],
  ['ignore_tools', 'Ignore tools'], ['ignore_clients', 'Ignore clients'], ['ignore_agent_types', 'Ignore agent types'],
]

/* The settings panel. Props: view (GET settings answer) | null, error, draft, setDraft, errors ({field: text}), onSave,
   canEdit, denyReason, saveMsg ({ok, text}). Empty fields use the install value; a workspace can only tighten. */
export function StuckSettingsView({ view, error, draft, setDraft, errors = {}, onSave, canEdit, denyReason, saveMsg }) {
  if (error) return <div className="text-xs text-red-400 font-mono" data-testid="stuck-settings-error">Stuck-alert settings not available ({error}).</div>
  if (!view || !draft) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading stuck-alert settings…</div>
  const inst = view.install || {}
  const set = (k, v) => setDraft({ ...draft, [k]: v })
  return (
    <form className="space-y-2 text-xs font-mono" data-testid="stuck-settings" onSubmit={e => { e.preventDefault(); if (canEdit) onSave() }}>
      <div className="text-gray-400">{settingsSummary(view)}</div>
      <label className="flex items-center gap-2 text-gray-300">
        <input type="checkbox" checked={draft.enabled} disabled={!canEdit || !inst.allow_ws_disable} onChange={e => set('enabled', e.target.checked)} /> Detect stuck agents and tool calls in this workspace
        {!inst.allow_ws_disable ? <span className="text-gray-500">Switching detection off or ignoring names needs the install's permission (CC_STUCK_ALLOW_WS_DISABLE).</span> : null}
      </label>
      <label className="flex items-center gap-2 text-gray-300">Notifications
        <select value={draft.notify} disabled={!canEdit} onChange={e => set('notify', e.target.value)} className="bg-black/30 border border-white/10 rounded px-1">
          <option value="">install default ({inst.notify ? 'on' : 'off'})</option><option value="on">on</option><option value="off">off</option>
        </select>
        {!view.notify_channel ? <span className="text-gray-500">No channel configured (CC_STUCK_WEBHOOK_URL): nothing is sent.</span> : null}
      </label>
      {errors.notify ? <div className="text-red-400" role="alert">{errors.notify}</div> : null}
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
        {FIELDS.map(([k, label]) => (
          <label key={k} className="flex flex-col gap-0.5 text-gray-400">{label}
            <input value={draft[k]} disabled={!canEdit || (k.startsWith('ignore_') && !inst.allow_ws_disable)} onChange={e => set(k, e.target.value)} aria-invalid={!!errors[k]}
              placeholder={typeof inst[k] === 'number' ? `install: ${inst[k]}` : ''} className="bg-black/30 border border-white/10 rounded px-1 py-0.5 text-gray-200" />
            {errors[k] ? <span className="text-red-400" role="alert">{errors[k]}</span> : null}
          </label>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <button type="submit" disabled={!canEdit} title={canEdit ? '' : denyReason}
          className="px-2.5 py-1 rounded border border-cyan-500/30 text-cyan-200 disabled:opacity-50 disabled:cursor-not-allowed">Save settings</button>
        {!canEdit ? <span className="text-gray-600">{denyReason}</span> : null}
        {saveMsg ? <span className={saveMsg.ok ? 'text-emerald-300' : 'text-red-400'}>{saveMsg.text}</span> : null}
        <span className="text-gray-600">Limits: {view.limits ? `${view.limits.min}–${view.limits.max} min` : '1–25 min'}; a workspace can only tighten. Changes are audit-logged.
          {view.updated_by ? ` Last changed by ${view.updated_by}.` : ''}</span>
      </div>
    </form>
  )
}

/* Safety hub Alerts tab section: open stuck alerts, recent history, and (admin) the settings. Polls the open list every 30 s. */
export default function StuckAlertsSection() {
  const to = useWsTo()
  const gate = useOrgRead()
  const isAdmin = useIsAdmin()
  const [open, setOpen] = useState({ data: null, error: '' })
  const [hist, setHist] = useState({ data: null, error: '' })
  const [view, setView] = useState({ data: null, error: '' })
  const [draft, setDraft] = useState(null)
  const [errors, setErrors] = useState({})
  const [saveMsg, setSaveMsg] = useState(null)
  usePolling(() => fetchJson(stuckUrl('open')).then(d => setOpen({ data: d, error: '' }), e => { setOpen(c => ({ data: c.data, error: errText(e) })); throw e }), 30000, [], { enabled: gate !== 'wait' })
  useEffect(() => {
    fetchJson(stuckUrl('resolved', 7)).then(d => setHist({ data: d, error: '' }), e => setHist({ data: null, error: errText(e) }))
    fetchJson(SETTINGS_URL).then(d => { setView({ data: d, error: '' }); setDraft(draftFrom(d)) }, e => setView({ data: null, error: errText(e) }))
  }, [])
  const label = gate === 'ok'
  const openRows = useMemo(() => stuckRows(open.data, to, { workspaceLabel: label }), [open.data, to, label])
  const histRows = useMemo(() => stuckRows(hist.data, to, { workspaceLabel: label }).slice(0, 20), [hist.data, to, label])
  const save = () => {
    const { body, errors: errs } = validateDraft(draft, view.data)
    setErrors(errs)
    if (Object.keys(errs).length) { setSaveMsg({ ok: false, text: 'Fix the marked fields first.' }); return }
    apiFetch(SETTINGS_URL, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(async r => {
        const j = await r.json().catch(() => ({}))
        if (!r.ok) { setSaveMsg({ ok: false, text: `Not saved: ${(j.errors || [j.error || `HTTP ${r.status}`]).join('; ')}` }); return }
        setView({ data: j, error: '' }); setDraft(draftFrom(j)); setSaveMsg({ ok: true, text: 'Saved.' })
      })
      .catch(e => setSaveMsg({ ok: false, text: `Not saved: ${errText(e)}` }))
  }
  return (
    <Section title="Stuck agents and tool calls" testid="alerts-stuck"
      hint="Rule-based: no activity for N minutes. Checked by the dashboard every minute; with only the proxy running, no alert fires."
      guide={{ answers: 'Is an agent, a tool call or a model call stuck right now?', watch: 'a critical alert, or one quiet for longer than you expect', healthy: !openRows.length, action: { label: 'Open Runs', to: to('/runs') } }}>
      <StuckCheckNotes data={open.data} />
      <StuckAlertList rows={openRows} empty={stuckEmptyText(open.data, open.error, 'open')} testid="stuck-open" />
      <div className="text-[11px] font-mono text-gray-400 pt-2">Recently resolved (7 days)</div>
      <StuckAlertList rows={histRows} empty={stuckEmptyText(hist.data, hist.error, 'resolved')} testid="stuck-history" />
      <div className="text-[11px] font-mono text-gray-400 pt-2">Settings</div>
      <StuckSettingsView view={view.data} error={view.error} draft={draft} setDraft={setDraft} errors={errors} onSave={save}
        canEdit={isAdmin} denyReason={MANAGE_REASON} saveMsg={saveMsg} />
    </Section>
  )
}
