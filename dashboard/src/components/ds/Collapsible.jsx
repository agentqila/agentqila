import React, { useEffect, useId, useRef, useState } from 'react'
import { useInRouterContext, useLocation } from 'react-router-dom'
import { isAnchorTarget } from '../../ds/anchorTarget'

/* A titled block that opens and closes. Props: title, summary (one short line beside the title, also when closed),
   defaultOpen (true), anchor (element id for #fragment links), testid, actions (extra controls on the title row, always visible), children. The body stays
   mounted while closed (hidden), so a graph keeps its selection and tests can still read it.
   Landing-page panels also pass: count (a number or short figure shown as a badge beside the title while closed, e.g. 5 or '3 pending'),
   status ({ text, tone: 'error' | 'loading' }; a failed or loading panel says so in its header line, open or closed), remember (keep the
   open state per viewer in localStorage under cc_fold_<testid or title>; guarded, so a blocked store just falls back to defaultOpen) and
   nested (no card of its own: for a child that draws its own card). */
const STATUS_TONE = { error: 'text-red-400', loading: 'text-cyan-400 animate-pulse', warn: 'text-amber-300' }
export const foldKey = (testid, title) => `cc_fold_${String(testid || (typeof title === 'string' ? title : '')).toLowerCase().replace(/[^a-z0-9]+/g, '_')}`
function readFold(key, fallback) {
  try { const v = window.localStorage.getItem(key); return v === '1' ? true : v === '0' ? false : fallback } catch { return fallback }
}
export default function Collapsible({ title, summary, defaultOpen = true, testid, actions, children, className = '', anchor, count, status, remember = false, nested = false }) {
  const storeKey = remember ? foldKey(testid, title) : null
  // `anchor`: the element id a link's #fragment targets; a section that is the target of the address opens itself
  const hereHash = () => (typeof window !== 'undefined' && window.location ? window.location.hash : '')
  const [open, setOpenRaw] = useState(() => isAnchorTarget(hereHash(), anchor) || (storeKey ? readFold(storeKey, defaultOpen) : defaultOpen))
  const setOpen = (next) => setOpenRaw((cur) => {
    const v = typeof next === 'function' ? next(cur) : next
    if (storeKey) { try { window.localStorage.setItem(storeKey, v ? '1' : '0') } catch { /* per-viewer convenience only */ } }
    return v
  })
  const panel = useId()
  const section = useRef(null)
  const toggle = useRef(null)
  // In the app the router location carries the fragment (a link to `#anchor` on a mounted tab fires no hashchange); outside a router
  // (or on a plain address change) the hashchange event does. The in-router check is constant for a mounted component.
  const inRouter = useInRouterContext()
  // eslint-disable-next-line react-hooks/rules-of-hooks
  const routed = inRouter ? useLocation().hash : null
  const hash = routed === null ? undefined : routed
  const go = () => {
    // open it, bring it into view and put focus on its toggle, so keyboard and screen-reader users land on it too
    setOpen(true)
    setTimeout(() => {
      if (section.current && section.current.scrollIntoView) section.current.scrollIntoView()
      if (toggle.current) toggle.current.focus()
    }, 0)
  }
  useEffect(() => {
    if (!anchor) return undefined
    if (isAnchorTarget(hash === undefined ? hereHash() : hash, anchor)) go()
    if (hash !== undefined || typeof window === 'undefined' || !window.addEventListener) return undefined
    const on = () => { if (isAnchorTarget(hereHash(), anchor)) go() }
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [anchor, hash]) // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <section ref={section} id={anchor || undefined} className={`${nested ? 'space-y-2' : 'glass-card p-4 space-y-3'} ${className}`} data-testid={testid} data-open={open ? 'true' : 'false'}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <button ref={toggle} type="button" aria-expanded={open} aria-controls={panel} onClick={() => setOpen(o => !o)} className="flex items-center gap-2 text-left group">
          <span aria-hidden="true" className={`text-gray-400 group-hover:text-white text-xs transition-transform ${open ? 'rotate-90' : ''}`}>▶</span>
          <h3 className="text-sm font-bold text-white">{title}</h3>
        </button>
        {count !== undefined && count !== null && count !== '' && !open ? <span className="px-2 py-0.5 rounded-full bg-white/10 text-xs font-mono tabular-nums text-gray-100" data-testid="fold-count">{count}</span> : null}
        {status && status.text ? <span className={`cc-text-meta font-mono ${STATUS_TONE[status.tone] || 'text-gray-400'}`} role={status.tone === 'error' ? 'alert' : 'status'} data-testid="fold-status">{status.text}</span> : null}
        {summary ? <span className="cc-text-meta font-mono text-gray-400">{summary}</span> : null}
        {actions ? <span className="ml-auto flex items-center gap-2">{actions}</span> : null}
      </div>
      <div id={panel} hidden={!open} className="space-y-3">{children}</div>
    </section>
  )
}
