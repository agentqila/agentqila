import { useEffect, useRef, useState } from 'react'
import { kindLabel, treeKey } from '../../ds/explorer'
import { ROW_HEIGHT, typeAhead, windowRange } from '../../ds/orgTree'

// An accessible tree (slice 3 spec 6.3) over the flat rows ds/explorer.js visibleRows() computes: role="tree" with
// one treeitem per row (aria-level, aria-expanded, aria-selected), a roving focus and the keyboard rule of treeKey()
// (Up / Down move, Right expands or enters, Left collapses or goes to the parent, Enter opens, Home / End).
// `selectedId` is the open page; the focus moves without opening it. onToggle(id) expands or collapses, onOpen(id)
// opens. A row may carry `chip` (a small label, e.g. "read only") and `pathOnly` (shown as "(path only)").
// Optional per row: `icon` (a node shown before the name) and `trailing` (a node after it, e.g. badges). `guides` draws a
// vertical line for each indent level.
// Large and lazy trees (Organization tree): a row may carry `setsize` / `posinset` (its true place among its siblings, set as
// aria-setsize / aria-posinset so assistive technology knows the real size when rows are not all mounted), `loading` (a stand-in
// row while children load) or `loadMore` (a row that fetches the next page; Enter or click calls onOpen with its id). With
// `virtualize` (a max height in px) and more than 200 rows only the rows around the scroll position are mounted, plus the focused
// one, so the roving focus never loses its element; typing a letter jumps to the next row starting with it.
export default function TreeView({ rows, selectedId, onToggle, onOpen, label = 'Tree', testid = 'tree', guides = false, virtualize = 0 }) {
  const list = Array.isArray(rows) ? rows : []
  const [focusId, setFocusId] = useState(selectedId || null)
  const refs = useRef(new Map())
  const moved = useRef(false)
  const box = useRef(null)
  const typed = useRef({ text: '', at: 0 })
  const [scrollTop, setScrollTop] = useState(0)

  // The focus follows the open page when it changes (a link, a search hit).
  useEffect(() => { if (selectedId) setFocusId(selectedId) }, [selectedId])

  const shown = list.some(r => r.id === focusId) ? focusId : (list.some(r => r.id === selectedId) ? selectedId : (list[0] && list[0].id))

  const focusIndex = list.findIndex(r => r.id === shown)
  const win = virtualize ? windowRange({ total: list.length, scrollTop, viewport: virtualize, focusIndex }) : { start: 0, end: list.length, before: 0, after: 0, extra: -1, windowed: false }

  useEffect(() => {
    if (!moved.current) return
    moved.current = false
    if (win.windowed && box.current && (focusIndex < win.start || focusIndex >= win.end)) box.current.scrollTop = Math.max(0, focusIndex * ROW_HEIGHT - virtualize / 2)
    const el = refs.current.get(shown)
    if (el) el.focus()
  }, [shown])  // eslint-disable-line react-hooks/exhaustive-deps

  const onKeyDown = e => {
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey && e.key !== ' ') {
      const now = Date.now()
      typed.current = { text: (now - typed.current.at < 700 ? typed.current.text : '') + e.key, at: now }
      const hit = typeAhead(list, shown, typed.current.text)
      if (hit) { e.preventDefault(); moved.current = true; setFocusId(hit) }
      return
    }
    const out = treeKey(list, shown, e.key)
    if (!out.select && !out.toggle && !out.open) return
    e.preventDefault()
    if (out.select) { moved.current = true; setFocusId(out.select) }
    if (out.toggle && onToggle) onToggle(out.toggle)
    if (out.open && onOpen) onOpen(out.open)
  }

  const shownRows = win.windowed ? list.slice(win.start, win.end).concat(win.extra >= 0 ? [list[win.extra]] : []) : list
  return (
    <div role="tree" aria-label={label} data-testid={testid} onKeyDown={onKeyDown} className="text-[12px] font-mono"
      ref={box} onScroll={virtualize ? e => setScrollTop(e.currentTarget.scrollTop) : undefined}
      style={virtualize && win.windowed ? { maxHeight: `${virtualize}px`, overflowY: 'auto' } : undefined}>
      {win.windowed && win.before > 0 ? <div aria-hidden="true" style={{ height: `${win.before}px` }} /> : null}
      {shownRows.map(r => {
        const selected = r.id === selectedId
        return (
          <div key={r.id} role="treeitem" aria-level={(r.depth || 0) + 1} aria-selected={selected}
            aria-expanded={r.hasChildren ? !!r.expanded : undefined} tabIndex={r.id === shown ? 0 : -1}
            aria-setsize={Number.isFinite(r.setsize) ? r.setsize : undefined} aria-posinset={Number.isFinite(r.posinset) ? r.posinset : undefined}
            aria-busy={r.loading ? true : undefined}
            ref={el => { if (el) refs.current.set(r.id, el); else refs.current.delete(r.id) }}
            data-testid={`tree-${r.id}`} onFocus={() => setFocusId(r.id)}
            onClick={() => { setFocusId(r.id); if (onOpen && !r.loading) onOpen(r.id) }}
            className={`flex items-center gap-1 rounded pr-2 py-[3px] ${virtualize ? 'h-[30px]' : ''} cursor-pointer outline-none focus-visible:ring-1 focus-visible:ring-cyan-500/50 ${selected
              ? 'bg-cyan-500/10 text-cyan-300' : (r.loadMore ? 'text-cyan-300/80 hover:text-cyan-200' : 'text-gray-400 hover:text-gray-200 hover:bg-white/[0.03]')}`}
            style={{ paddingLeft: guides ? '4px' : `${4 + (r.depth || 0) * 14}px` }}>
            {guides && Array.from({ length: r.depth || 0 }, (_, i) => (
              <span key={i} aria-hidden="true" data-testid="tree-guide" className="w-[14px] shrink-0 self-stretch border-l border-white/10 ml-[1px]" />
            ))}
            <span aria-hidden="true" className="w-4 shrink-0 text-center text-gray-600 hover:text-gray-300"
              onClick={e => { if (r.hasChildren) { e.stopPropagation(); if (onToggle) onToggle(r.id) } }}>
              {r.hasChildren ? (r.expanded ? '▾' : '▸') : ''}
            </span>
            {r.icon ? <span aria-hidden="true" className="shrink-0">{r.icon}</span> : null}
            <span className={`truncate ${r.match ? 'text-gray-100' : ''}`}>{r.name}</span>
            {r.kind === 'asset' && r.assetKind && <span className="text-[10px] text-gray-600 shrink-0">{kindLabel(r.assetKind)}</span>}
            {r.pathOnly && r.kind !== 'asset' && <span className="text-gray-600 shrink-0">(path only)</span>}
            {r.trailing ? <span className="ml-auto pl-1 shrink-0 flex items-center gap-1">{r.trailing}</span> : null}
            {r.chip && <span className="ml-1 shrink-0 rounded border border-white/10 px-1 text-[9px] text-gray-500">{r.chip}</span>}
          </div>
        )
      })}
      {win.windowed && win.after > 0 ? <div aria-hidden="true" style={{ height: `${win.after}px` }} /> : null}
    </div>
  )
}
