import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { apiFetch } from '../../api'
import { MAX_ROWS, flattenVisible, fromList, indent, keyAction, kindInfo, toggle, withChildren } from '../../ds/spanTree'

/* The span hierarchy (conversation > run > agent > tool) as a keyboard-accessible tree. The first level is the top-level
   spans (GET /api/spans?roots=1); a node's children are read when it is expanded (GET /api/spans/{id}/tree). Rows are
   memoised and at most MAX_ROWS are on screen. Kind is shown by an icon and its word. Text is 12px or larger. */

function SpanRowBase({ row, selected, focused, onSelect, onToggle, onKey, onMore, setRef }) {
  const { node, depth } = row
  const k = kindInfo(node.kind)
  return (
    <li role="none">
      <div
        role="treeitem" aria-level={depth + 1} aria-selected={selected}
        aria-expanded={row.hasChildren ? row.expanded : undefined}
        tabIndex={focused ? 0 : -1} ref={setRef}
        data-testid={`span-row-${row.id}`} data-kind={node.kind || ''} data-depth={depth}
        onKeyDown={e => onKey(e, row.id)} onClick={() => onSelect(row.id)}
        className={`flex items-center gap-2 py-1 pr-2 rounded cursor-pointer text-xs ${selected ? 'bg-white/10 text-white' : 'text-gray-300 hover:bg-white/5'} focus:outline-none focus-visible:ring-1 focus-visible:ring-cc-accent`}
        style={{ paddingLeft: indent(depth) + 4 }}
      >
        {row.hasChildren ? (
          <button type="button" tabIndex={-1} aria-expanded={row.expanded}
            aria-label={`${row.expanded ? 'Collapse' : 'Expand'} ${k.label} ${node.name}`}
            data-testid={`span-toggle-${row.id}`}
            onClick={e => { e.stopPropagation(); onToggle(row.id) }}
            className="w-5 h-5 shrink-0 text-gray-400 hover:text-white">{row.expanded ? '▾' : '▸'}</button>
        ) : <span className="w-5 h-5 shrink-0" aria-hidden="true" />}
        <span className="shrink-0 text-gray-400" aria-hidden="true">{k.icon}</span>
        <span className="shrink-0 font-semibold text-gray-400">{k.label}</span>
        <span className="truncate" title={node.name}>{node.name}</span>
        {node.childCount > 0 && (
          <span className="ml-auto shrink-0 px-1.5 rounded-full bg-cc-surface-2 text-gray-400" title={`${node.childCount} child spans`}>{node.childCount}</span>
        )}
      </div>
      {row.expanded && row.loaded && row.more && (
        <div style={{ paddingLeft: indent(depth + 1) + 28 }}>
          <button type="button" className="py-1 text-xs text-cc-accent hover:underline" onClick={() => onMore(row.id)}
            data-testid={`span-more-${row.id}`}>Show more children ({node.childCount})</button>
        </div>
      )}
    </li>
  )
}

// A tick makes new row objects with the same content: a row repaints only when what it shows changed.
const same = (a, b) => a.selected === b.selected && a.focused === b.focused && a.row.id === b.row.id && a.row.depth === b.row.depth &&
  a.row.expanded === b.row.expanded && a.row.hasChildren === b.row.hasChildren && a.row.loaded === b.row.loaded && a.row.more === b.row.more &&
  a.row.node.name === b.row.node.name && a.row.node.kind === b.row.node.kind && a.row.node.childCount === b.row.node.childCount &&
  a.onSelect === b.onSelect && a.onToggle === b.onToggle && a.onKey === b.onKey && a.onMore === b.onMore
export const SpanRow = memo(SpanRowBase, same)

/** The tree for already-built rows (presentational: the page owns the state, tests render this). */
export function SpanTreeView({ rows, truncated, selectedId, focusId, onSelect, onToggle, onKey, onMore, refs }) {
  if (!rows.length) return <div className="text-center py-6 text-xs text-gray-600" data-testid="span-tree">No spans</div>
  return (
    <ul role="tree" aria-label="Spans: conversation, run, agent, tool" data-testid="span-tree" className="space-y-0.5">
      {rows.map(r => (
        <SpanRow key={r.id} row={r} selected={r.id === selectedId} focused={r.id === (focusId || (rows[0] && rows[0].id))}
          onSelect={onSelect} onToggle={onToggle} onKey={onKey} onMore={onMore || (() => {})}
          setRef={refs ? (el => { refs.current[r.id] = el }) : undefined} />
      ))}
      {truncated && <li role="none" className="text-xs text-gray-500 px-2 py-1">Showing the first {MAX_ROWS} rows. Collapse a branch to see more.</li>}
    </ul>
  )
}

export default function SpanTree({ selectedId, onSelect, tick }) {
  const [state, setState] = useState(() => fromList([]))
  const [expanded, setExpanded] = useState(() => new Set())
  const [focusId, setFocusId] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const refs = useRef({})
  const rootsReq = useRef(null)
  const childReq = useRef({})

  // the first level: re-read on a live tick (small and indexed); what was opened stays opened
  useEffect(() => {
    if (rootsReq.current) rootsReq.current.abort()
    const ctl = rootsReq.current = new AbortController()
    ;(async () => {
      try {
        const res = await apiFetch('/api/spans?limit=50&roots=1', { signal: ctl.signal })
        if (!res.ok) { setError('The span list could not be read.'); setLoading(false); return }
        const data = await res.json()
        setState(cur => {
          const fresh = fromList(data)
          return { ...fresh, nodes: { ...cur.nodes, ...fresh.nodes }, kids: cur.kids, more: cur.more }
        })
        setError('')
        setLoading(false)
      } catch (e) {
        if (!(e && e.name === 'AbortError')) { setError('The span list could not be read.'); setLoading(false) }
      }
    })()
    return () => ctl.abort()
  }, [tick])

  const loadChildren = useCallback(async (id, limit = 50) => {
    if (childReq.current[id]) childReq.current[id].abort()
    const ctl = childReq.current[id] = new AbortController()
    try {
      const res = await apiFetch(`/api/spans/${id}/tree?limit=${limit}&max_depth=1`, { signal: ctl.signal })
      if (res.ok) {
        const body = await res.json()
        setState(cur => withChildren(cur, body.tree))
      }
    } catch (e) { /* the row stays collapsed-looking; expanding again retries */ }
  }, [])

  const expandedRef = useRef(expanded)
  expandedRef.current = expanded
  const onToggle = useCallback(id => {
    const next = toggle(expandedRef.current, id)
    expandedRef.current = next
    setExpanded(next)
    if (next.has(id)) loadChildren(id)
  }, [loadChildren])
  const onMore = useCallback(id => loadChildren(id, 500), [loadChildren])

  const { rows, truncated } = flattenVisible(state, expanded)
  const rowsRef = useRef(rows)
  rowsRef.current = rows
  const selectRef = useRef(onSelect)
  selectRef.current = onSelect

  const onKey = useCallback((e, id) => {
    const rs = rowsRef.current
    const index = rs.findIndex(r => r.id === id)
    const act = keyAction(rs, index, e.key)
    if (!act) return
    e.preventDefault()
    const row = rs[act.index]
    if (act.type === 'focus') { setFocusId(row.id); const el = refs.current[row.id]; if (el) el.focus() }
    else if (act.type === 'expand' || act.type === 'collapse') onToggle(row.id)
    else if (act.type === 'select') selectRef.current(row.id)
  }, [onToggle])

  if (loading) return <div className="text-xs text-gray-500 py-2">Loading spans…</div>
  if (error) return <div className="text-xs text-red-400 py-2" role="alert">{error}</div>
  return (
    <div className="max-h-[320px] overflow-y-auto border border-cc-border rounded-lg p-1 bg-cc-surface" data-testid="span-tree-panel">
      <SpanTreeView rows={rows} truncated={truncated} selectedId={selectedId} focusId={focusId}
        onSelect={onSelect} onToggle={onToggle} onKey={onKey} onMore={onMore} refs={refs} />
    </div>
  )
}
