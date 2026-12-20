import React, { useEffect, useId, useRef, useState } from 'react'
import DialogLayer from './DialogLayer'

// The id of the page's <main>: the skip link's target and a stable anchor for tests.
export const MAIN_ID = 'main-content'

/* 'Skip to main content': the first focusable element of a shell. It moves focus to <main> in script (no #hash, so a router that
   reads the hash is not disturbed); the href is kept for assistive tools. Visible only while focused. */
export function SkipLink() {
  return (
    <a href={`#${MAIN_ID}`} className="cc-skip-link" data-testid="skip-link"
      onClick={(e) => { const m = typeof document !== 'undefined' && document.getElementById(MAIN_ID); if (m) { e.preventDefault(); m.focus(); if (m.scrollIntoView) m.scrollIntoView({ block: 'start' }) } }}>
      Skip to main content
    </a>
  )
}

/* The navigation column of a shell, responsive. From the md breakpoint (768px) it is the fixed column it always was. Below it the
   column is hidden behind a Menu button (aria-expanded, aria-controls). Open, the same <aside> moves into a modal DialogLayer drawer
   (inert page behind, Tab trapped, Escape closes, focus returns to the button), with its own Close button; a click on a link or the
   backdrop closes it too. Every entry of the navigation stays reachable. Growing past md while it is open closes it.
   children: the <aside> (with its <nav aria-label>). The parent row must be `flex flex-col md:flex-row`. */
export default function NavFrame({ children, brand = 'AgentQila' }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  const btn = useRef(null)
  const shut = () => setOpen(false)
  // focus returns to the Menu button once the drawer is gone (it is inert while the drawer is open)
  const was = useRef(false)
  useEffect(() => { if (was.current && !open && btn.current) btn.current.focus(); was.current = open }, [open])
  useEffect(() => {
    if (!open || typeof window === 'undefined' || !window.matchMedia) return undefined
    const mq = window.matchMedia('(min-width: 768px)')
    const onChange = (e) => { if (e.matches) setOpen(false) }
    if (mq.addEventListener) mq.addEventListener('change', onChange)
    return () => { if (mq.removeEventListener) mq.removeEventListener('change', onChange) }
  }, [open])
  const closeOnLink = (e) => { if (e.target.closest && e.target.closest('a[href]')) shut() }
  return (
    <>
      <SkipLink />
      <div className="md:hidden flex items-center gap-3 h-11 px-3 shrink-0 bg-[#0a0e17] border-b border-white/10" data-testid="nav-mobile-bar">
        <button ref={btn} type="button" aria-expanded={open} aria-haspopup="dialog" aria-controls={id} aria-label="Menu" onClick={() => setOpen(true)} data-testid="nav-menu-button"
          className="inline-flex items-center gap-2 px-2.5 py-1.5 rounded border border-white/30 text-gray-100 text-sm">
          <span aria-hidden="true">☰</span><span>Menu</span>
        </button>
        <span className="text-sm font-bold text-white truncate">{brand}</span>
      </div>
      {open ? (
        <DialogLayer onClose={shut}>
          <div className="fixed inset-0 z-50 md:hidden" role="dialog" aria-modal="true" aria-label="Navigation menu" data-testid="nav-drawer">
            <div className="absolute inset-0 bg-black/60" aria-hidden="true" onClick={shut} />
            <div id={id} data-dialog-panel tabIndex={-1} onClick={closeOnLink} data-testid="nav-frame" data-open="true" className="absolute inset-y-0 left-0 flex flex-col max-w-[85vw] bg-[#0a0e17] shadow-2xl">
              <button type="button" onClick={shut} className="self-end m-2 px-2.5 py-1 rounded border border-white/30 text-gray-100 text-sm" data-testid="nav-close">Close menu</button>
              <div className="flex-1 min-h-0 flex">{children}</div>
            </div>
          </div>
        </DialogLayer>
      ) : (
        <div id={id} data-testid="nav-frame" data-open="false" className="hidden md:contents">{children}</div>
      )}
    </>
  )
}
