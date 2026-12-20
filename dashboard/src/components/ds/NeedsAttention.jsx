import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import InfoTip from './InfoTip'
import DataState from './DataState'
import { useStore } from '../../store'
import { currentWorkspace } from '../../api'
import { SEVERITY_LABEL, STATE_WORD, TABS, actionKind, applyAction, denyText, loadState, partition, saveState, storageEventMatches, storageKey } from '../../ds/attention'
import { checkingSources, failedSources, mayClaimAllClear } from '../../ds/status'
import useFindingState from './useFindingState'
import { effectiveState, rowAnnotation } from '../../ds/findingState'
import { authoritativeElsewhere, mergedStateMap, onServer, serverActionFor } from '../../ds/attentionServer'

const PILL = { high: 'border-red-400/40 text-red-300', medium: 'border-amber-400/40 text-amber-300', low: 'border-white/15 text-gray-400' }
const OPEN_KEY = 'cc.needsAttention.open'
const readOpen = () => { try { return window.localStorage.getItem(OPEN_KEY) !== '0' } catch { return true } }
const writeOpen = v => { try { window.localStorage.setItem(OPEN_KEY, v ? '1' : '0') } catch { /* the choice just resets on reload */ } }
const store = () => { try { return window.localStorage } catch { return null } }

/* Ranked 'needs attention' list. Props: items ([{id, severity:'high'|'medium'|'low', title, detail?, owner?, action:{label,to},
   allowed?:false + denyReason? or perm:'manage' to show the action disabled with the privilege named, confirm?:true for a
   destructive action (asks first, then calls onAction(item) or follows action.to)}]); title (default 'Needs attention');
   emptyText; onAction (called after a confirmed action); sources ([{name, state}]: the reads behind the list; a state is a
   ds/status.js name or 'loading'. The list never says its empty text while a source failed or is still loading: it says
   'Could not check: ...' instead).
   Tabs Open / Done / Snoozed / Dismissed (with counts); Done / Snooze (7 days) / Dismiss / Reopen are kept per viewer AND
   workspace in localStorage under cc.attention.v2:<user>:<workspace> (ds/attention.js): an item is one concrete thing
   (item.id), a Done item reopens when its evidence changes, a snooze ends after 7 days. Switching user or workspace
   switches the state at once. Failures to store are swallowed. Impact is a word ('High'), never colour alone.
   Server state: when GET /api/findings/state answers (useFindingState), it wins for the keys it holds and the actions go
   to POST /api/findings/{key}/action (Dismiss asks for a reason; approval and incident rows take only Acknowledge there).
   A 503 / old core / skipped key keeps the browser state above and says 'Saved on this browser only'. */
export default function NeedsAttention({ items, title = 'Needs attention', emptyText = 'No action needed.', onAction, sources }) {
  const user = useStore((s) => s.user)
  useStore((s) => s.scopeEpoch)   // a workspace or scope change re-renders this list
  // ONE source for the workspace: the API scope (currentWorkspace(), set synchronously from the route; the scope epoch above re-renders
  // on a change). The store's workspace summary arrives later and would flash the wrong namespace.
  const key = storageKey(user && (user.username || user.sub), currentWorkspace())
  const [st, setSt] = useState(() => { const s = store(); return { key, map: s ? loadState(s, key) : {} } })
  let cur = st
  if (st.key !== key) { const s = store(); cur = { key, map: s ? loadState(s, key) : {} }; setSt(cur) }   // another viewer / workspace: its own state, now
  const state = cur.map
  // another tab's Done / Snooze shows up here (the 'storage' event fires in the OTHER tabs)
  useEffect(() => {
    const on = (e) => { if (storageEventMatches(e, key)) { const s = store(); setSt({ key, map: s ? loadState(s, key) : {} }) } }
    window.addEventListener('storage', on)
    return () => window.removeEventListener('storage', on)
  }, [key])
  const [tab, setTab] = useState('open')
  const [asking, setAsking] = useState(null)
  const [open, setOpen] = useState(readOpen)
  const toggle = () => setOpen(o => { writeOpen(!o); return !o })
  const fs = useFindingState(items)
  const [reasonFor, setReasonFor] = useState(null)   // {id, text}: the Dismiss confirm step on the server
  const [actErr, setActErr] = useState('')
  const writeLocal = useCallback((id, status) => {
    const item = (Array.isArray(items) ? items : []).find(x => x && x.id === id) || { id }   // its evidence is stored with the action
    setSt(c => {
      const s = store()
      const base = c.key === key ? c.map : (s ? loadState(s, key) : {})
      const next = applyAction(base, item, status)
      if (s) saveState(s, key, next)
      return { key, map: next }
    })
  }, [key, items])
  const act = useCallback(async (id, status, reason = '') => {
    setAsking(null); setActErr('')
    if (!onServer(id, fs.source, fs.badKeys)) { if (status !== 'ack') writeLocal(id, status); return }
    if (status === 'dismissed' && !String(reason).trim()) { setReasonFor({ id, text: '' }); return }   // the server needs a reason: ask for it first
    setReasonFor(null)
    const sa = serverActionFor(status, { reason })
    if (!sa) return
    const r = await fs.act(id, sa.action, sa.opts)
    if (r && r.local) { if (status !== 'ack') writeLocal(id, status) }   // the server cannot keep it: this browser does
    else if (r && !r.ok) setActErr(`Not saved: ${r.error || 'refused'}`)
  }, [fs, writeLocal])
  const failed = failedSources(sources), checking = checkingSources(sources)
  const allClear = mayClaimAllClear(sources)
  const view = useMemo(() => mergedStateMap(items, state, fs.states, fs.source, fs.badKeys), [items, state, fs.states, fs.source, fs.badKeys])
  const parts = partition(items, view)
  const shown = parts[tab] || []
  const total = Object.values(parts).reduce((a, l) => a + l.length, 0)
  const high = parts.open.filter(i => i.severity === 'high').length
  return (
    <section className="glass-card p-3" data-testid="needs-attention" aria-label={title}>
      <div className="flex flex-wrap items-center justify-between gap-2 mb-1">
        <div className="flex items-center gap-2">
          <button type="button" aria-expanded={open} aria-controls="needs-attention-panel" onClick={toggle} data-testid="needs-attention-toggle" className="flex items-center gap-2 text-left group">
            <span aria-hidden="true" className={`text-gray-400 group-hover:text-white text-xs transition-transform ${open ? 'rotate-90' : ''}`}>▶</span>
            <h3 className="text-sm font-bold text-white">{title} <span className="cc-text-meta font-mono text-gray-400">{parts.open.length}</span>
              <span className="ml-2 cc-text-meta font-mono font-normal text-gray-400">{open ? 'Ranked by impact' : high ? `${high} high impact` : parts.open.length ? 'none high impact' : ''}</span></h3>
          </button>
          <InfoTip label="What this list answers" testid="needs-attention-help">
            <span className="text-gray-400">Answers:</span> what should be done first? <span className="text-gray-400">Watch for:</span> High items with no owner. Done, snoozed and dismissed items leave the list.
          </InfoTip>
        </div>
        {open ? <div className="flex gap-1" role="group" aria-label="Show">
          {TABS.map(t => (
            <button key={t.id} type="button" aria-pressed={tab === t.id} onClick={() => setTab(t.id)}
              className={`px-2 py-0.5 rounded cc-text-meta font-mono ${tab === t.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-gray-300'}`}>{t.label} ({parts[t.id].length})</button>
          ))}
        </div> : null}
      </div>
      <div id="needs-attention-panel" hidden={!open}>
      <div role="status" aria-live="polite" data-testid="attention-sources">
        {failed.length ? (
          <div className="text-xs font-mono text-amber-300 mb-1" data-testid="attention-could-not-check">Could not check: {failed.map((f, n) => (
            <span key={f.name}>{n ? ', ' : ''}{f.name} <DataState state={f.state} name={f.name} /></span>))}</div>
        ) : null}
        {!failed.length && checking.length ? <div className="text-xs font-mono text-gray-400 mb-1" data-testid="attention-checking">Still checking: {checking.map(c => c.name).join(', ')}</div> : null}
        {fs.note && total ? <div className="cc-text-meta font-mono text-gray-400 mb-1" data-testid="attention-local-note">{fs.note}</div> : null}
        {actErr ? <div className="cc-text-meta font-mono text-amber-300 mb-1" data-testid="attention-action-error">{actErr}</div> : null}
      </div>
      {!shown.length ? <div className="text-xs font-mono text-gray-400">{tab !== 'open' && total ? 'Nothing here.' : allClear ? emptyText : 'Nothing found in what could be read.'}</div> : (
        <ol className="divide-y divide-white/5">
          {shown.map((i, n) => {
            const kind = actionKind(i)
            const status = tab
            const server = onServer(i.id, fs.source, fs.badKeys)
            const note = server ? rowAnnotation(effectiveState(i.id, fs.states, state, fs.source)) : ''
            const elsewhere = server && authoritativeElsewhere(i.id)
            return (
              <li key={i.id} className="py-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-mono" data-severity={i.severity}>
                <span className="w-4 text-gray-400 text-right tabular-nums">{n + 1}</span>
                <span className="text-gray-200 flex-1 min-w-[12rem]">
                  {i.title}{i.detail ? <span className="text-gray-400"> · {i.detail}</span> : null}
                  <span className="block cc-text-meta text-gray-400">Owner: {i.owner || 'unassigned'} · {STATE_WORD[status]}</span>
                  {note ? <span className="block cc-text-meta text-gray-400" data-testid="attention-row-state">{note}</span> : null}
                </span>
                <span className={`px-1.5 py-0.5 rounded border cc-text-meta ${PILL[i.severity] || PILL.low}`}>Impact: {SEVERITY_LABEL[i.severity] || 'Low'}</span>
                {status === 'open' && kind === 'link' ? <Link to={i.action.to} className="text-cyan-300 hover:underline">{i.action.label} →</Link> : null}
                {status === 'open' && kind === 'confirm' && asking !== i.id ? <button type="button" onClick={() => setAsking(i.id)} className="text-cyan-300 hover:underline">{i.action.label}</button> : null}
                {status === 'open' && kind === 'confirm' && asking === i.id ? (
                  <span className="flex items-center gap-2" role="alertdialog" aria-label={`Confirm ${i.action.label}`}>
                    <span className="text-gray-300">{i.action.label}?</span>
                    <button type="button" onClick={() => { setAsking(null); if (onAction) onAction(i) }} className="px-1.5 rounded border border-red-400/40 text-red-300 hover:bg-red-500/10">Confirm</button>
                    <button type="button" onClick={() => setAsking(null)} className="px-1.5 rounded border border-white/15 text-gray-300">Cancel</button>
                  </span>
                ) : null}
                {status === 'open' && kind === 'denied' ? (
                  <span className="flex items-center gap-2">
                    <button type="button" disabled aria-disabled="true" title={denyText(i)} className="text-gray-500 cursor-not-allowed">{i.action.label}</button>
                    <span className="text-gray-400">{denyText(i)}</span>
                  </span>
                ) : null}
                <span className="flex gap-2 cc-text-meta text-gray-400">
                  {status === 'open' && elsewhere ? (fs.states?.[i.id]?.status === 'acknowledged' ? null
                    : <button type="button" onClick={() => act(i.id, 'ack')} className="hover:text-white">Acknowledge</button>) : null}
                  {status === 'open' && !elsewhere && reasonFor?.id === i.id ? (
                    <span className="flex items-center gap-2" role="group" aria-label="Dismiss with a reason">
                      <input type="text" aria-label="Reason for dismissing" maxLength={200} value={reasonFor.text} onChange={e => setReasonFor({ id: i.id, text: e.target.value })}
                        className="bg-transparent border border-white/15 rounded px-1 text-gray-200" />
                      <button type="button" disabled={!reasonFor.text.trim()} onClick={() => act(i.id, 'dismissed', reasonFor.text)} className="hover:text-white disabled:opacity-50">Dismiss</button>
                      <button type="button" onClick={() => setReasonFor(null)} className="hover:text-white">Cancel</button>
                    </span>
                  ) : null}
                  {status === 'open' && !elsewhere && reasonFor?.id !== i.id ? <>
                    <button type="button" onClick={() => act(i.id, 'done')} className="hover:text-white">Done</button>
                    <button type="button" onClick={() => act(i.id, 'snoozed')} className="hover:text-white">Snooze</button>
                    <button type="button" onClick={() => act(i.id, 'dismissed')} className="hover:text-white">Dismiss</button>
                  </> : null}
                  {status !== 'open' ? <button type="button" onClick={() => act(i.id, 'reopen')} className="hover:text-white">Reopen</button> : null}
                </span>
              </li>
            )
          })}
        </ol>
      )}
      </div>
    </section>
  )
}
