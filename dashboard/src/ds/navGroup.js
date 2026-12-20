// The collapsible Workspace group of the shared sidebar: the user's choice wins. The group opens by itself only when the user navigates INTO
// it (the open page was outside it and now is inside); a user who collapses it while on one of its pages keeps it collapsed until they
// leave and come back. Pure (node --test).
export const holdsPage = (items, pathname) => (items || []).some((i) => pathname === i.to || String(pathname || '').startsWith(`${i.to}/`))

/** The next open state: `open` the user's current state, `wasIn` / `isIn` whether the page before / now is one of the group's items. */
export const nextGroupOpen = ({ open, wasIn, isIn }) => (isIn && !wasIn ? true : open)

// ---- remembered open state of the Account console groups (per viewer, localStorage; every access is guarded) ----
export const GROUPS_KEY = 'cc.nav-groups'

/** The remembered {groupLabel: true} map; {} when storage is missing, blocked or holds junk. */
export function readGroupState(key = GROUPS_KEY) {
  try {
    const v = JSON.parse(globalThis.localStorage.getItem(key))
    return v && typeof v === 'object' && !Array.isArray(v) ? v : {}
  } catch { return {} }
}

/** Remember one group's open state (a blocked storage only loses the memory, never the toggle). */
export function writeGroupState(label, open, key = GROUPS_KEY) {
  try { globalThis.localStorage.setItem(key, JSON.stringify({ ...readGroupState(key), [label]: !!open })) } catch { /* not remembered */ }
}

/** The initial open state: the group holding the open page, else what the viewer left; a `defaultOpen` group (the main sidebar groups)
 *  starts open until the viewer folds it. */
export const initialGroupOpen = ({ isIn, saved, defaultOpen = false }) => !!isIn || saved === true || (defaultOpen && saved !== false)

/** The index a group header's arrow key moves focus to (Up/Down wrap-free, Home/End), or -1 for other keys. */
export function headerFocusTarget(key, index, count) {
  if (key === 'ArrowDown') return Math.min(count - 1, index + 1)
  if (key === 'ArrowUp') return Math.max(0, index - 1)
  if (key === 'Home') return 0
  if (key === 'End') return count - 1
  return -1
}
