import React, { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { KIND_LABEL } from '../../ds/orgTree'
import { addAction, rowFigures } from '../../ds/orgTreeNav'

// The drawn parts of the Organization tree's navigation: a kind icon (an outline drawn in the text colour, so it follows light and
// dark and never carries meaning alone: the kind is also the row's accessible name part), the figures on a row, and the "+ Add" menu.

const PATHS = {
  org: 'M3 21h18M5 21V7l7-4 7 4v14M9 21v-6h6v6',
  department: 'M4 21V9l8-5 8 5v12M9 21v-5h6v5M9 11h.01M15 11h.01',
  workspace: 'M3 7h18v13H3zM8 7V4h8v3M3 12h18',
  group: 'M4 6h16M4 12h16M4 18h10',
  client: 'M4 5h16v11H4zM9 20h6M12 16v4',
  application: 'M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM17 13v7M13.5 16.5h7',
  agent: 'M8 9h8v7H8zM12 9V5M9 13h.01M15 13h.01M5 12v2M19 12v2',
  workflow: 'M5 5h5v5H5zM14 14h5v5h-5zM10 7.5h4a2 2 0 0 1 2 2V14',
  catalog: 'M5 4h12a2 2 0 0 1 2 2v14H7a2 2 0 0 1-2-2zM9 4v16',
  namespace: 'M4 7h16M4 12h16M4 17h16',
}

export function KindIcon({ kind }) {
  return (
    <svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="1.8"
      strokeLinecap="round" strokeLinejoin="round" className="shrink-0 text-gray-400" data-kind={kind}>
      <title>{KIND_LABEL[kind] || kind}</title>
      <path d={PATHS[kind] || PATHS.group} />
    </svg>
  )
}

/** The 2 or 3 numbers of a row; the unit is always printed with the number. */
export function RowFigures({ node }) {
  const figs = rowFigures(node)
  if (!figs.length) return null
  return (
    <span className="hidden sm:inline-flex items-center gap-1.5 cc-text-label text-gray-500 tabular-nums" data-testid="tree-figures">
      {figs.map(f => <span key={f.key} title={f.title} className={f.warn ? 'text-amber-300' : ''}>{f.text}</span>)}
    </span>
  )
}

/** "+ Add": the child the server says may be added here. An item either opens an existing create page or a tab of this node. */
export function AddMenu({ items, onTab }) {
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  useEffect(() => {
    if (!open) return undefined
    const close = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', close)
    return () => document.removeEventListener('mousedown', close)
  }, [open])
  useEffect(() => { if (open && box.current) box.current.querySelector('[role="menuitem"]')?.focus() }, [open])
  if (!items || !items.length) return null
  const key = (e) => {
    const els = [...box.current.querySelectorAll('[role="menuitem"]')]
    const i = els.indexOf(document.activeElement)
    if (e.key === 'Escape') { e.stopPropagation(); setOpen(false); box.current.querySelector('button')?.focus(); return }
    const d = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
    if (d) { e.preventDefault(); els[(i + d + els.length) % els.length]?.focus() }
  }
  const cls = 'block w-full text-left px-3 py-1.5 text-sm text-gray-200 hover:bg-white/10 focus:bg-white/10 focus:outline-none'
  return (
    <div className="relative inline-block" ref={box} onKeyDown={open ? key : undefined} data-testid="org-add">
      <button type="button" aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(o => !o)} data-testid="org-add-button"
        className="rounded border border-white/15 px-2 py-1 text-xs text-gray-200 hover:bg-white/10 focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400">+ Add</button>
      {open && (
        <div role="menu" aria-label="Add to this node" className="absolute left-0 z-20 mt-1 min-w-[10rem] rounded border border-white/15 bg-gray-900 py-1 shadow-lg" data-testid="org-add-menu">
          {items.map(it => {
            const a = addAction(it)
            if (!a) return null
            return a.type === 'link'
              ? <Link key={it.kind} role="menuitem" tabIndex={-1} to={a.to} className={cls} onClick={() => setOpen(false)}>{it.label}</Link>
              : <button key={it.kind} type="button" role="menuitem" tabIndex={-1} className={cls} onClick={() => { setOpen(false); onTab(a) }}>{it.label}</button>
          })}
        </div>
      )}
    </div>
  )
}
