// Pure rules for a modal dialog's keyboard behaviour, so the cycling logic is testable without a browser.
// The DOM wiring lives in components/ds/DialogLayer.jsx.

// What the browser's Tab key can reach (the dialog filters out hidden ones before it asks).
export const FOCUSABLE_SELECTOR = [
  'a[href]', 'button:not([disabled])', 'input:not([type=hidden]):not([disabled])', 'select:not([disabled])',
  'textarea:not([disabled])', 'summary', '[tabindex]:not([tabindex="-1"])', '[contenteditable="true"]',
].join(',')

// Where Tab / Shift+Tab should go inside a dialog with `count` focusable elements while focus is on `index`
// (-1 = focus is outside every focusable, e.g. on the panel itself or on the page).
// Returns the index to focus, or null when the browser's own move stays inside the dialog (do not intercept).
// With nothing focusable it returns -1: keep focus on the panel.
export function nextTrapIndex(count, index, shift) {
  if (!(count > 0)) return -1
  if (index < 0 || index >= count) return shift ? count - 1 : 0
  if (shift && index === 0) return count - 1
  if (!shift && index === count - 1) return 0
  return null
}

// Which element takes the focus when a dialog opens: one marked data-autofocus, else the first form field, else the first
// focusable other than a close button, else the panel itself. Arguments are elements (or any values); the first present wins.
export function pickInitialFocus({ alreadyInside = null, marked = null, field = null, first = null, panel = null }) {
  return alreadyInside || marked || field || first || panel
}

// Which direct children of <body> to make inert while a dialog is open: every element except the dialog's own host and
// elements that never take focus. `children` = [{ tag, isHost }]. Returns indexes.
const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'LINK', 'TEMPLATE', 'NOSCRIPT'])
export function inertTargets(children) {
  const out = []
  children.forEach((c, i) => { if (c && !c.isHost && !SKIP_TAGS.has(String(c.tag).toUpperCase())) out.push(i) })
  return out
}

// Dialogs can stack (a confirm opened from a dialog): only the top one reacts to Escape. `stack` is an array of ids.
export const isTop = (stack, id) => stack.length > 0 && stack[stack.length - 1] === id
export const pushDialog = (stack, id) => [...stack, id]
export const popDialog = (stack, id) => stack.filter((x) => x !== id)
