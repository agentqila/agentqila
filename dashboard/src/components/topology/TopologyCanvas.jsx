import React, { useEffect, useMemo, useRef, useState } from 'react'
import { KINDS, fmtMetric, edgeText, MEMBER_ROWS } from '../../ds/topologyModel'
import { edgeGeometry, placeLabels, zoomAt, panBy, LABEL_H } from '../../ds/topologyLayout'
import { fmtUsd } from '../../runsShared'

const KIND_STROKE = { main: '#22d3ee', type: '#a78bfa', tool: '#9ca3af', mcp: '#fbbf24', model: '#f472b6' }
const EDGE_DASH = { delegation: undefined, tool: '2 4', model: '8 3' }
const R = 11
const C = 2 * Math.PI * R
const clip = (s, n) => (s.length > n ? `${s.slice(0, n - 1)}…` : s)

/* The graph canvas. Only the SVG lives in the box; the toolbar and legend are rendered by the page outside it, so nothing
   floats over the nodes. Wheel + Ctrl zooms, dragging the background pans, arrow keys pan, + / - / 0 zoom and fit. */
export default function TopologyCanvas({ graph, lay, metric, sel, onSelect, onToggle, onOpenRun, view, setView, onSize, height = 540 }) {
  const box = useRef(null)
  const drag = useRef(null)
  const [hoverEdge, setHoverEdge] = useState('')
  const [size, setSize] = useState({ w: 0, h: height })
  useEffect(() => {
    if (!box.current) return undefined
    const el = box.current
    const measure = () => { const s = { w: el.clientWidth, h: el.clientHeight }; setSize(s); onSize && onSize(s) }
    measure()
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null
    if (ro) ro.observe(el)
    return () => ro && ro.disconnect()
  }, [onSize])
  useEffect(() => {
    const el = box.current
    if (!el) return undefined
    const wheel = ev => {
      if (!(ev.ctrlKey || ev.metaKey)) return // plain wheel scrolls the page
      ev.preventDefault()
      const r = el.getBoundingClientRect()
      setView(v => zoomAt(v, ev.deltaY < 0 ? 1.12 : 1 / 1.12, ev.clientX - r.left, ev.clientY - r.top))
    }
    el.addEventListener('wheel', wheel, { passive: false })
    return () => el.removeEventListener('wheel', wheel)
  }, [setView])

  const byId = useMemo(() => new Map(graph.nodes.map(x => [x.id, x])), [graph])
  const focus = sel || ''
  const edges = useMemo(() => graph.edges.map(e => ({ ...e, text: edgeText(e) })), [graph])
  const touching = useMemo(() => (focus ? edges.filter(e => e.from === focus || e.to === focus) : []), [edges, focus])
  const labels = useMemo(() => {
    if (focus) return placeLabels(touching, lay.pos)
    if (edges.length <= 60) return placeLabels(edges, lay.pos)
    return { placed: {}, skipped: edges.map(e => e.id) } // dense graph: labels only on hover or selection
  }, [edges, touching, focus, lay])
  const hovered = hoverEdge ? edges.find(e => e.id === hoverEdge) : null
  const hoverLabel = hovered && !labels.placed[hovered.id] ? placeLabels([hovered], lay.pos).placed[hovered.id] : null
  const neighbours = useMemo(() => { const s = new Set(); for (const e of touching) { s.add(e.from); s.add(e.to) } return s }, [touching])

  const onPointerDown = ev => {
    if (ev.target.closest && ev.target.closest('[data-node]')) return
    drag.current = { x: ev.clientX, y: ev.clientY }
    ev.currentTarget.setPointerCapture && ev.currentTarget.setPointerCapture(ev.pointerId)
  }
  const onPointerMove = ev => {
    if (!drag.current) return
    const dx = ev.clientX - drag.current.x; const dy = ev.clientY - drag.current.y
    drag.current = { x: ev.clientX, y: ev.clientY }
    setView(v => panBy(v, dx, dy))
  }
  const onPointerUp = ev => { drag.current = null; ev.currentTarget.releasePointerCapture && ev.currentTarget.releasePointerCapture(ev.pointerId) }
  const onKey = ev => {
    if (ev.target !== ev.currentTarget) return
    const step = 60
    const k = ev.key
    if (k === 'ArrowLeft') setView(v => panBy(v, step, 0))
    else if (k === 'ArrowRight') setView(v => panBy(v, -step, 0))
    else if (k === 'ArrowUp') setView(v => panBy(v, 0, step))
    else if (k === 'ArrowDown') setView(v => panBy(v, 0, -step))
    else if (k === '+' || k === '=') setView(v => zoomAt(v, 1.2, size.w / 2, size.h / 2))
    else if (k === '-') setView(v => zoomAt(v, 1 / 1.2, size.w / 2, size.h / 2))
    else if (k === 'Escape') onSelect('')
    else return
    ev.preventDefault()
  }

  const dimEdge = e => (focus ? !(e.from === focus || e.to === focus) : false)
  return (
    <div ref={box} tabIndex={0} role="application" aria-label="Topology graph. Arrow keys pan, plus and minus zoom, Escape clears the selection. A table of the same nodes is available under View as table."
      onKeyDown={onKey} className="relative w-full overflow-hidden rounded border border-white/10 bg-[#0b1220] focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-500/60"
      style={{ height, touchAction: 'none', cursor: drag.current ? 'grabbing' : 'grab' }} data-testid="topology-canvas">
      <svg width="100%" height="100%" onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} onClick={ev => { if (ev.target === ev.currentTarget) onSelect('') }}
        role="img" aria-label={`Agent topology: ${graph.nodes.length} nodes, ${graph.edges.length} edges`} style={{ display: 'block' }}>
        <defs>
          <marker id="topo-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto"><path d="M0 0L8 4L0 8z" fill="#94a3b8" /></marker>
          <marker id="topo-arrow-bad" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="8" markerHeight="8" markerUnits="userSpaceOnUse" orient="auto"><path d="M0 0L8 4L0 8z" fill="#f87171" /></marker>
        </defs>
        <g transform={`translate(${view.x},${view.y}) scale(${view.k})`} data-testid="topology-world">
          <g data-layer="edges">
            {edges.map(e => {
              const a = lay.pos[e.from]; const b = lay.pos[e.to]
              if (!a || !b) return null
              const g = edgeGeometry(e.from === e.to ? a : a, e.from === e.to ? a : b)
              const bad = e.failed > 0 || (e.kind === 'tool' && e.errors > 0)
              const on = focus ? !dimEdge(e) : hoverEdge === e.id
              return (
                <g key={e.id}>
                  <path d={g.d} fill="none" stroke={bad ? '#f87171' : '#94a3b8'} strokeWidth={1 + Math.min(4, Math.log2(1 + e.count) * 0.6)} strokeDasharray={bad ? '5 3' : EDGE_DASH[e.kind]}
                    markerEnd={`url(#${bad ? 'topo-arrow-bad' : 'topo-arrow'})`} opacity={on ? 0.95 : dimEdge(e) ? 0.06 : 0.3} />
                  <path d={g.d} fill="none" stroke="transparent" strokeWidth="10" onMouseEnter={() => setHoverEdge(e.id)} onMouseLeave={() => setHoverEdge('')}><title>{`${e.from.split(':').slice(1).join(':')} → ${e.to.split(':').slice(1).join(':')}: ${e.text}`}</title></path>
                </g>
              )
            })}
          </g>
          <g data-layer="nodes">
            {graph.nodes.map(x => {
              const p = lay.pos[x.id]
              if (!p) return null
              const on = sel === x.id
              const dim = (graph.matchCount && !x.match) || (focus && !on && !neighbours.has(x.id))
              const v = x.value
              const stroke = KIND_STROKE[x.kind]
              const noVal = v === null
              const rx = x.kind === 'tool' ? 22 : x.kind === 'model' ? 3 : 8
              const aria = `${KINDS[x.kind].short} ${x.label}: ${noVal ? `no ${metric} data available` : fmtMetric(v, metric)}${x.live ? ', running now' : ''}${x.flagged ? `, ${x.flagged} flagged` : ''}`
              return (
                <g key={x.id} data-node={x.id} data-kind={x.kind} transform={`translate(${p.x},${p.y})`} tabIndex={0} role="button" aria-pressed={on} aria-label={aria} opacity={dim ? 0.4 : 1}
                  onClick={() => onSelect(on ? '' : x.id)} onKeyDown={ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); onSelect(on ? '' : x.id) } }} style={{ cursor: 'pointer', outline: 'none' }}>
                  <title>{`${KINDS[x.kind].tag}: ${x.label}${x.derived ? ` (${x.derived})` : ''}`}</title>
                  <rect width={p.w} height={p.h} rx={rx} fill="#111827" stroke={on ? '#f8fafc' : stroke} strokeWidth={on ? 2.5 : 1.25} strokeDasharray={x.kind === 'mcp' ? '6 3' : undefined} />
                  <circle cx="26" cy="30" r={R} fill="none" stroke="#1f2937" strokeWidth="4" />
                  {!noVal ? <circle cx="26" cy="30" r={R} fill="none" stroke={stroke} strokeWidth="4" strokeDasharray={`${Math.max(1.5, x.share * C)} ${C}`} transform="rotate(-90 26 30)" /> : null}
                  <text x="46" y="15" fontSize="8.5" fontFamily="monospace" fill="#9ca3af" letterSpacing="0.6">{KINDS[x.kind].tag}</text>
                  <text x="46" y="31" fontSize="11.5" fontFamily="monospace" fill="#f3f4f6">{clip(x.label, 20)}</text>
                  <text x="46" y="48" fontSize="11" fontFamily="monospace" fontWeight="bold" fill={noVal ? '#6b7280' : '#e5e7eb'}>{fmtMetric(v, metric)}{noVal ? '' : ''}</text>
                  {x.kind === 'type' && x.members.length ? null : (
                    <text x={p.w - 8} y="48" textAnchor="end" fontSize="9.5" fontFamily="monospace" fill="#9ca3af">
                      {x.kind === 'tool' || x.kind === 'mcp' ? `${x.calls} calls` : x.kind === 'model' ? `${x.requests} req` : `${x.runs} run${x.runs === 1 ? '' : 's'}`}
                    </text>
                  )}
                  {x.live ? <text x={p.w - 8} y="15" textAnchor="end" fontSize="9" fontFamily="monospace" fill="#34d399">● live</text> : null}
                  {x.flagged && !x.live ? <text x={p.w - 8} y="15" textAnchor="end" fontSize="9" fontFamily="monospace" fill="#fbbf24">⚑ {x.flagged}</text> : null}
                  {x.kind === 'type' && x.members.length ? (
                    <g data-testid="topology-toggle" tabIndex={0} role="button" aria-expanded={x.expanded} aria-label={`${x.expanded ? 'Collapse' : 'Expand'} ${x.members.length} subagent runs of ${x.label}`}
                      onClick={ev => { ev.stopPropagation(); onToggle(x.id) }} onKeyDown={ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); ev.stopPropagation(); onToggle(x.id) } }}>
                      <rect x={p.w - 78} y="37" width="70" height="16" rx="8" fill="#1f2937" stroke="#4b5563" />
                      <text x={p.w - 43} y="48.5" textAnchor="middle" fontSize="9" fontFamily="monospace" fill="#e5e7eb">{x.expanded ? '▾' : '▸'} {x.members.length} runs</text>
                    </g>
                  ) : null}
                  {x.expanded ? x.members.slice(0, MEMBER_ROWS).map((m, i) => (
                    <g key={m.run_id} transform={`translate(8,${NODE_ROW_Y + i * 18})`} tabIndex={0} role="link" aria-label={`Open run ${m.label}`} onClick={ev => { ev.stopPropagation(); onOpenRun(m.run_id) }}
                      onKeyDown={ev => { if (ev.key === 'Enter') { ev.stopPropagation(); onOpenRun(m.run_id) } }}>
                      <rect width={p.w - 16} height="16" rx="3" fill="#0f172a" stroke="#1f2937" />
                      <text x="5" y="11.5" fontSize="9.5" fontFamily="monospace" fill="#cbd5e1">{clip(m.label, 18)}</text>
                      <text x={p.w - 21} y="11.5" textAnchor="end" fontSize="9.5" fontFamily="monospace" fill="#9ca3af">{m.running ? '● ' : m.status === 'failed' ? '! ' : ''}{fmtUsd(m.cost)}</text>
                    </g>
                  )) : null}
                  {x.expanded && x.members.length > MEMBER_ROWS ? <text x="10" y={NODE_ROW_Y + MEMBER_ROWS * 18 + 10} fontSize="9.5" fontFamily="monospace" fill="#9ca3af">+{x.members.length - MEMBER_ROWS} more (see detail)</text> : null}
                </g>
              )
            })}
          </g>
          <g data-layer="labels" pointerEvents="none">
            {[...Object.entries(labels.placed).map(([id, r]) => [edges.find(e => e.id === id), r]), ...(hovered && hoverLabel ? [[hovered, hoverLabel]] : [])].filter(([e]) => e).map(([e, r]) => (
              <text key={`l-${e.id}`} data-edge-label={e.id} x={r.x + r.w / 2} y={r.y + LABEL_H - 4} textAnchor="middle" fontSize="10" fontFamily="monospace" fill="#e2e8f0"
                stroke="#0b1220" strokeWidth="3.5" paintOrder="stroke" strokeLinejoin="round">{e.text}</text>
            ))}
          </g>
        </g>
      </svg>
    </div>
  )
}
const NODE_ROW_Y = 64
