// Whether a scope tree sidebar is drawing the organization tree right now (modern or Classic shell), and a way for a page to ask the
// sidebar to select a folder, so a page and the sidebar never disagree. A tiny external store: no network, no storage.
import { useSyncExternalStore } from 'react'

let active = false
let requested = { id: '', n: 0 }
const subs = new Set()
const emit = () => subs.forEach((f) => f())
const sub = (f) => { subs.add(f); return () => { subs.delete(f) } }

export function setScopeSidebarActive(v) { if (active !== !!v) { active = !!v; emit() } }
export function isScopeSidebarActive() { return active }
export function useScopeSidebarActive() { return useSyncExternalStore(sub, () => active, () => false) }

/** Ask the sidebar to select a folder (by node id). */
export function requestScope(id) { requested = { id: String(id || ''), n: requested.n + 1 }; emit() }
export function useRequestedScope() { return useSyncExternalStore(sub, () => requested, () => requested) }
