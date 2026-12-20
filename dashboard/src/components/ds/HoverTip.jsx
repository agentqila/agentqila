import React, { useId, useReducer } from 'react'
import { TIP_START, tipReduce } from '../../ds/tipState'

/* A short tooltip for an icon control: shown on hover AND keyboard focus, hidden by Escape until pointer and focus leave
   (ds/tipState.js, WCAG 1.4.13). It never pins on click, so the wrapped control keeps its own click. The tip is visual
   only: the trigger must carry the same text in its own aria-label.
   Props: tip (text or nodes), align ('left' | 'right' | 'center'), children (the trigger), testid. */
export default function HoverTip({ tip, align = 'right', children, className = '', testid }) {
  const id = useId()
  const [s, send] = useReducer(tipReduce, TIP_START)
  const shown = !s.dismissed && (s.hover || s.focus)
  const pos = align === 'left' ? 'left-0' : align === 'center' ? 'left-1/2 -translate-x-1/2' : 'right-0'
  return (
    <span className={`relative inline-flex shrink-0 ${className}`} data-testid={testid}
      onMouseEnter={() => send('enter')} onMouseLeave={() => send('leave')}
      onFocus={() => send('focus')} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) send('blur') }}
      onKeyDown={(e) => { if (e.key === 'Escape' && shown) { e.stopPropagation(); send('escape') } }}>
      {children}
      <span id={id} role="tooltip" aria-hidden="true"
        className={`${shown ? 'visible opacity-100' : 'invisible opacity-0'} transition-opacity absolute top-full z-50 pt-1 ${pos} w-max max-w-[22rem] whitespace-normal pointer-events-none`}>
        <span className="block px-2 py-1 rounded border border-white/20 cc-text-meta shadow-lg font-sans" style={{ background: 'var(--cc-surface-3)', color: 'var(--cc-text-strong)' }}>{tip}</span>
      </span>
    </span>
  )
}
