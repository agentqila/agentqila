import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { askConfirm } from '../components/ds/askConfirm'
import { usePolling } from '../components/ds/usePolling'
import { Link } from 'react-router-dom'
import { apiFetch } from '../api'
import { useStore } from '../store'
import NeedsAttention from '../components/ds/NeedsAttention'
import InfoTip from '../components/ds/InfoTip'
import NoData from '../components/ds/NoData'
import { BreakpointAdd, BreakpointRows, HeldCard, btn } from '../components/run/DebugBits'
import { ACTION_CONFIRM, ACTION_LABEL, DEBUG_PATHS, actionNeedsConfirm, addBreakpoint, errorText, removeBreakpoint } from '../ds/debug'
import { debugAttention, debugPageState, groupBreakpoints, groupHeld } from '../ds/debugPage'
import Alert from '../components/ds/Alert'
import { ACTION_HELP, ACTION_RESULT, DENIED_TITLE, MANAGE_REASON, OFF_TEXT, OFF_TITLE, TIMEOUT_NOTE, TURN_ON_REASON, canManageDebug, deniedText,
  pageSummary, setBreakpointEnabled } from '../ds/debugView'
import PageFrame from '../components/ds/PageFrame'

const POLL_MS = 3000

// keepSession: a 401/403/404 from the proxy is this page's own answer (shown as a state), never a global sign-out.
async function call(path, method = 'GET', body) {
  const init = { method, keepSession: true }
  if (body !== undefined) { init.headers = { 'Content-Type': 'application/json' }; init.body = JSON.stringify(body) }
  const r = await apiFetch(path, init)
  let data = null
  try { data = await r.json() } catch { data = null }
  return { status: r.status, data }
}

/* Debug (route /debug, admin only): every request the proxy is holding across runs, grouped by run, with Continue / Step /
   Reject / Stop with checkpoint; the breakpoints by scope, with add (scope and trigger selectors), enable/disable and remove.
   States: debug mode off, permission denied (names the privilege), unavailable, active. Polls light lists (no content) every
   3 s while the tab is visible. The proxy decides who may do what; a viewer who is not an admin sees the actions disabled with
   the privilege named. What the proxy cannot do (namespace scope, anomaly trigger, hit counts) is shown as NoData. */
export default function DebugPage() {
  const [net, setNet] = useState({ status: undefined, loaded: false, paused: [], breakpoints: null, bpStatus: undefined })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [recent, setRecent] = useState([])
  const alive = useRef(true)
  const userRole = useStore((s) => s.user && s.user.role)
  const ctxRole = useStore((s) => s.catalogContext && s.catalogContext.role)
  const permissions = useStore((s) => s.permissions)
  const canManage = canManageDebug(userRole, ctxRole, permissions)

  const poll = useCallback(async (strict) => {
    try {
      const p = await call(DEBUG_PATHS.paused)
      if (!alive.current) return
      if (p.status < 200 || p.status >= 300) return setNet(n => ({ ...n, status: p.status, loaded: true, paused: [] }))
      const b = await call(DEBUG_PATHS.breakpoints)
      if (!alive.current) return
      setNet({ status: p.status, loaded: true, paused: Array.isArray(p.data && p.data.paused) ? p.data.paused : [],
        breakpoints: b.status === 200 && Array.isArray(b.data && b.data.breakpoints) ? b.data.breakpoints : null, bpStatus: b.status })
    } catch {
      if (alive.current) setNet(n => ({ ...n, status: 0, loaded: true }))
      if (strict === true) throw new Error('debug state unavailable')
    }
  }, [])

  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  usePolling(() => poll(true), POLL_MS, [poll])  // no timer while hidden, a refresh on show, jitter, backoff on errors

  const groups = useMemo(() => groupHeld(net.paused), [net.paused])
  const act = async (id, action) => {
    if (actionNeedsConfirm(action) && !(await askConfirm({ title: `${ACTION_LABEL[action] || action} this request`, body: ACTION_CONFIRM[action], confirmLabel: ACTION_LABEL[action] || 'Confirm', danger: true }))) return
    setBusy(true); setError('')
    const item = groups.flatMap(g => g.items).find(i => i.id === id)
    try {
      const r = await call(`${DEBUG_PATHS.paused}/${encodeURIComponent(id)}/${action}`, 'POST', {})
      if (r.status >= 300) setError(errorText(r.status, r.data))
      else setRecent(l => [{ id, agent: item ? (item.agent || 'agent') : 'agent', text: ACTION_RESULT[action] }, ...l].slice(0, 5))
    } catch { setError('Request failed') }
    setBusy(false); poll()
  }
  const saveBreaks = async next => {
    setBusy(true); setError('')
    try {
      const r = await call(DEBUG_PATHS.breakpoints, 'POST', { breakpoints: next })
      if (r.status >= 300) setError(errorText(r.status, r.data))
      else setNet(n => ({ ...n, breakpoints: next }))
    } catch { setError('Request failed') }
    setBusy(false)
  }

  const state = debugPageState(net.status, net.loaded)
  const bpGroups = useMemo(() => groupBreakpoints(net.breakpoints), [net.breakpoints])
  const attention = useMemo(() => debugAttention(groups), [groups])

  return (
    <div className="space-y-4" data-testid="debug-page" data-state={state}>
      <PageFrame
        heading={<h1 className="text-lg font-bold text-white">Debug <span className="ml-2 align-middle cc-text-label font-mono font-normal px-1.5 py-0.5 rounded bg-white/10 text-gray-300" data-testid="admin-only">Admin only</span></h1>}
        about={<>Held requests and breakpoints · <Link to="/debug/setup" className="text-cyan-300 hover:underline" data-testid="debug-setup-link">Debug setup</Link> <InfoTip label="What this page holds">Every held request and breakpoint in one place. Per run, the same controls open from the Debug button on the Run page.</InfoTip></>}
      />
      {state === 'loading' ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div> : null}
      {state === 'denied' ? (
        <div className="glass-card p-4 text-xs font-mono text-gray-300 space-y-2" role="status" data-testid="debug-denied">
          <div className="font-bold text-white">Permission denied</div>
          <div className="text-white">{DENIED_TITLE} on the account</div>
          <div className="text-gray-400">{deniedText(userRole)}</div>
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" disabled aria-disabled="true" title="There is no access-request flow yet: ask an organization admin directly" className={btn}>Ask an admin for access</button>
            <InfoTip label="Why this button is disabled">no access-request flow yet: ask an organization admin directly</InfoTip>
            <Link to="/admin/grants" className="text-cyan-300 hover:underline">How access works →</Link>
          </div>
        </div>
      ) : null}
      {state === 'off' ? (
        <div className="glass-card p-4 text-xs font-mono text-gray-300 space-y-2" role="status" data-testid="debug-off">
          <div className="font-bold text-white">{OFF_TITLE}</div>
          <div className="text-gray-400">{OFF_TEXT}</div>
          <div className="flex flex-wrap items-center gap-3">
            <Link to="/debug/setup" className="text-cyan-300 hover:underline" data-testid="debug-off-setup-link">How to switch debug mode on (Debug setup) →</Link>
            <button type="button" disabled aria-disabled="true" title={TURN_ON_REASON} className={btn}>Turn debug mode on</button>
            <InfoTip label="Why this button is disabled">{TURN_ON_REASON}</InfoTip>
          </div>
        </div>
      ) : null}
      {state === 'unavailable' ? (
        <div className="glass-card p-4 text-xs font-mono text-gray-300" role="status" data-testid="debug-unavailable">
          <div className="font-bold text-white mb-1">Unavailable</div>
          <div className="text-gray-400">Debug is unavailable right now: the proxy did not answer.</div>
          <button type="button" className={`${btn} mt-2`} onClick={poll}>Retry</button>
        </div>
      ) : null}
      {state === 'ok' ? (
        <>
          <div className="text-sm text-gray-200" data-testid="debug-summary">{pageSummary(groups, net.breakpoints)}</div>
          <div className="text-[11px] font-mono text-gray-500">Hold timer <InfoTip label="What happens when a hold times out">{TIMEOUT_NOTE}</InfoTip></div>
          {!canManage ? <div className="text-[11px] font-mono text-amber-300" data-testid="debug-readonly">You can see held requests, but changing anything {MANAGE_REASON}. Buttons are disabled.</div> : null}
          {/* rendered only when the held-request read succeeded (state === 'ok'): a failed read shows 'Unavailable' above instead, so its empty text is never an unread all-clear */}
          <NeedsAttention items={attention} sources={[{ name: 'held requests', state: 'Measured' }]} emptyText="No held requests" />
          <div className="glass-card p-3 text-xs font-mono" data-testid="held-groups">
            <h3 className="text-sm font-bold text-white">Held requests, active runs only</h3>
            <div className="text-[11px] text-gray-500 mb-2">Active runs only <InfoTip label="What the actions do">Finished runs cannot be paused; see their Debug history on the Run page. {ACTION_HELP}</InfoTip></div>
            {!groups.length && !recent.length ? <div className="text-gray-500">None held. Add a breakpoint below to hold requests as they arrive.</div> : null}
            <div className="space-y-3">
              {groups.map(g => (
                <div key={g.run_id || 'none'} className="space-y-1.5" data-testid="held-group">
                  <div className="flex flex-wrap items-center gap-x-3 text-gray-300">
                    {g.run_id ? <Link to={`/runs/${g.run_id}`} className="text-cyan-300 hover:underline">Run {g.label}</Link> : <span>{g.label}</span>}
                    <span className="text-amber-300">{g.count} held</span>
                    {g.est_cost_usd !== null ? <span className="text-gray-500">≈${g.est_cost_usd.toFixed(g.est_cost_usd < 0.01 ? 4 : 2)} pending</span> : null}
                  </div>
                  <ul className="space-y-1.5">
                    {g.items.map(r => (
                      <HeldCard key={r.id} item={r} busy={busy} canManage={canManage} onAct={act}>
                        <span className="text-gray-500">namespace: <NoData id="dbg-namespace-of-held" compact /></span>
                        <span className="px-1.5 rounded bg-emerald-500/15 text-emerald-300 text-[10px]">Active run</span>
                        {r.turn !== null ? <span className="text-gray-500">turn {r.turn}</span> : null}
                        {g.run_id ? <Link to={`/runs/${g.run_id}`} className="text-cyan-300 hover:underline">Open the run →</Link> : null}
                      </HeldCard>
                    ))}
                  </ul>
                </div>
              ))}
              {recent.map(x => <div key={x.id} className="text-emerald-300" role="status" data-testid="held-result">{x.agent}: just now. {x.text}</div>)}
            </div>
          </div>
          <div className="glass-card p-3 text-xs font-mono space-y-2" data-testid="breakpoint-groups">
            <h3 className="text-sm font-bold text-white">Breakpoints</h3>
            <div className="text-[11px] text-gray-500">How breakpoints work <InfoTip label="How breakpoints work">Set before a run starts, by agent or session, or for every run. A breakpoint holds the next matching request.</InfoTip></div>
            {net.breakpoints === null ? <div className="text-gray-500">{net.bpStatus === 403 || net.bpStatus === 401 ? 'Not allowed to list breakpoints (needs read on the organization).' : 'Breakpoints could not be read.'}</div> : null}
            {net.breakpoints && !bpGroups.length ? <div className="text-gray-500">None set.</div> : null}
            {bpGroups.map(g => (
              <div key={g.key} data-testid="breakpoint-group">
                <div className="text-gray-400">{g.label} <span className="text-gray-600">· changing these needs manage on {g.needs || 'the target'}</span></div>
                <div className="pl-3">
                  <BreakpointRows list={g.items} busy={busy} canManage={canManage} showScope={false}
                    onRemove={id => saveBreaks(removeBreakpoint(net.breakpoints, id))} onToggle={(id, on) => saveBreaks(setBreakpointEnabled(net.breakpoints, id, on))} />
                </div>
              </div>
            ))}
            {net.breakpoints ? (
              <div className="pt-1">
                <div className="text-gray-400 mb-1">Add</div>
                <BreakpointAdd inRun={false} runId="" existingIds={net.breakpoints.map(b => b.id)} busy={busy} canManage={canManage}
                  onAdd={bp => saveBreaks(addBreakpoint(net.breakpoints, bp))} />
              </div>
            ) : null}
          </div>
        </>
      ) : null}
      {error ? <Alert>{error}</Alert> : null}
    </div>
  )
}
