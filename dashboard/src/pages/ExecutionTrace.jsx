import React, { useState, useEffect, useMemo } from 'react'
import { fmtMoney } from '../ds/format'
import { useSearchParams } from 'react-router-dom'
import { apiFetch } from '../api'
import useLoad from '../components/ds/useLoad'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import { num, arr, ACTION_COLOR, componentLabel, stepTokensText } from '../components/traceShared'
import TraceFlowGraph from '../components/TraceFlowGraph'
import TraceTiming, { WindowTiming } from '../components/TraceTiming'
import { timingOf } from '../traceTiming'
import ClassicPage from '../components/ds/ClassicPage'
import { fmtKindsLine, COMPRESSION_USD_NOTE, LEGACY_STEP_USD_NOTE } from '../tokenKinds'
import PageFrame from '../components/ds/PageFrame'
const BLENDED_NOTE = `${COMPRESSION_USD_NOTE} ${LEGACY_STEP_USD_NOTE}`

/* helpers (defensive: any field may be missing) */

const WINDOWS = [
  { label: '1h', hours: 1 },
  { label: '24h', hours: 24 },
  { label: '7d', hours: 24 * 7 },
]

function fmtTokens(v) {
  const n = num(v)
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M'
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k'
  return String(Math.round(n))
}

function fmtUsd(v) {
  return fmtMoney(num(v))
}

function fmtTime(ts) {
  const t = Date.parse(ts)
  return isFinite(t) ? new Date(t).toLocaleTimeString('en-US', { hour12: false }) : '-'
}

function ActionBadge({ action }) {
  const c = ACTION_COLOR[action] || ACTION_COLOR.skipped
  return (
    <span className="text-[10px] font-mono px-1.5 py-0.5 rounded"
      style={{ color: c, background: c + '1a', border: `1px solid ${c}40` }}>
      {action || '-'}
    </span>
  )
}

function Stat({ label, value, tone = 'text-gray-200' }) {
  return (
    <div>
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{label}</div>
      <div className={`text-sm font-mono ${tone}`}>{value}</div>
    </div>
  )
}

/* Compact window summary: what the removed node grid showed (savings, est. $ at the blended input price). */
function WindowSummary({ nodes, total, onSelect }) {
  const savers = nodes.filter((n) => num(n.tokens_saved) > 0).sort((a, b) => num(b.tokens_saved) - num(a.tokens_saved))
  const saved = savers.reduce((a, n) => a + num(n.tokens_saved), 0)
  const usd = nodes.reduce((a, n) => a + num(n.usd_saved), 0)
  return (
    <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
      <Stat label="Requests" value={num(total)} />
      <Stat label="Tokens saved" value={fmtTokens(saved)} tone="text-emerald-300" />
      <span title={BLENDED_NOTE}><Stat label="Est. $ saved" value={fmtUsd(usd)} tone="text-emerald-300" /></span>
      {savers.length > 0 && (
        <div className="flex flex-wrap gap-1.5 items-center">
          {savers.map((n) => (
            <button key={n.id} onClick={() => onSelect(n.id)}
              className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-white/5 text-gray-300 hover:bg-white/10">
              {n.label} −{fmtTokens(n.tokens_saved)} · ≈{fmtUsd(n.usd_saved)}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

export function DetailPanel({ node, steps, mode, total }) {
  if (!node) {
    return (
      <div className="glass-card p-3 text-[11px] text-gray-500 font-mono">
        Click a component in the graph to see what it did.
      </div>
    )
  }
  const pct = Math.round(num(node.fire_rate) * 100)
  return (
    <div className="glass-card p-3 space-y-2">
      <div className="flex items-center justify-between gap-2">
        <div className="text-sm font-mono text-white">{node.label}</div>
        <div className="text-[10px] font-mono text-gray-500">
          {node.group || ''}{node.phase != null ? ` · phase ${node.phase}` : ''}
        </div>
      </div>
      {!node.active && <div className="text-[11px] font-mono text-gray-500">Not active yet (arrives in a later phase).</div>}
      {mode === 'window' && node.active && (
        <div className="space-y-1 text-[11px] font-mono text-gray-400">
          <div>fired in {num(node.fired)} of {num(total)} requests ({pct}%)</div>
          <div className="flex flex-wrap gap-x-2">
            {Object.entries(node.actions || {}).map(([a, n]) => (
              <span key={a} style={{ color: ACTION_COLOR[a] || '#6b7280' }}>{a} {n}</span>
            ))}
          </div>
          {num(node.tokens_saved) > 0 && (
            <div className="text-emerald-300">
              {fmtTokens(node.tokens_saved)} tokens saved · ≈{fmtUsd(node.usd_saved)} est. at the blended input price
            </div>
          )}
          <div className="text-gray-600">Pick a request on the left to see this component's steps.</div>
        </div>
      )}
      {mode === 'request' && node.active && !steps.length && (
        <div className="text-[11px] font-mono text-gray-500">Not touched by this request.</div>
      )}
      {mode === 'request' && steps.map((s) => (
        <div key={s.seq} className="border-t border-white/5 pt-2 space-y-1">
          <div className="flex items-center gap-2 text-[11px] font-mono">
            <span className="text-gray-600">#{s.seq}</span>
            <ActionBadge action={s.action} />
            <span className="text-gray-500">{num(s.duration_ms).toFixed(2)} ms</span>
            {(num(s.tokens_before) > 0 || num(s.tokens_after) > 0) && (
              <span className={num(s.tokens_before) > num(s.tokens_after) ? 'text-emerald-300' : 'text-gray-500'}>
                {fmtTokens(s.tokens_before)} → {fmtTokens(s.tokens_after)} tokens
              </span>
            )}
          </div>
          {s.decision && <div className="text-[11px] font-mono text-gray-300 break-words">{s.decision}</div>}
          <pre className="text-[10px] text-gray-500 bg-black/30 rounded p-2 max-h-60 overflow-auto whitespace-pre-wrap">
            {JSON.stringify(s.detail, null, 2)}
          </pre>
        </div>
      ))}
    </div>
  )
}

export function StepTable({ steps, openSeq, setOpenSeq, selected, onSelect }) {
  return (
    <div className="glass-card p-3 overflow-x-auto">
      <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono mb-2">Steps</div>
      <table className="w-full text-[11px] font-mono">
        <thead>
          <tr className="text-gray-500 text-left">
            <th className="py-1 pr-2">#</th><th className="pr-2">Component</th><th className="pr-2">Action</th>
            <th className="pr-2">Decision</th><th className="pr-2 text-right">Tokens</th><th className="text-right">ms</th>
          </tr>
        </thead>
        <tbody>
          {steps.map((s) => (
            <React.Fragment key={s.seq}>
              <tr className={`border-t border-white/5 cursor-pointer hover:bg-white/5 ${s.component === selected ? 'bg-cyan-500/10' : ''}`}
                onClick={() => { setOpenSeq(openSeq === s.seq ? null : s.seq); onSelect(s.component) }}>
                <td className="py-1 pr-2 text-gray-600">{s.seq}</td>
                <td className="pr-2 text-gray-300" data-component={s.component}>{componentLabel(s.component)}</td>
                <td className="pr-2"><ActionBadge action={s.action} /></td>
                <td className="pr-2 text-gray-400 break-words">{s.decision}</td>
                <td className="pr-2 text-right text-gray-400">
                  {stepTokensText(s, fmtTokens)}
                </td>
                <td className="text-right text-gray-500">{num(s.duration_ms).toFixed(2)}</td>
              </tr>
              {openSeq === s.seq && (
                <tr>
                  <td colSpan={6}>
                    <pre className="text-[10px] text-gray-500 bg-black/30 rounded p-2 max-h-60 overflow-auto whitespace-pre-wrap">
                      {JSON.stringify(s.detail, null, 2)}
                    </pre>
                  </td>
                </tr>
              )}
            </React.Fragment>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function ExecutionTraceBody() {
  const [params, setParams] = useSearchParams()
  const [win, setWin] = useState(24)
  const [trace, setTrace] = useState(null)
  const [traceError, setTraceError] = useState(null)
  const [openSeq, setOpenSeq] = useState(null)
  const [selected, setSelected] = useState(null)
  const requestId = params.get('request') || ''

  // The window graph is a heavy read (server-cached 15 s): remembered per window, shown at once on a revisit, marked.
  const [gl] = useLoad(async () => {
    const since = new Date(Date.now() - win * 3600 * 1000).toISOString()
    const d = await apiFetch(`/api/trace/graph?since=${encodeURIComponent(since)}`).then((r) => r.json())
    if (!d || d.error) throw new Error((d && d.error) || 'empty response')
    return d
  }, [win], { swr: `/api/trace/graph?window=${win}h` })
  const graph = gl.data
  const graphError = gl.data ? null : (gl.error || null)

  useEffect(() => {
    if (!requestId) { setTrace(null); setTraceError(null); return }
    let dead = false
    setTrace(null)
    setTraceError(null)
    setOpenSeq(null)
    apiFetch(`/api/trace/request/${encodeURIComponent(requestId)}`)
      .then((r) => r.json())
      .then((d) => {
        if (dead) return
        if (!d || d.error) setTraceError((d && d.error) || 'empty response')
        else setTrace(d)
      })
      .catch((e) => !dead && setTraceError(String(e && e.message ? e.message : e)))
    return () => { dead = true }
  }, [requestId])

  const nodes = useMemo(() => {
    const g = arr(graph && graph.nodes)
    if (g.length) return g
    return arr(trace && trace.components).map((c) => ({ ...c, active: num(c.phase) <= 1 }))
  }, [graph, trace])

  const steps = useMemo(() => arr(trace && trace.steps), [trace])
  const stepsBy = useMemo(() => {
    const m = {}
    for (const s of steps) (m[s.component] = m[s.component] || []).push(s)
    return m
  }, [steps])

  const mode = trace ? 'request' : 'window'
  const timing = useMemo(() => timingOf(trace), [trace])
  const labels = useMemo(() => Object.fromEntries(nodes.map((n) => [n.id, n.label || n.id])), [nodes])
  const recent = arr(graph && graph.recent)
  const selectedNode = nodes.find((n) => n.id === selected) || null
  const toggleSelect = (id) => setSelected((cur) => (cur === id ? null : id))

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white">Execution Trace</h1>}
      about={<>Which AgentQila components touched each request, and what they did.</>}
      chips={<UpdatedAgo loads={[gl]} />}
      actions={
        <div className="flex gap-1">
          {WINDOWS.map((w) => (
            <button key={w.label} onClick={() => setWin(w.hours)}
              className={`px-2 py-1 text-xs font-mono rounded ${win === w.hours ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-400 hover:text-white'}`}>
              {w.label}
            </button>
          ))}
        </div>
      }
    >
      {graphError && <div className="text-xs text-red-400 font-mono">{graphError}</div>}
      <div className="glass-card p-3 space-y-3">
        <div className="flex items-center justify-between flex-wrap gap-2">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">
            {mode === 'request' ? 'Request flow' : `Pipeline flow · last ${WINDOWS.find((w) => w.hours === win)?.label || win + 'h'}`}
          </div>
          {trace && (
            <div className="text-[11px] text-gray-400 font-mono break-all">
              Request {trace.request_id} · {fmtTime(trace.created_at)}
              {trace.usage ? ` · ${fmtKindsLine(trace.usage)}` : ''}
            </div>
          )}
        </div>
        {traceError && <div className="text-xs text-red-400 font-mono">{traceError}</div>}
        <TraceFlowGraph nodes={nodes} steps={steps} usage={trace && trace.usage} timing={timing} mode={mode}
          total={graph && graph.requests} selected={selected} onSelect={toggleSelect} />
        {mode === 'request' && (
          <div className="border-t border-white/5 pt-3">
            <TraceTiming timing={timing} timingSince={trace.timing_since} steps={steps} labels={labels} />
          </div>
        )}
        {mode === 'window' && graph && (
          <WindowSummary nodes={nodes} total={graph.requests} onSelect={setSelected} />
        )}
        {mode === 'window' && graph && <WindowTiming timing={graph.timing} total={graph.requests} />}
      </div>
      <div className="grid grid-cols-1 lg:grid-cols-[260px_1fr] gap-4">
        <div className="glass-card p-3 max-h-[75vh] overflow-auto">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono mb-2">
            Requests ({num(graph && graph.requests)} in window)
          </div>
          <button onClick={() => setParams({})}
            className={`block w-full text-left px-2 py-1.5 rounded text-[11px] font-mono mb-1 ${!requestId ? 'bg-cyan-500/10 text-cyan-300' : 'text-gray-400 hover:bg-white/5'}`}>
            All requests (window view)
          </button>
          {recent.map((r) => (
            <button key={r.request_id} onClick={() => setParams({ request: r.request_id })}
              className={`block w-full text-left px-2 py-1.5 rounded text-[11px] font-mono ${r.request_id === requestId ? 'bg-cyan-500/10 text-cyan-300' : 'text-gray-400 hover:bg-white/5'}`}>
              <div>{fmtTime(r.created_at)} · {r.model || 'unknown model'}</div>
              <div className="text-gray-600">
                {r.forward || 'not forwarded'}{r.blocked ? ' · blocked' : ''}{r.error ? ' · error' : ''}
                {num(r.tokens_saved) > 0 ? ` · −${fmtTokens(r.tokens_saved)}` : ''}
              </div>
            </button>
          ))}
          {graph && !recent.length && (
            <div className="text-xs text-gray-500 font-mono py-4 text-center">No traced requests in this window.</div>
          )}
        </div>
        <div className="space-y-4">
          <DetailPanel node={selectedNode} steps={selected ? stepsBy[selected] || [] : []} mode={mode} total={graph && graph.requests} />
          {trace && (
            <StepTable steps={steps} openSeq={openSeq} setOpenSeq={setOpenSeq} selected={selected} onSelect={setSelected} />
          )}
        </div>
      </div>
    </PageFrame>
  )
}

// a classic (legacy) page: its Why and "Open the run page" above the unchanged body (plan 2026-11-08 slice S12)
export default function ExecutionTrace(props) {
  return <ClassicPage><ExecutionTraceBody {...props} /></ClassicPage>
}
