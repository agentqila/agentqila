import React, { useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { FOCUSABLE_SELECTOR, nextTrapIndex, pickInitialFocus, inertTargets, isTop, pushDialog, popDialog } from '../../ds/focusTrap'
import { inertRegistry } from '../../ds/inertRegistry'

const FIELD = 'input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled])'
let stack = []
let lockCount = 0
let hosts = []   // hosts of the open dialogs, bottom first
let savedOverflow = ''
let nextId = 0

const visible = (el) => !el.hidden && !el.closest('[hidden],[inert]') && (el.getClientRects ? el.getClientRects().length > 0 : true)

/* The behaviour every modal dialog shares. Wrap the dialog's markup (its fixed overlay) in <DialogLayer>:
   - it is rendered into a host element at the end of <body>, and the rest of the page (every other child of <body>) is made
     inert and aria-hidden while it is open, so neither Tab, a screen-reader cursor nor a click reaches the page behind;
   - Tab and Shift+Tab cycle inside it (rules in ds/focusTrap.js);
   - Escape calls onClose (only the top dialog answers; dismissible={false} ignores it);
   - the page behind does not scroll;
   - on open the focus goes to what is already focused inside (an autofocus field), else [data-autofocus], else the first field,
     else the panel ([data-dialog-panel] or the first child); on close it returns to the element that had it before.
   Without a DOM (server render in tests) it renders its children in place. */
export default function DialogLayer({ onClose, dismissible = true, children }) {
  const hasDom = typeof document !== 'undefined' && !!document.body
  const [host] = useState(() => (hasDom ? Object.assign(document.createElement('div'), { className: 'cc-dialog-host' }) : null))
  const before = useRef(hasDom ? document.activeElement : null)   // read while rendering: an autofocus field would already have taken it
  const close = useRef(onClose)
  close.current = onClose
  const dismissRef = useRef(dismissible)
  dismissRef.current = dismissible   // read at key time: changing it must not rebuild the layer or move focus
  const id = useRef(++nextId)

  useLayoutEffect(() => {
    if (!host) return undefined
    const me = id.current
    document.body.appendChild(host)
    stack = pushDialog(stack, me)
    // the rest of the page and the hosts of the dialogs below become inert (one registry: any close order restores the originals)
    const kids = Array.from(document.body.children)
    const touched = [...inertTargets(kids.map((el) => ({ tag: el.tagName, isHost: el === host }))).map((i) => kids[i]).filter((el) => !hosts.includes(el)), ...hosts]
    inertRegistry.acquire(touched)
    hosts = [...hosts, host]
    if (lockCount++ === 0) { savedOverflow = document.body.style.overflow; document.body.style.overflow = 'hidden' }

    const panel = host.querySelector('[data-dialog-panel]') || host.firstElementChild
    const items = () => Array.from(host.querySelectorAll(FOCUSABLE_SELECTOR)).filter(visible)
    const inside = host.contains(document.activeElement) && document.activeElement !== host ? document.activeElement : null
    const first = items().find((el) => el.getAttribute('aria-label') !== 'Close') || null
    const target = pickInitialFocus({ alreadyInside: inside, marked: host.querySelector('[data-autofocus]'), field: host.querySelector(FIELD), first, panel })
    if (target && target.focus) target.focus()

    const onKey = (e) => {
      if (e.key === 'Escape') {
        // whoever handles Escape itself (an open tip, a menu) goes first: bubble phase, and a marked element or a handled event is left alone
        const own = e.defaultPrevented || (e.target && e.target.closest && e.target.closest('[data-handles-escape]'))
        if (!own && dismissRef.current && isTop(stack, me) && close.current) { e.stopPropagation(); close.current() }
      } else if (e.key === 'Tab' && isTop(stack, me)) {
        const list = items()
        const to = nextTrapIndex(list.length, list.indexOf(document.activeElement), e.shiftKey)
        if (to === null) return
        e.preventDefault()
        const el = to < 0 ? panel : list[to]
        if (el && el.focus) el.focus()
      }
    }
    // focus that escapes (a script, the address bar and back) is pulled back in
    const onFocusIn = (e) => { if (isTop(stack, me) && !host.contains(e.target) && panel && panel.focus) panel.focus() }
    document.addEventListener('keydown', onKey)
    document.addEventListener('focusin', onFocusIn)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('focusin', onFocusIn)
      stack = popDialog(stack, me)
      hosts = hosts.filter((h) => h !== host)
      inertRegistry.release(touched)
      if (--lockCount === 0) document.body.style.overflow = savedOverflow
      if (host.parentNode) host.parentNode.removeChild(host)
      const b = before.current
      if (b && typeof b.focus === 'function' && document.contains(b)) b.focus()
    }
  }, [host])

  return host ? createPortal(children, host) : children
}
