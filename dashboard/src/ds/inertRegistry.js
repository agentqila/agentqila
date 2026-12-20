// Making the page behind a dialog inert, safely when dialogs open and close in any order. One registry keyed by element: a counter per
// element and the ORIGINAL inert / aria-hidden values, recorded the first time the element is touched. Only the first acquire applies
// the attributes; only the last release puts the originals back. Works on anything with getAttribute / setAttribute / removeAttribute /
// hasAttribute (a DOM element, or a mock in tests).
//
// A dialog layer acquires: every other child of <body>, plus the hosts of the dialogs already open below it, so only the top dialog is
// interactive. When the top one closes its release frees the host below; when the last one closes the page gets its originals back.
export function createInertRegistry() {
  const held = new Map()
  return {
    acquire(els) {
      for (const el of els) {
        let h = held.get(el)
        if (!h) {
          h = { n: 0, inert: el.hasAttribute('inert') ? el.getAttribute('inert') : null, hidden: el.hasAttribute('aria-hidden') ? el.getAttribute('aria-hidden') : null }
          held.set(el, h)
          el.setAttribute('inert', '')
          el.setAttribute('aria-hidden', 'true')
        }
        h.n++
      }
    },
    release(els) {
      for (const el of els) {
        const h = held.get(el)
        if (!h) continue   // a stray release does nothing
        if (--h.n > 0) continue
        held.delete(el)
        if (h.inert === null) el.removeAttribute('inert'); else el.setAttribute('inert', h.inert)
        if (h.hidden === null) el.removeAttribute('aria-hidden'); else el.setAttribute('aria-hidden', h.hidden)
      }
    },
    size() { return held.size },
  }
}

export const inertRegistry = createInertRegistry()
