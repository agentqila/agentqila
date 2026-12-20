import React, { useEffect, useRef, useState, useCallback } from 'react'
import { SIDEBAR_MIN, maxFor, clampWidth, widthAfterKey, readSaved, writeSaved, clearSaved } from '../../ds/sidebarWidth.js'

/* The sidebar's width, kept in the CSS variable `--sidebar-w` on the element `targetRef` points at, and saved per person in
   the browser. Returns the width and the actions the handle uses. */
export function useSidebarWidth(dflt, targetRef) {
  const vw = () => (typeof window === 'undefined' ? 1440 : window.innerWidth)
  const [max, setMax] = useState(() => maxFor(vw()))
  const [width, setWidth] = useState(() => (typeof window === 'undefined' ? dflt : readSaved(dflt, maxFor(vw()))))
  useEffect(() => {
    const on = () => { const m = maxFor(vw()); setMax(m); setWidth(w => clampWidth(w, m)) }
    on()
    window.addEventListener('resize', on)
    return () => window.removeEventListener('resize', on)
  }, [])
  useEffect(() => { if (targetRef.current) targetRef.current.style.setProperty('--sidebar-w', `${width}px`) }, [width, targetRef])
  const commit = useCallback((w) => { const c = clampWidth(w, max); setWidth(c); writeSaved(c) }, [max])
  const reset = useCallback(() => { clearSaved(); setWidth(clampWidth(dflt, max)) }, [dflt, max])
  return { width, max, commit, reset }
}

/* The thin drag handle on the sidebar's right edge. `edgeRef` is the sidebar (its left edge anchors the pointer maths). */
export default function SidebarResizer({ width, max, commit, reset, edgeRef }) {
  const [dragging, setDragging] = useState(false)
  const start = useRef(null)
  const down = (e) => {
    if (e.button != null && e.button !== 0) return
    start.current = edgeRef && edgeRef.current ? edgeRef.current.getBoundingClientRect().left : 0
    try { e.currentTarget.setPointerCapture(e.pointerId) } catch { /* not supported */ }
    setDragging(true)
    e.preventDefault()
  }
  const move = (e) => { if (dragging && start.current != null) commit(e.clientX - start.current) }
  const up = (e) => { setDragging(false); start.current = null; try { e.currentTarget.releasePointerCapture(e.pointerId) } catch { /* ignore */ } }
  const key = (e) => {
    const w = widthAfterKey(width, e.key, max)
    if (w == null) return
    e.preventDefault(); commit(w)
  }
  return (
    <div role="separator" aria-orientation="vertical" aria-label="Resize sidebar" aria-valuenow={width} aria-valuemin={SIDEBAR_MIN} aria-valuemax={max}
      tabIndex={0} className={`cc-sbresize${dragging ? ' dragging' : ''}`} data-testid="sidebar-resizer"
      onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up} onKeyDown={key} onDoubleClick={reset} />
  )
}
