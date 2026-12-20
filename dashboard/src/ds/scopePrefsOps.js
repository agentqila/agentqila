// Pure edits of the `scope_prefs` document (ds/scopePrefs.js) and of lists: stars, hidden keys, custom order, recents, drag-and-drop
// and keyboard moves. Every function returns a NEW value. The server re-normalizes whatever is saved (the rules are Rust's); these
// only keep the UI honest while the person works (the cap of 8 stars is shown as a message, not silently ignored).
import { MAX_RECENT, MAX_STARS } from './scopePrefs.js'

export const nodeKey = (id) => `n:${id}`
export const groupKey = (tab, group) => `g:${tab}|${group}`
export const pageKey = (tab, page) => `p:${tab}|${page}`

/** Star or unstar a folder. `{doc, message}`: at the cap a new star is refused with a sentence (nothing changes). */
export function toggleStar(doc, id) {
  if (doc.stars.includes(id)) return { doc: { ...doc, stars: doc.stars.filter(x => x !== id) }, message: '' }
  if (doc.stars.length >= MAX_STARS) return { doc, message: `You can star up to ${MAX_STARS}. Unstar one first.` }
  return { doc: { ...doc, stars: [...doc.stars, id] }, message: '' }
}

/** The last visited folders, newest first, the organization never listed. */
export function pushRecent(doc, id, orgId) {
  if (!id || id === orgId) return doc
  const recent = [id, ...doc.recent.filter(x => x !== id)].slice(0, MAX_RECENT)
  return recent.length === doc.recent.length && recent.every((x, i) => x === doc.recent[i]) ? doc : { ...doc, recent }
}

/** Recents shown as chips: the last 4 visited, stars excluded. */
export const recentChips = (doc, orgId, n = 4) => doc.recent.filter(i => !doc.stars.includes(i) && i !== orgId).slice(0, n)

export const isHidden = (doc, key) => doc.hidden.includes(key)
export function setHidden(doc, key, on) {
  const has = doc.hidden.includes(key)
  if (on === has) return doc
  return { ...doc, hidden: on ? [...doc.hidden, key] : doc.hidden.filter(k => k !== key) }
}
export const unhideAll = (doc) => (doc.hidden.length ? { ...doc, hidden: [] } : doc)

export const setNodeOrder = (doc, parentId, ids) => ({ ...doc, order: { ...doc.order, [parentId]: ids } })
export const setPageOrder = (doc, group, names) => ({ ...doc, page_order: { ...doc.page_order, [group]: names } })

/** Take `id` out of `list` and put it before (or after) `targetId`. */
export function reorder(list, id, targetId, after) {
  const a = list.filter(x => x !== id)
  let i = a.indexOf(targetId)
  if (i < 0) i = a.length
  a.splice(after ? i + 1 : i, 0, id)
  return a
}

/** Move one step (-1, +1) or to the top ('top'); the same list when it cannot move. */
export function moveIn(list, id, delta) {
  const i = list.indexOf(id)
  const j = delta === 'top' ? 0 : i + delta
  if (i < 0 || j < 0 || j >= list.length || j === i) return list
  const a = list.slice()
  a.splice(i, 1)
  a.splice(j, 0, id)
  return a
}

/** Sort `items` by a saved order of keys; what the order does not know keeps its place at the end. */
export function byOrder(items, order, keyOf = (x) => x) {
  const o = order || []
  const ix = (x) => { const i = o.indexOf(keyOf(x)); return i < 0 ? Number.MAX_SAFE_INTEGER : i }
  return items.map((x, n) => [x, n]).sort((a, b) => (ix(a[0]) - ix(b[0])) || (a[1] - b[1])).map(p => p[0])
}

/** A drag may only drop on something of the same kind inside the same parent. */
export const canDrop = (drag, target) => !!drag && !!target && drag.type === target.type && drag.parent === target.parent && drag.id !== target.id
/** Dropped on the lower half of the target row: after it. */
export const dropAfter = (clientY, rect) => clientY > rect.top + rect.height / 2
