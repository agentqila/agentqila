import React, { useEffect, useId, useReducer, useRef } from 'react'
import { TIP_START, tipReduce, tipVisible } from '../../ds/tipState'

/* Long explanatory text behind a small (i). It shows on hover and keyboard focus, and a click, tap or Enter/Space pins it open. Escape
   hides it however it was opened (also from hover or focus) and it stays hidden until the pointer and focus have left; a second click
   closes it too (rules in ds/tipState.js, WCAG 1.4.13). A click elsewhere closes a pinned tip. The text stays in the page (visibility
   only) and is the button's accessible description (aria-describedby), so a screen reader reads it and tests can find it. The popover is
   part of the hover area (no gap), so it stays open while the pointer is on it.
   Props: children (the text), label (accessible name of the button, default 'More information'), align ('left' | 'right' popover
   edge), className. */
export default function InfoTip({ children, label = 'More information', align = 'left', className = '', testid = 'info-tip' }) {
  const id = useId()
  const [s, send] = useReducer(tipReduce, TIP_START)
  const root = useRef(null)
  const shown = tipVisible(s)
  useEffect(() => {
    if (!s.open) return undefined
    const away = (e) => { if (root.current && !root.current.contains(e.target)) send('outside') }
    document.addEventListener('pointerdown', away)
    return () => document.removeEventListener('pointerdown', away)
  }, [s.open])
  return (
    <span ref={root} className={`relative inline-flex align-middle ${className}`} data-testid={testid} data-open={shown ? 'true' : 'false'}
      data-handles-escape={shown ? '' : undefined}
      onMouseEnter={() => send('enter')} onMouseLeave={() => send('leave')} onFocus={() => send('focus')}
      onBlur={(e) => { if (!root.current || !root.current.contains(e.relatedTarget)) send('blur') }}
      onKeyDown={(e) => { if (e.key === 'Escape' && shown) { e.stopPropagation(); e.preventDefault(); send('escape') } }}>
      <button type="button" aria-label={label} aria-describedby={id} aria-expanded={s.open} onClick={() => send('click')}
        className="inline-flex items-center justify-center w-5 h-5 rounded-full border border-white/40 cc-text-meta leading-none font-sans text-gray-300 hover:text-white hover:border-white/70">i</button>
      <span id={id} role="tooltip"
        className={`${shown ? 'visible opacity-100' : 'invisible opacity-0'} transition-opacity absolute top-full z-40 pt-1 w-64 max-w-[80vw] font-sans font-normal normal-case whitespace-normal ${align === 'right' ? 'right-0' : 'left-0'}`}>
        <span className="block p-2 rounded border border-white/20 cc-text-meta shadow-lg" style={{ background: 'var(--cc-surface-3)', color: 'var(--cc-text-strong)' }}>{children}</span>
      </span>
    </span>
  )
}
