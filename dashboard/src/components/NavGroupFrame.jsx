import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { holdsPage, nextGroupOpen, readGroupState, writeGroupState, initialGroupOpen, headerFocusTarget } from '../ds/navGroup'

// Up/Down/Home/End move focus between the group headers of the sidebar (Enter and Space toggle: the header is a button).
function moveAmongHeaders(e) {
  const nav = e.currentTarget.closest('nav')
  const heads = nav ? [...nav.querySelectorAll('[data-testid="nav-group-toggle"]')] : []
  const to = headerFocusTarget(e.key, heads.indexOf(e.currentTarget), heads.length)
  if (to >= 0 && heads[to]) { e.preventDefault(); heads[to].focus() }
}

/**
 * One sidebar group of either Classic sidebar (the workspace/Account AppShell and the local Sidebar). A section without a name is a plain
 * list; a `collapsible` one has a toggle header that opens by itself when navigation moves INTO one of its pages; `remember` keeps the
 * viewer's choice (guarded localStorage); `defaultOpen` groups start open until folded. Renders nothing when `items` is empty.
 */
export default function NavGroupFrame({ section, items, children }) {
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const isIn = holdsPage(items, pathname)
  const [open, setOpen] = useState(() => initialGroupOpen({ isIn, saved: section.remember ? readGroupState()[section.section] : false, defaultOpen: section.defaultOpen }))
  const wasIn = useRef(isIn)
  // auto-open only on navigation INTO the group; the toggle is never dead (a collapse on one of its pages sticks)
  useEffect(() => { setOpen(o => nextGroupOpen({ open: o, wasIn: wasIn.current, isIn })); wasIn.current = isIn }, [isIn])
  if (!items.length) return null
  const shown = !section.collapsible || open
  const groupId = `nav-group-${String(section.section).toLowerCase().replace(/[^a-z0-9]/g, '-')}`
  return (
    <div className={section.defaultOpen ? 'mb-2' : 'mb-4'} data-testid={section.collapsible ? 'nav-group' : undefined} role={section.collapsible ? 'group' : undefined} aria-label={section.collapsible ? section.section : undefined}>
      {section.collapsible ? (
        <button type="button" aria-expanded={shown} aria-controls={shown ? groupId : undefined} onClick={() => { const o = section.to ? true : !open; setOpen(o); if (section.remember) writeGroupState(section.section, o); if (section.to) navigate(section.to) }} onKeyDown={moveAmongHeaders} data-testid="nav-group-toggle"
          className={`w-full flex items-center justify-between px-5 ${section.defaultOpen ? 'py-1.5' : 'py-2'} cc-text-label font-bold text-gray-500 uppercase tracking-[0.15em] border-b border-white/5 mb-1 hover:text-gray-300`}>
          <span>{section.section}</span><span aria-hidden="true">{shown ? '▾' : '▸'}</span>
        </button>
      ) : section.section ? (
        <div className="px-5 py-2 cc-text-label font-bold text-gray-500 uppercase tracking-[0.15em] border-b border-white/5 mb-1">{section.section}</div>
      ) : null}
      {shown ? <div id={groupId}>{children}</div> : null}
    </div>
  )
}
