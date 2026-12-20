import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { askConfirm } from '../ds/askConfirm'
import InfoTip from '../ds/InfoTip'
import { usePolling } from '../ds/usePolling'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import NoData from '../ds/NoData'
import { BreakpointAdd, BreakpointRows, HeldCard } from './DebugBits'
import { ACTION_CONFIRM, ACTION_LABEL, DEBUG_PATHS, DEBUG_POLL_MS, actionNeedsConfirm, addBreakpoint, errorText, heldRow, panelState, pollState, removeBreakpoint } from '../../ds/debug'
import { ACTION_HELP, ACTION_RESULT, TIMEOUT_NOTE, canManageDebug, deniedText, setBreakpointEnabled } from '../../ds/debugView'
import { FINISHED_NOTE } from '../../ds/runDebug'
import Alert from '../ds/Alert'

async function call(path, method = 'GET', body) {
  const init = { method }
  if (body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' }
    init.body = JSON.stringify(body)
  }
  const r = await apiFetch(path, { ...init, keepSession: true })  // a 401 here is 'Not allowed', never a sign-out
  let data = null
  try { data = await r.json() } catch { data = null }
  return { status: r.status, data }
}

/* Run page Debug drawer body: the requests the proxy holds for THIS run (GET /v1/debug/paused, polled every 2 s while mounted)
   with Continue / Step / Reject / Stop, the breakpoints (add, enable/disable, remove), and the Debug history of the run.
   `active` false = the run is finished: nothing to pause, controls are read only, and the history is shown (it is not stored
   yet, so it says so). Not rendered when debug mode is off (404). */
export default function DebugPanel({ runId, familyIds = [], active = true }) {
  const [net, setNet] = useState({ state: null, loaded: false, paused: [], breakpoints: null })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [recent, setRecent] = useState([])  // [{id, agent, text}] results of actions taken here
  const alive = useRef(true)
  const userRole = useStore((s) => s.user && s.user.role)
  const ctxRole = useStore((s) => s.catalogContext && s.catalogContext.role)
  const permissions = useStore((s) => s.permissions)
  const canManage = canManageDebug(userRole, ctxRole, permissions)
  const ids = useMemo(() => new Set([runId, ...familyIds].filter(Boolean)), [runId, familyIds.join(',')]) // eslint-disable-line react-hooks/exhaustive-deps

  // strict: the poller's own call, where a failed read throws so the cadence backs off
  const poll = useCallback(async (strict) => {
    try {
      const p = await call(DEBUG_PATHS.paused)
      if (!alive.current) return
      const state = pollState(p.status)
      if (state !== 'ok') return setNet((n) => ({ ...n, state, loaded: true }))
      const b = await call(DEBUG_PATHS.breakpoints)
      if (!alive.current) return
      setNet((n) => ({ state: 'ok', loaded: true, paused: Array.isArray(p.data && p.data.paused) ? p.data.paused : [],
        breakpoints: b.status === 200 && Array.isArray(b.data && b.data.breakpoints) ? b.data.breakpoints : n.breakpoints }))
    } catch {
      if (alive.current) setNet((n) => ({ ...n, state: 'unavailable', loaded: true }))
      if (strict === true) throw new Error('debug state unavailable')
    }
  }, [])

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  usePolling(() => poll(true), DEBUG_POLL_MS, [poll])  // paused while the tab is hidden, jittered, backing off on errors

  const mine = useMemo(() => net.paused.filter((h) => ids.has(h.run_id) || ids.has(h.session)), [net.paused, ids])
  const rows = useMemo(() => mine.map((h) => ({ ...heldRow(h), raw: h, agent: h.agent ? String(h.agent) : '' })), [mine])

  const act = async (id, action) => {
    if (actionNeedsConfirm(action) && !(await askConfirm({ title: `${ACTION_LABEL[action] || action} this request`, body: ACTION_CONFIRM[action], confirmLabel: ACTION_LABEL[action] || 'Confirm', danger: true }))) return
    setBusy(true)
    setError('')
    const row = rows.find((r) => r.id === id)
    try {
      const r = await call(`${DEBUG_PATHS.paused}/${encodeURIComponent(id)}/${action}`, 'POST', {})
      if (r.status >= 300) setError(errorText(r.status, r.data))
      else setRecent((l) => [{ id, agent: row ? (row.agent || 'agent') : 'agent', text: ACTION_RESULT[action] }, ...l].slice(0, 5))
    } catch { setError('Request failed') }
    setBusy(false)
    poll()
  }

  const saveBreaks = async (next) => {
    setBusy(true)
    setError('')
    try {
      const r = await call(DEBUG_PATHS.breakpoints, 'POST', { breakpoints: next })
      if (r.status >= 300) setError(errorText(r.status, r.data))
      else setNet((n) => ({ ...n, breakpoints: next }))
    } catch { setError('Request failed') }
    setBusy(false)
  }

  const view = panelState({ state: net.state, loaded: net.loaded, paused: net.paused })
  if (view === 'hidden') return null
  const breaks = net.breakpoints
  const here = (breaks || []).filter((b) => b.scope === 'all' || (b.scope && typeof b.scope === 'object' && (ids.has(b.scope.run) || ids.has(b.scope.session))))
  const other = (breaks || []).length - here.length
  return (
    <div className="text-[11px] font-mono space-y-3" aria-label="Debug">
      {!active ? (
        <div className="text-gray-400 space-y-1" data-testid="debug-finished">
          <div>{FINISHED_NOTE} This is the record of what was held. Set breakpoints for the next run on the Debug page.</div>
        </div>
      ) : null}
      {view === 'loading' ? <div className="text-gray-500">Loading…</div> : null}
      {view === 'denied' ? <div className="text-gray-400" data-testid="debug-panel-denied">Not allowed to view debug requests. {deniedText(userRole)}</div> : null}
      {view === 'error' ? <div className="text-gray-500">Debug unavailable.</div> : null}
      {net.state === 'ok' ? (
        <section className="space-y-1.5" aria-label="Held requests">
          <div className="text-gray-300 font-bold">Held requests <span className="font-normal text-amber-300">{active ? `${rows.length} held` : ''}</span></div>
          {active ? <div className="text-gray-500">Actions <InfoTip label="What the actions do">{ACTION_HELP}</InfoTip></div> : null}
          {!active ? <div className="text-gray-500">Run finished: nothing is held.</div> : rows.length === 0 && !recent.length ? <div className="text-gray-500">No held requests.</div> : null}
          {active && rows.length ? (
            <ul className="space-y-1.5">
              {rows.map((r) => <HeldCard key={r.id} item={r} busy={busy} canManage={canManage} onAct={act} />)}
            </ul>
          ) : null}
          {recent.map((x) => <div key={x.id} className="text-emerald-300" role="status" data-testid="held-result">{x.agent}: {x.text}</div>)}
          {active ? <div className="text-[10px] text-gray-600">Hold timer <InfoTip label="What happens when a hold times out">{TIMEOUT_NOTE}</InfoTip></div> : null}
        </section>
      ) : null}
      <section className="space-y-1" aria-label="Debug history" data-testid="debug-history">
        <div className="text-gray-300 font-bold">Debug history</div>
        <NoData id="rt-debug-history" />
        <div className="text-[10px] text-gray-500">Marks on the timeline, heatmap and Turns for holds that already ended: <NoData id="rt-held-history" compact /></div>
      </section>
      {net.state === 'ok' && breaks ? (
        <section className="space-y-1.5" aria-label="Breakpoints for this run">
          <div className="text-gray-300 font-bold">Breakpoints for this run</div>
          <BreakpointRows list={here} busy={busy} canManage={canManage} readOnly={!active} showScope
            onRemove={(id) => saveBreaks(removeBreakpoint(breaks, id))} onToggle={(id, on) => saveBreaks(setBreakpointEnabled(breaks, id, on))} />
          {other > 0 ? <div className="text-gray-500">{other} more breakpoint{other === 1 ? '' : 's'} apply to other scopes (an agent or a session). See the Debug page.</div> : null}
          <BreakpointAdd inRun runId={runId} existingIds={breaks.map((b) => b.id)} busy={busy} canManage={canManage} readOnly={!active}
            onAdd={(bp) => saveBreaks(addBreakpoint(breaks, bp))} />
        </section>
      ) : null}
      {error ? <Alert>{error}</Alert> : null}
      <Link to="/debug" className="inline-block text-cyan-300 hover:underline" data-testid="debug-global-link">
        {active ? 'All held requests, all active runs (admin) →' : 'Breakpoints for the next run: Debug page (admin) →'}
      </Link>
    </div>
  )
}
