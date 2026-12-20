import React, { useCallback, useEffect, useRef, useState } from 'react'
import DialogLayer from '../ds/DialogLayer'
import { usePolling } from '../ds/usePolling'
import { apiFetch } from '../../api'
import DebugPanel from './DebugPanel'
import { DEBUG_PATHS, pollState } from '../../ds/debug'
import { FINISHED_RULE, PROBE_MS, WHERE_DEBUG_LIVES, activityLine, debugControl, runActivity } from '../../ds/runDebug'
import { fmtWhen, fmtDuration } from '../../runsShared'

/* Run header state + Debug drawer. The state word (Active / Finished) always shows; the Debug button only when debug mode
   is on (GET /v1/debug/paused is not 404). Active run: the button opens a right-side drawer with the live DebugPanel.
   Finished run: 'Debug history' opens a read-only note. The probe uses apiFetch (keepSession): a 401/403 is 'Not allowed' here and
   never signs the user out of the Run page. */
export default function RunDebug({ run, familyIds = [] }) {
  const [probe, setProbe] = useState(null)  // null until the first answer; then pollState()
  const [held, setHeld] = useState(0)
  const [open, setOpen] = useState(false)
  const alive = useRef(true)
  const opener = useRef(null)
  const idsRef = useRef(new Set())
  idsRef.current = new Set([run && run.run_id, ...familyIds].filter(Boolean))

  const check = useCallback(async (strict) => {
    try {
      const r = await apiFetch(DEBUG_PATHS.paused, { keepSession: true })
      const state = pollState(r.status)
      let n = 0
      if (state === 'ok') { try { const b = await r.json(); n = Array.isArray(b && b.paused) ? b.paused.filter((h) => idsRef.current.has(h.run_id) || idsRef.current.has(h.session)).length : 0 } catch { n = 0 } }
      if (alive.current) { setProbe(state); setHeld(n) }
    } catch { if (alive.current) setProbe('unavailable'); if (strict === true) throw new Error('debug probe unavailable') }
  }, [])
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  usePolling(() => check(true), PROBE_MS, [check])  // paused while hidden, jittered, backing off on errors
  useEffect(() => {
    if (!open) return undefined
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  const activity = runActivity({ lastActivity: run && run.ended_at, held })
  const ctl = debugControl(probe, activity)
  const close = () => { setOpen(false); if (opener.current) opener.current.focus() }
  return (
    <>
      <span className="inline-flex items-center gap-1.5 text-[11px] font-mono text-gray-300" data-testid="run-activity" title={activity.reason}>
        <span aria-hidden="true" className={`inline-block w-2 h-2 rounded-full ${activity.state === 'active' ? 'bg-emerald-400' : 'bg-gray-500'}`} />
        {activityLine(run, activity, { fmtWhen, fmtDuration })}
      </span>
      {ctl.show === 'denied' ? <span className="text-[11px] font-mono text-gray-500" data-testid="debug-denied">Debug: Not allowed</span> : null}
      {ctl.show === 'button' ? (
        <button ref={opener} type="button" onClick={() => setOpen(true)} aria-haspopup="dialog" data-testid="debug-open"
          className="px-2 py-0.5 rounded border border-white/10 text-[11px] font-mono text-gray-300 hover:text-white">
          {ctl.button}{held > 0 ? <span className="ml-1 text-amber-300">{held} held</span> : null}
        </button>
      ) : null}
      {open && ctl.show === 'button' ? (
        <DialogLayer onClose={close}>
        <div className="fixed inset-0 z-50" role="dialog" aria-modal="true" aria-label={ctl.button} data-testid="debug-drawer">
          <div className="absolute inset-0 bg-black/50" onClick={close} />
          <aside className="absolute right-0 top-0 h-full w-full max-w-md overflow-y-auto bg-[#0d1117] border-l border-white/10 shadow-2xl p-4 space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold text-white">{activity.state === 'active' ? 'Debug' : 'Debug history'}
                <span className="ml-2 text-[11px] font-normal text-amber-300" data-testid="drawer-badge">{activity.state === 'active' ? `${held} held` : 'History'}</span></h2>
              <button type="button" onClick={close} aria-label="Close" className="text-gray-500 hover:text-gray-200 p-1">Close &#10005;</button>
            </div>
            <div className="text-[11px] font-mono text-gray-300" data-testid="drawer-state">{activityLine(run, activity, { fmtWhen, fmtDuration })}</div>
            <div className="text-[10px] font-mono text-gray-500">{FINISHED_RULE}</div>
            <DebugPanel runId={run && run.run_id} familyIds={familyIds} active={activity.state === 'active'} />
            <div className="text-[10px] font-mono text-gray-600">{WHERE_DEBUG_LIVES}</div>
          </aside>
        </div>
        </DialogLayer>
      ) : null}
    </>
  )
}
