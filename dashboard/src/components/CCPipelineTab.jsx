import React, { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../api'
import { num, ACTION_COLOR } from './traceShared'

/* The real execution trace of the request this call belongs to. Content passes
   show this call's own outcome ("packet"); request-level steps show as recorded. */
export default function CCPipelineTab({ call }) {
  const [trace, setTrace] = useState(null)
  const [error, setError] = useState(null)
  const rid = call && call.request_id
  const pid = (call && call.packet_id) || ''

  useEffect(() => {
    if (!rid) return
    let dead = false
    setTrace(null)
    setError(null)
    apiFetch(`/api/trace/request/${encodeURIComponent(rid)}?packet_id=${encodeURIComponent(pid)}`)
      .then((r) => r.json())
      .then((d) => {
        if (dead) return
        if (!d || d.error) setError((d && d.error) || 'empty response')
        else setTrace(d)
      })
      .catch((e) => !dead && setError(String(e && e.message ? e.message : e)))
    return () => { dead = true }
  }, [rid, pid])

  if (!rid) {
    return (
      <div className="text-xs text-gray-500 font-mono py-3">
        No execution trace for this call: it was recorded before tracing existed or did not pass through the proxy.
      </div>
    )
  }
  if (error) return <div className="text-xs text-red-400 font-mono py-3">Trace unavailable: {error}</div>
  if (!trace) return <div className="text-xs text-gray-500 font-mono py-3">Loading trace…</div>

  const steps = Array.isArray(trace.steps) ? trace.steps : []
  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between text-[11px] font-mono">
        <span className="text-gray-500 uppercase tracking-widest">What AgentQila did</span>
        <Link to={`/trace?request=${encodeURIComponent(rid)}`} className="text-cyan-400 hover:underline">
          Open full request trace
        </Link>
      </div>
      <div className="space-y-1">
        {steps.map((s) => {
          const isContent = Object.prototype.hasOwnProperty.call(s, 'packet')
          const own = isContent ? s.packet : null
          const shown = own || s
          return (
            <div key={s.seq} className="flex items-start gap-2 text-[11px] font-mono">
              <span className="w-28 flex-shrink-0 text-gray-400">{s.component}</span>
              <span className="w-16 flex-shrink-0" style={{ color: ACTION_COLOR[shown.action] || '#6b7280' }}>
                {shown.action}
              </span>
              <span className="flex-1 text-gray-400 break-words">
                {shown.decision}
                {own && own.approximate && <span className="text-gray-600"> (approx.)</span>}
                {isContent && !own && <span className="text-gray-600"> (whole request; this call not itemised)</span>}
                {isContent && own && <span className="text-gray-600"> · request: {s.decision}</span>}
              </span>
              {num(shown.tokens_before) > num(shown.tokens_after) && (
                <span className="text-cyan-400 flex-shrink-0">
                  {num(shown.tokens_before).toLocaleString()} → {num(shown.tokens_after).toLocaleString()}
                </span>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
