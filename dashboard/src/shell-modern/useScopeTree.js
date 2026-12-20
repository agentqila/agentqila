// Loads what the scope tree sidebar draws from: the organization tree (GET /api/account/org-tree, read-only) and the person's
// preferences (ds/scopePrefs.js). Status: loading | ready | error | none (no tree: a plain install). Never throws.
import { useCallback, useEffect, useRef, useState } from 'react'
import { orgTreeApi } from '../workspaceApi'
import { buildTree, isTrivial, mergeTree } from '../ds/scopeTree'
import { cachedScopePrefs, loadScopePrefs, saveScopePrefs } from '../ds/scopePrefs'

const MAX_DEPTS_EAGER = 24
const MAX_PAGES = 4

// Every child of `parent`, page by page (the server pages 50 at a time).
async function readChildren(parent) {
  const out = []
  let after = ''
  for (let i = 0; i < MAX_PAGES; i++) {
    const r = await orgTreeApi.read(after ? { parent, after } : { parent })
    out.push(...(r.nodes || []))
    const next = r.pages && r.pages[parent] && r.pages[parent].next
    if (next === undefined || next === null || next === '') break
    after = String(next)
  }
  return out
}

export function useScopeTree() {
  const [state, setState] = useState({ status: 'loading', tree: null })
  const [prefs, setPrefsState] = useState(() => cachedScopePrefs())
  const live = useRef(true)
  const prefsRef = useRef(prefs)
  useEffect(() => { live.current = true; return () => { live.current = false } }, [])

  useEffect(() => {
    let off = false
    ;(async () => {
      try {
        const r = await orgTreeApi.read({})
        if (off) return
        if (!r || r.ok === false || !Array.isArray(r.nodes)) { setState({ status: r && r.denied ? 'none' : 'error', tree: null }); return }
        let tree = buildTree(r.nodes)
        if (!tree.rootId || isTrivial(tree)) { setState({ status: 'none', tree }); return }
        setState({ status: 'ready', tree })
        const depts = Object.values(tree.byId).filter(n => n.kind === 'department' && n.hasChildren && !n.kids.length).slice(0, MAX_DEPTS_EAGER)
        const more = await Promise.all(depts.map(d => readChildren(d.id).catch(() => [])))
        if (off) return
        tree = mergeTree(tree, more.flat())
        setState({ status: 'ready', tree })
      } catch { if (!off) setState({ status: 'error', tree: null }) }
    })()
    return () => { off = true }
  }, [])

  useEffect(() => {
    let off = false
    loadScopePrefs().then(doc => { if (!off && live.current) { prefsRef.current = doc; setPrefsState(doc) } }).catch(() => {})
    return () => { off = true }
  }, [])

  const setPrefs = useCallback((next) => {
    const doc = typeof next === 'function' ? next(prefsRef.current) : next
    prefsRef.current = doc
    setPrefsState(doc)
    saveScopePrefs(doc)
  }, [])

  // a search the loaded part of the tree does not hold: the server finds it (it knows every node) and its ancestors
  const search = useCallback(async (q) => {
    try {
      const r = await orgTreeApi.read({ q })
      if (r && Array.isArray(r.nodes)) setState(s => (s.tree ? { ...s, tree: mergeTree(s.tree, r.nodes) } : s))
    } catch { /* the loaded part still answers */ }
  }, [])

  return { status: state.status, tree: state.tree, prefs, setPrefs, search }
}
