// The flat context menus of the scope tree (right-click or Shift+F10 / the Menu key): one list, no submenus. Pure, node --test.
// Each item is DATA ({id, label, hint, disabled, action}); the component runs the action. Menus: a FOLDER (its common pages, move,
// star, hide, copy link, collapse), a GROUP (its pages, hide), a single PAGE (hide or unhide only).
import { canHideNode, get, visibleKids, KIND_WORD } from './scopeTree.js'
import { workspaceGroups, adminGroups, settingsName } from './folderPages.js'

// The folder's common pages, in this order (then the workspace-only pages for a workspace, then Settings).
export const COMMON_PAGES = ['overview', 'runs', 'incidents', 'cost', 'audit']
export const WORKSPACE_PAGES = ['control-tower', 'debug']

/** Hide / Unhide of one key. Hiding is refused with a reason for the organization, the folder you are in, and what is hidden with its parent. */
export function toggleItem({ hidden, key, label, canHide = true, why = '', via = '' }) {
  if (hidden.has(key)) return { id: `unhide:${key}`, label: `Unhide ${label}`, hint: 'show again', action: { type: 'unhide', key } }
  if (via) return { id: `hide:${key}`, label: `Hide ${label}`, hint: `hidden with ${via}`, disabled: true }
  if (!canHide) return { id: `hide:${key}`, label: `Hide ${label}`, hint: why, disabled: true }
  return { id: `hide:${key}`, label: `Hide ${label}`, hint: 'eye button to restore', action: { type: 'hide', key } }
}

/** The menu of a folder row. `groups` are the nav groups (modernNav) so the pages are the ones this person has. */
export function folderMenu({ tree, ctx, id, groups, hasAdmin }) {
  const n = get(tree, id)
  if (!n) return []
  if (!n.canOpen) return [{ id: 'denied', label: `${n.name}: you do not have access`, disabled: true }]
  const level = n.kind === 'org' ? 'o' : n.kind === 'department' ? 'd' : 'w'
  const pages = workspaceGroups(groups, level).flatMap(g => g.items)
  const out = []
  const goto = (p, label) => ({ id: `go:${p.key}`, label: label || p.label, hint: p.sum ? 'Σ' : '', action: { type: 'go', nodeId: id, tab: 'ws', pageKey: p.key, to: p.to } })
  for (const k of COMMON_PAGES) { const p = pages.find(x => x.key === k); if (p) out.push(goto(p)) }
  if (level === 'w') for (const k of WORKSPACE_PAGES) { const p = pages.find(x => x.key === k); if (p) out.push(goto(p)) }
  if (hasAdmin) {
    const st = adminGroups(groups, level, n.kind).flatMap(g => g.items).find(i => i.key === 'settings' || i.to === '/account/settings')
    if (st) out.push({ id: 'go:settings', label: settingsName(n.kind), action: { type: 'go', nodeId: id, tab: 'admin', pageKey: st.key, to: st.to } })
  }
  out.push({ sep: true, id: 'sep1' })
  if (n.kind !== 'org' && n.parentId) {
    const ids = visibleKids(tree, n.parentId, ctx)
    const i = ids.indexOf(id)
    if (ids.length > 1 && i >= 0) {
      if (i > 0) { out.push({ id: 'up', label: 'Move up', hint: 'Alt+Up', action: { type: 'move', nodeId: id, delta: -1 } }); out.push({ id: 'top', label: 'Move to top', action: { type: 'move', nodeId: id, delta: 'top' } }) }
      if (i < ids.length - 1) out.push({ id: 'down', label: 'Move down', hint: 'Alt+Down', action: { type: 'move', nodeId: id, delta: 1 } })
    }
  }
  if (n.kind !== 'org') {
    const on = ctx.stars.has(id)
    out.push({ id: 'star', label: on ? 'Remove star' : `Star ${n.name}`, action: { type: 'star', nodeId: id } })
  }
  const key = `n:${id}`
  const via = [...(function* () { for (let x = get(tree, n.parentId); x; x = get(tree, x.parentId)) if (ctx.hidden.has(`n:${x.id}`)) yield x.name })()][0] || ''
  out.push(toggleItem({ hidden: ctx.hidden, key, label: n.name, canHide: canHideNode(tree, id, ctx.cur), why: n.kind === 'org' ? 'the organization stays' : 'you are in it', via }))
  out.push({ id: 'copy', label: 'Copy link', action: { type: 'copy', nodeId: id } })
  if (n.kids.length) out.push({ id: 'collapse', label: 'Collapse everything else', action: { type: 'collapse', nodeId: id } })
  return out
}

/** The menu of a group header: its pages (all of them), then hide. */
export function groupMenu({ row, hidden }) {
  const out = row.all.map(p => ({ id: `go:${p.key}`, label: p.label, hint: p.sum ? 'Σ' : '', disabled: !!p.disabled, action: p.disabled ? undefined : { type: 'go', nodeId: row.nodeId, tab: null, pageKey: p.key, to: p.to } }))
  out.push({ sep: true, id: 'sep1' })
  out.push(toggleItem({ hidden, key: row.hiddenKey, label: `${row.label} group` }))
  return out
}

/** A single page row: a menu only for Hide / Unhide (nothing else is useful on one page). */
export function pageMenu({ page, hidden }) {
  return [toggleItem({ hidden, key: page.hiddenKey, label: page.label, via: page.viaGroup && !hidden.has(page.hiddenKey) ? 'its group' : '' })]
}

export const menuTitle = (tree, id) => { const n = get(tree, id); return n ? `${n.name} · ${KIND_WORD[n.kind]}` : '' }

/** Keyboard in an open menu: the next focused index (skipping disabled items), or `close`. Enter and Space are the buttons' own. */
export function menuKey(key, index, items) {
  const live = items.map((it, i) => (it.sep || it.disabled ? -1 : i)).filter(i => i >= 0)
  if (!live.length || key === 'Escape' || key === 'Tab') return { index, close: true }
  const at = live.indexOf(index)
  if (key === 'ArrowDown') return { index: live[(at + 1) % live.length], close: false }
  if (key === 'ArrowUp') return { index: live[(at - 1 + live.length) % live.length], close: false }
  if (key === 'Home') return { index: live[0], close: false }
  if (key === 'End') return { index: live[live.length - 1], close: false }
  return { index, close: false }
}
export const firstLive = (items) => items.findIndex(it => !it.sep && !it.disabled)
/** Is this key press the one that opens the menu from the keyboard? */
export const opensMenu = (e) => e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')
