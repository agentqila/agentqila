import React, { useMemo, useState } from 'react'
import useLoad from '../ds/useLoad'
import ConfirmDialog from '../ds/ConfirmDialog'
import { useIsAdmin, MANAGE_REASON } from '../ds/Wf'
import { fetchJson, sendJson } from '../../runsShared'
import { draftOf, isDirty, settingBody, settingRow } from '../../ds/guardSettingsView'
import { mergeRules } from '../../ds/ruleActivity'
import { MiniChart, StatsPanel } from './RuleStats'

const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40 disabled:cursor-not-allowed'

/** The built-in rule ids a limit stands for: `builtin.<scope>` (warn) and `builtin.<scope>.block` (block). */
export const limitRuleIds = (scope) => [`builtin.${scope}`, `builtin.${scope}.block`]

/** The calls of a limit: the PUT of an edit ({error} when the draft is not a number or block < warn) and the DELETE of a reset. */
export async function saveLimit(send, r, draft) {
  const out = settingBody(draft)
  if (out.error) return { error: out.error }
  await send(`/api/guard/settings/${encodeURIComponent(r.scope)}`, 'PUT', out.body)
  return { ok: true }
}
export const resetLimit = (send, r) => send(`/api/guard/settings/${encodeURIComponent(r.scope)}`, 'DELETE')

/* Guard limits (GET/PUT/DELETE /api/guard/settings), now rows of the Rules list: the same endpoints, save and reset as the old Run limits
   panel. Editing needs the config permission (admin) and a dashboard that is not read-only; the reasons are shown. An empty box = off. */
export function useGuardLimits() {
  const isAdmin = useIsAdmin()
  const [state, reload] = useLoad(() => fetchJson('/api/guard/settings'), [])
  const rows = useMemo(() => (state.data && Array.isArray(state.data.settings) ? state.data.settings.map(settingRow) : []), [state.data])
  const readOnly = !!(state.data && state.data.read_only)
  const can = isAdmin && !readOnly
  const why = !isAdmin ? MANAGE_REASON : readOnly ? 'The dashboard is read-only' : ''
  const [drafts, setDrafts] = useState({})
  const [busy, setBusy] = useState('')
  const [note, setNote] = useState({ text: '', error: false })
  const [reset, setReset] = useState(null)
  const draft = (r) => drafts[r.scope] || draftOf(r)
  const edit = (r, patch) => setDrafts((d) => ({ ...d, [r.scope]: { ...draft(r), ...patch } }))
  const save = async (r) => {
    setBusy(r.scope)
    try {
      const out = await saveLimit(sendJson, r, draft(r))
      if (out.error) { setNote({ text: `${r.label}: ${out.error}`, error: true }); return }
      setDrafts((d) => { const n = { ...d }; delete n[r.scope]; return n })
      setNote({ text: `${r.label} saved. It applies to new requests.`, error: false })
      reload()
    } catch (e) {
      setNote({ text: `${r.label} not saved: ${e.message || 'the server refused it'}`, error: true })
    } finally { setBusy('') }
  }
  const doReset = async (r) => {
    await resetLimit(sendJson, r)
    setDrafts((d) => { const n = { ...d }; delete n[r.scope]; return n })
    setNote({ text: `${r.label} is back to its default.`, error: false })
    reload()
  }
  return { state, rows, readOnly, can, why, draft, edit, save, doReset, busy, note, reset, setReset, changed: rows.filter((r) => r.custom).length }
}

/** The ConfirmDialog of a reset, or nothing. */
export function LimitResetDialog({ lim }) {
  const r = lim.reset
  if (!r) return null
  return (
    <ConfirmDialog title={`Reset ${r.label}?`} confirmLabel="Reset to default" danger
      body={<>This removes your change and uses the default ({r.text.defWarn} warn / {r.text.defBlock} block). It applies to new requests.</>}
      onConfirm={() => lim.doReset(r)} onClose={() => lim.setReset(null)} />
  )
}

/** The notes above the list: load error, loading, the last save or reset, and why editing is off. */
export function LimitNotes({ lim }) {
  return (
    <>
      {lim.state.error ? <div className="text-red-400" data-testid="guard-limits-error">Could not load the limits: {lim.state.error}</div> : null}
      {lim.note.text ? <div role="status" className={lim.note.error ? 'text-red-400' : 'text-cyan-300'} data-testid="guard-limits-note">{lim.note.text}</div> : null}
      {!lim.can && lim.state.data ? <div className="text-gray-500" data-testid="guard-limits-why">{lim.why}</div> : null}
    </>
  )
}

/** A limit in the table, same columns as a rule: name, status, actions, the statistics chart, last fired, and a Details button. */
export function LimitRow({ lim, r, stats, charts, openId, setOpenId }) {
  const ids = limitRuleIds(r.scope)
  const merged = charts ? mergeRules(stats.rules, ids) : null
  const open = openId === `limit:${r.scope}`
  const on = r.enabled && (r.warn !== null || r.block !== null)
  return (
    <>
      <tr data-testid={`limit-${r.scope}`} className="align-top">
        <td className="py-2 pr-3 rule-cell">
          <div className="rule-name">{r.label} {r.custom ? <span className="rule-chip warn" data-testid={`limit-changed-${r.scope}`}>changed</span> : null}</div>
          <div className="rule-sub">built-in limit · {r.unit} · {ids[0]}</div>
        </td>
        <td className="pr-3"><span className={`rule-chip ${on ? 'good' : 'muted'}`}>{on ? 'on' : 'off'}</span><div className="rule-sub">enforce</div></td>
        <td className="pr-3">warn {r.text.warn} · block {r.text.block}</td>
        <td className="pr-3 num" data-testid={`limit-counts-${r.scope}`}>
          {merged ? <MiniChart ruleId={`limit-${r.scope}`} name={r.label} rule={merged} starts={stats.starts} open={open} onOpen={() => setOpenId(open ? '' : `limit:${r.scope}`)} /> : <div className="rule-sub" data-testid={`limit-nostats-${r.scope}`}>no statistics</div>}
        </td>
        <td className="pr-3"><span className="rule-sub">not recorded</span></td>
        <td className="whitespace-nowrap">
          <button type="button" className={btn} aria-expanded={open} aria-controls={`limit-panel-${r.scope}`} data-testid={`limit-details-${r.scope}`} onClick={() => setOpenId(open ? '' : `limit:${r.scope}`)}>{lim.can ? 'Edit' : 'View'}</button>
        </td>
      </tr>
      {open ? (
        <tr data-testid={`limit-panel-${r.scope}`} id={`limit-panel-${r.scope}`}>
          <td colSpan={6} className="rs-cell">
            <LimitEditor lim={lim} r={r} />
            {merged ? <StatsPanel ruleId={`limit-${r.scope}`} name={r.label} rule={merged} starts={stats.starts} /> : (
              <p className="rs-note" data-testid={`limit-nostats-note-${r.scope}`}>Firing statistics are off or unavailable, so no chart is drawn for this limit. A limit that stops a run through the budget path is counted only when it also wrote a rule firing.</p>
            )}
          </td>
        </tr>
      ) : null}
    </>
  )
}

/** The edit form of a limit: Warn, Block, On, the default, Save, Reset, and the note when it differs from the default. */
function LimitEditor({ lim, r }) {
  const d = lim.draft(r)
  return (
    <div className="rs-panel" aria-label={`Limit ${r.label}`}>
      <div className="flex flex-wrap items-end gap-3 text-sm">
        <label className="runs-f"><span className="runs-fl">Warn</span><input aria-label={`${r.label} warn`} className="runs-ctl w-28" value={d.warn} disabled={!lim.can} onChange={(e) => lim.edit(r, { warn: e.target.value })} placeholder="off" /></label>
        <label className="runs-f"><span className="runs-fl">Block</span><input aria-label={`${r.label} block`} className="runs-ctl w-28" value={d.block} disabled={!lim.can} onChange={(e) => lim.edit(r, { block: e.target.value })} placeholder="off" /></label>
        <label className="runs-f runs-check"><input type="checkbox" aria-label={`${r.label} enabled`} checked={d.enabled} disabled={!lim.can} onChange={(e) => lim.edit(r, { enabled: e.target.checked })} /><span>On</span></label>
        <span className="rule-sub" data-testid={`limit-default-${r.scope}`}>Default: {r.text.defWarn} / {r.text.defBlock}</span>
        <button type="button" className={btn} title={lim.why} disabled={!lim.can || lim.busy === r.scope || !isDirty(r, d)} onClick={() => lim.save(r)}>Save</button>
        <button type="button" className={btn} title={lim.why || (r.custom ? '' : 'Already the default')} disabled={!lim.can || !r.custom} onClick={() => lim.setReset(r)}>Reset</button>
      </div>
      <p className="rs-note">Warn records a warning; block stops the request. Leave a box empty to switch that level off. A limit applies to new requests; every change is written to the audit log.{r.custom ? ' This limit is changed from its default.' : ''}</p>
      {!lim.can ? <p className="rs-note" data-testid={`limit-why-${r.scope}`}>{lim.why}</p> : null}
    </div>
  )
}
