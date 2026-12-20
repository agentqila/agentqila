// The scope tree sidebar of the modern shell (spec 2026-11-25-scope-tree-sidebar.md). The model is pure (ds/scopeTree.js, ds/folderPages.js,
// ds/scopeMenu.js, ds/scopePrefsOps.js, ds/treeScope.js); this file draws it and wires events. When there is no tree to draw (loading,
// failed, or a plain install with one workspace) it renders `fallback`: today's flat menu, unchanged.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { scope as scopeCtl } from '../api'
import { parseWsPath, wsPath } from '../shell'
import { setTreeLevel } from '../ds/viewLevel'
import { navTarget } from '../ds/sidebarNav'
import {
  buildRows, canHideNode, chipNodes, collapseOthers, completeOrder, countLine, defaultCtx, departmentsOf, filtersOn, forced, get, hiddenVia, under,
  SHOWS, SORTS, SPEND_STEPS, selectNode, visibleKids, KIND_WORD, PAGE, openPath,
} from '../ds/scopeTree'
import { currentPageKey, groupRowsOf, hasAdminTab, pagesForFolder } from '../ds/folderPages'
import { folderMenu, groupMenu, menuKey, menuTitle, opensMenu, pageMenu, firstLive } from '../ds/scopeMenu'
import { canDrop, dropAfter, moveIn, pushRecent, recentChips, reorder, setHidden, setNodeOrder, setPageOrder, toggleStar, unhideAll } from '../ds/scopePrefsOps'
import { folderTarget, loadTreeScope, pageHref, saveTreeScope, scopeOfNode, startFolder } from '../ds/treeScope'
import { sidebarTab, sidebarTabs, startCtx } from '../ds/scopeStart'
import { useScopeTree } from './useScopeTree'
import { compactUsd, exactUsd } from '../ds/spendFormat'
import { setScopeSidebarActive, useRequestedScope } from '../ds/scopeSidebarActive'

const UI_KEY = 'cc.scope-ui'
const ui0 = () => { try { const v = JSON.parse(localStorage.getItem(UI_KEY) || '{}'); return v && typeof v === 'object' ? v : {} } catch { return {} } }
const uiSave = (v) => { try { localStorage.setItem(UI_KEY, JSON.stringify(v)) } catch { /* not remembered */ } }

// What the sidebar last settled on in this browser: 'tree' (the scope tree) or 'flat' (a plain install, no tree). While the tree loads we draw
// that shape: a tree-shaped skeleton by default, the flat menu only where the flat menu is what ends up there.
const SHAPE_KEY = 'cc.scope-shape'
const rememberedShape = () => { try { return localStorage.getItem(SHAPE_KEY) } catch { return null } }
const rememberShape = (v) => { try { if (localStorage.getItem(SHAPE_KEY) !== v) localStorage.setItem(SHAPE_KEY, v) } catch { /* not remembered */ } }

// Placeholder with the tree's silhouette (tabs, search, an indented list) so nothing jumps when the tree arrives.
function TreeSkeleton() {
  const rows = [[0, 62], [1, 54], [2, 70], [2, 48], [1, 58], [1, 44]]
  return (
    <div className="mx-st mx-st-skel" role="status" aria-busy="true" aria-label="Loading the organization tree" data-testid="scope-skeleton">
      <div className="mx-st-skel-bar tabs" />
      <div className="mx-st-skel-bar search" />
      <div className="mx-st-skel-list" aria-hidden="true">
        {rows.map(([lvl, w], i) => <div key={i} className="mx-st-skel-bar row" style={{ marginLeft: lvl * 14, width: `${w}%` }} />)}
      </div>
    </div>
  )
}

const I = {
  chev: <svg viewBox="0 0 12 12" aria-hidden="true"><path d="M4.5 2.5 8 6l-3.5 3.5" /></svg>,
  plus: <svg viewBox="0 0 12 12" aria-hidden="true"><path d="M6 2.5v7M2.5 6h7" /></svg>,
  star: <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z" /></svg>,
  starOn: <svg viewBox="0 0 16 16" aria-hidden="true" className="on"><path d="M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z" /></svg>,
  org: <svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3" y="2.5" width="10" height="11" rx="1.6" /><path d="M6 5.5h1M9 5.5h1M6 8h1M9 8h1M7 13.5v-2h2v2" /></svg>,
  ws: <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.8 13.5 4.8v6.4L8 14.2 2.5 11.2V4.8z" /><path d="M2.8 5 8 8l5.2-3M8 8v6" /></svg>,
  people: <svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="6" cy="6" r="2.3" /><path d="M1.8 13c.3-2.3 2.2-3.6 4.2-3.6s3.9 1.3 4.2 3.6" /><path d="M10.5 3.8a2.2 2.2 0 0 1 0 4.4M12 9.6c1.4.4 2.3 1.5 2.5 3.4" /></svg>,
  filter: <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 4h12M4.5 8h7M7 12h2" /></svg>,
  eye: <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z" /><circle cx="8" cy="8" r="2" /></svg>,
  eyeOff: <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 2l12 12" /><path d="M6.2 3.9A6.6 6.6 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5a11 11 0 0 1-2.1 2.6M4 5.4C2.5 6.6 1.5 8 1.5 8S4 12.5 8 12.5c.9 0 1.7-.2 2.4-.5" /><path d="M6.6 6.6a2 2 0 0 0 2.8 2.8" /></svg>,
}
// a department's colour: one of eight tokens by its place among the departments
const deptTone = (tree, n) => {
  const d = n.kind === 'department' ? n : (n.kind === 'workspace' && get(tree, n.parentId) && get(tree, n.parentId).kind === 'department' ? get(tree, n.parentId) : null)
  if (!d) return 'none'
  const i = departmentsOf(tree).findIndex(x => x.id === d.id)
  return String((i < 0 ? 0 : i) % 8)
}
const usd = compactUsd
const mark = (name, q) => {
  if (!q) return name
  const i = name.toLowerCase().indexOf(q.toLowerCase())
  return i < 0 ? name : <>{name.slice(0, i)}<mark>{name.slice(i, i + q.length)}</mark>{name.slice(i + q.length)}</>
}

export default function ScopeSidebar(props) {
  const data = useScopeTree()
  return <ScopeSidebarView {...props} {...data} />
}

// The drawing, given its data (so a server render can pass a loaded tree).
export function ScopeSidebarView({ area, groups, pathname, debugOn, incidentBadge, onNavigate, sharedPaths, fallback, backTo, adminTo, status, tree, prefs, setPrefs, search }) {
  const navigate = useNavigate()
  const saved = useRef(ui0())
  const [ctx0, setCtx0] = useState(() => {
    const base = { ...defaultCtx(), sortBy: saved.current.sortBy || 'name', spendMin: saved.current.spendMin || defaultCtx().spendMin }
    return tree ? startCtx(tree, base, pathname, groups, undefined, area) : base
  })
  const [q, setQ] = useState('')
  const [fopen, setFopen] = useState(false)
  const [msg, setMsg] = useState('')
  const [menu, setMenu] = useState(null)
  const [drag, setDrag] = useState(null)
  const [drop, setDrop] = useState(null)
  const [focusKey, setFocusKey] = useState('')
  const treeRef = useRef(null)
  const searchRef = useRef(null)
  const lastTrigger = useRef(null)
  const started = useRef(!!tree)

  const hidden = useMemo(() => new Set(prefs.hidden), [prefs.hidden])
  const stars = useMemo(() => new Set(prefs.stars), [prefs.stars])
  const ctx = useMemo(() => ({ ...ctx0, q: q.trim(), hidden, stars, order: prefs.order, pageOrder: prefs.page_order }), [ctx0, q, hidden, stars, prefs.order, prefs.page_order])
  const patch = useCallback((p) => setCtx0(c => ({ ...c, ...(typeof p === 'function' ? p(c) : p) })), [])

  // first draw: the folder the URL (or the last visit) names; the tab follows the page
  useEffect(() => {
    if (!tree || started.current) return
    started.current = true
    setCtx0(c => startCtx(tree, c, pathname, groups, undefined, area))
  }, [tree, pathname, groups]) // eslint-disable-line react-hooks/exhaustive-deps
  // another workspace chosen elsewhere (the top bar, a link): the tree follows unless that workspace is inside the folder already
  const urlWs = (parseWsPath(pathname) || {}).ws || ''
  useEffect(() => {
    if (!tree || !started.current || !urlWs) return
    const n = get(tree, urlWs)
    if (n && n.canOpen && ctx0.cur && !(tree.byId[ctx0.cur] && (ctx0.cur === urlWs || (tree.byId[ctx0.cur].kind !== 'workspace' && get(tree, urlWs) && (function inside() { for (let x = n; x; x = get(tree, x.parentId)) if (x.id === ctx0.cur) return true; return false })())))) {
      setCtx0(c => selectNode(tree, c, urlWs))
      saveTreeScope(urlWs)
    }
  }, [tree, urlWs]) // eslint-disable-line react-hooks/exhaustive-deps

  // a search the loaded part does not answer asks the server (it knows every node)
  useEffect(() => {
    const s = q.trim()
    if (!s || !tree) return undefined
    const t = setTimeout(() => search(s), 250)
    return () => clearTimeout(t)
  }, [q, tree, search])

  useEffect(() => {
    const on = (e) => {
      if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey && !/^(INPUT|TEXTAREA|SELECT)$/.test((e.target && e.target.tagName) || '') && !(e.target && e.target.isContentEditable) && searchRef.current) {
        e.preventDefault(); searchRef.current.focus()
      }
    }
    window.addEventListener('keydown', on)
    return () => window.removeEventListener('keydown', on)
  }, [])

  const cur = tree && get(tree, ctx0.cur)
  // the Admin tab shows only at a folder where the person has Admin rows; if it was open and goes away, the Workspace tab shows
  const adminHere = hasAdminTab(groups, cur && cur.kind)
  const tab = sidebarTab(area, adminHere)
  const page = cur ? currentPageKey(pagesForFolder(groups, tab, cur.kind), pathname) : ''
  const full = useMemo(() => ({ ...ctx, tab, page }), [ctx, tab, page])
  const rows = useMemo(() => (tree && status === 'ready' ? buildRows(tree, full, { pagesFor: (n) => pagesForFolder(groups, tab, n.kind), groupRowsOf }) : null), [tree, status, full, groups, tab])

  // the page tells the organization tree page when this sidebar is the tree (it then drops its own copy), and can ask it to select a folder
  const ready = status === 'ready' && !!tree && !!rows && !!cur
  useEffect(() => { setScopeSidebarActive(ready); return () => setScopeSidebarActive(false) }, [ready])
  const asked = useRequestedScope()
  useEffect(() => {
    if (!ready || !asked.id || asked.id === ctx0.cur) return
    const n = get(tree, asked.id)
    if (!n || !n.canOpen) return
    saveTreeScope(n.id)
    setCtx0(c => selectNode(tree, c, n.id))
  }, [asked.n, ready]) // eslint-disable-line react-hooks/exhaustive-deps

  // remember which shape this browser ends up with, so the next refresh draws that shape while the tree loads (no flat-menu flash for a tree install)
  useEffect(() => { if (status === 'ready') rememberShape('tree'); else if (status === 'none') rememberShape('flat') }, [status])

  if (status === 'loading' && rememberedShape() !== 'flat') return <TreeSkeleton />
  if (status !== 'ready' || !tree || !rows || !cur) {
    return (
      <div data-testid="scope-fallback" aria-busy={status === 'loading'}>
        {status === 'error' && <p className="mx-st-note" role="status" data-testid="scope-error">The organization tree could not be loaded, so the page list is shown instead.</p>}
        {fallback}
      </div>
    )
  }

  // ---- actions ----
  const say = (m) => setMsg(m)
  const goPage = (node, pageRow, newTab) => {
    const sc = scopeOfNode(node, tree)
    if (!pageRow.to) return
    const href = pageHref(navTarget(pageRow, debugOn), sc)
    chooseFolder(node, { tab: newTab || tab, page: pageRow.pageId || pageRow.key, quiet: true })
    navigate(href)
    onNavigate()
  }
  const chooseFolder = (node, { tab: t, page: p, quiet } = {}) => {
    if (!node || !node.canOpen) return
    const sc = scopeOfNode(node, tree)
    const changed = ctx0.cur !== node.id
    if (changed) {
      saveTreeScope(node.id)
      setTreeLevel(sc.level, sc.department)
      try { scopeCtl.changeLevel(sc.level, sc.department) } catch { /* the page's switcher reads the default on its next mount */ }
      setPrefs(d => pushRecent(d, node.id, tree.rootId))
    }
    setCtx0(c => selectNode(tree, c, node.id, { tab: t || c.tab, page: p }))
    if (!quiet) {
      const to = folderTarget(pathname, sc, { sharedPaths })
      if (to) { navigate(to); onNavigate() }
    }
  }
  const toggleOpen = (key) => patch(c => { const o = new Set(c.open); if (o.has(key)) o.delete(key); else o.add(key); return { open: o } })
  const onFolderClick = (r) => {
    if (r.can && !r.current) chooseFolder(r.node)
    else if (r.hasChildren && !full.q) toggleOpen(r.id)
    else if (r.hasChildren) patch(c => ({ open: new Set([...c.open, r.id]) }))
  }
  const moveNode = (id, delta) => {
    const n = get(tree, id)
    if (!n || !n.parentId) return
    const ids = visibleKids(tree, n.parentId, full)
    const next = moveIn(ids, id, delta)
    if (next === ids) return
    setPrefs(d => setNodeOrder(d, n.parentId, completeOrder(tree, n.parentId, full, next)))
    patch({ sortBy: 'custom' })
    uiSave({ ...saved.current, sortBy: 'custom' })
    say(`Moved ${n.name}. Sort is now Custom`)
    setTimeout(() => { const b = treeRef.current && treeRef.current.querySelector(`[data-row-id="${CSS.escape(id)}"]`); if (b) b.focus() }, 0)
  }
  const setSort = (v) => { patch({ sortBy: v }); saved.current = { ...saved.current, sortBy: v }; uiSave(saved.current) }
  const run = (a) => {
    setMenu(null)
    if (!a) return
    const n = a.nodeId ? get(tree, a.nodeId) : null
    if (a.type === 'go') {
      if (a.tab === null) { navigate(pageHref(a.to, scopeOfNode(n, tree))); chooseFolder(n, { quiet: true }); onNavigate(); return }
      goPage(n, { to: a.to, toWhenOff: undefined, pageId: a.pageKey }, a.tab)
    } else if (a.type === 'move') moveNode(a.nodeId, a.delta)
    else if (a.type === 'star') { const r = toggleStar(prefs, a.nodeId); if (r.message) say(r.message); else setPrefs(r.doc) }
    else if (a.type === 'hide') { setPrefs(d => setHidden(d, a.key, true)); say('Hidden. Use the eye button to bring it back') }
    else if (a.type === 'unhide') { setPrefs(d => setHidden(d, a.key, false)); say('Visible again') }
    else if (a.type === 'collapse') setCtx0(c => collapseOthers(tree, c, a.nodeId))
    else if (a.type === 'copy') {
      const sc = scopeOfNode(n, tree)
      const path = sc.level === 'workspace' ? wsPath(sc.workspace, (parseWsPath(pathname) || { tail: '/' }).tail) : pathname
      try { navigator.clipboard.writeText(`${window.location.origin}${path}`); say(`Link to ${n.name} copied`) } catch { say('Could not copy the link') }
    }
  }
  const openMenu = (title, items, x, y, trigger) => {
    if (!items.length) return
    lastTrigger.current = trigger || null
    setMenu({ title, items, x, y })
  }
  const bindMenu = (title, getItems) => ({
    onContextMenu: (e) => { e.preventDefault(); e.stopPropagation(); openMenu(title, getItems(), e.clientX, e.clientY, e.currentTarget) },
    onKeyDown: (e) => { if (opensMenu(e)) { e.preventDefault(); e.stopPropagation(); const r = e.currentTarget.getBoundingClientRect(); openMenu(title, getItems(), r.left + 24, r.bottom, e.currentTarget) } },
  })
  const hasAdmin = hasAdminTab(groups)

  // ---- drag and drop (and the keyboard) inside one parent ----
  const dnd = (info, apply) => ({
    draggable: true,
    onDragStart: (e) => { setDrag(info); e.dataTransfer.effectAllowed = 'move'; try { e.dataTransfer.setData('text/plain', info.id) } catch { /* ok */ } },
    onDragEnd: () => { setDrag(null); setDrop(null) },
    onDragOver: (e) => {
      if (!canDrop(drag, info)) return
      e.preventDefault(); e.dataTransfer.dropEffect = 'move'
      const after = dropAfter(e.clientY, e.currentTarget.getBoundingClientRect())
      if (!drop || drop.key !== info.key || drop.after !== after) setDrop({ key: info.key, after })
    },
    onDragLeave: () => setDrop(null),
    onDrop: (e) => {
      if (!canDrop(drag, info)) return
      e.preventDefault()
      const after = dropAfter(e.clientY, e.currentTarget.getBoundingClientRect())
      const d = drag
      setDrag(null); setDrop(null)
      apply(d, after)
    },
  })
  const dragClass = (info) => `${drag && drag.key === info.key ? ' dragging' : ''}${drag && !(drag.type === info.type && drag.parent === info.parent) ? ' dim' : ''}${drop && drop.key === info.key ? (drop.after ? ' drop-after' : ' drop-before') : ''}`

  // ---- keyboard in the tree ----
  const onTreeKey = (e) => {
    if (e.target.closest && e.target.closest('input,select')) return
    const all = [...treeRef.current.querySelectorAll('[data-row]')]
    const i = all.indexOf(document.activeElement)
    if (i < 0) return
    const el = all[i]
    const to = (j) => { e.preventDefault(); const t = all[Math.max(0, Math.min(all.length - 1, j))]; if (t) { setFocusKey(t.dataset.row); t.focus() } }
    if (e.altKey && (e.key === 'ArrowUp' || e.key === 'ArrowDown') && el.dataset.nodeId) { e.preventDefault(); moveNode(el.dataset.nodeId, e.key === 'ArrowUp' ? -1 : 1); return }
    if (e.key === 'ArrowDown') to(i + 1)
    else if (e.key === 'ArrowUp') to(i - 1)
    else if (e.key === 'Home') to(0)
    else if (e.key === 'End') to(all.length - 1)
    else if (e.key === 'ArrowRight') {
      if (el.dataset.exp === 'false') { e.preventDefault(); el.click() } else if (el.dataset.exp === 'true') to(i + 1)
    } else if (e.key === 'ArrowLeft') {
      if (el.dataset.exp === 'true') { e.preventDefault(); el.click() } else {
        const lvl = Number(el.dataset.level || 1)
        for (let j = i - 1; j >= 0; j--) if (Number(all[j].dataset.level || 1) < lvl) { to(j); return }
      }
    }
  }

  // ---- drawing ----
  const pageRowEl = (p, group) => {
    const info = { type: 'page', id: p.pageId, parent: `${group.groupId}@${group.nodeId}`, key: p.key }
    const n = get(tree, p.nodeId)
    const href = pageHref(navTarget(p, debugOn), scopeOfNode(n, tree))
    const cls = `mx-st-pg${p.current ? ' sel' : ''}${p.hidden ? ' hid' : ''}${dragClass(info)}`
    const dp = group.open ? dnd(info, (d, after) => {
      const keys = group.all.map(x => x.key)
      setPrefs(doc => setPageOrder(doc, group.hiddenKey.replace(/^g:/, 'g:'), reorder(keys, d.id, p.pageId, after)))
      say('Page order saved')
    }) : {}
    return (
      <li key={p.key} role="treeitem" aria-level={3} aria-selected={p.current} className={cls} {...dp} data-type="page" data-parent={info.parent}>
        <Link to={href} className="mx-st-row pg" data-row={p.key} data-level="3" tabIndex={focusKey === p.key || (!focusKey && p.current) ? 0 : -1} aria-current={p.current ? 'page' : undefined}
          title={p.title} onClick={(e) => { e.preventDefault(); goPage(n, p) }} onFocus={() => setFocusKey(p.key)}
          {...bindMenu(`${p.label} · ${n.name}`, () => pageMenu({ page: p, hidden }))}>
          <span className="mx-st-chev" />
          <span className="mx-st-nm">{p.label}</span>
          {p.sum && <span className="mx-st-ct" title="Sums everything inside this folder">Σ</span>}
          {p.id === 'incidents' && incidentBadge ? <span className="mx-badge bad">{incidentBadge}</span> : null}
          {p.hidden && <span className="mx-st-tag">hidden</span>}
        </Link>
      </li>
    )
  }
  const groupEl = (g) => {
    const gInfo = { type: 'group', id: g.groupId, parent: g.nodeId, key: g.key }
    return (
      <li key={g.key} role="treeitem" aria-level={2} aria-expanded={g.open} className={`mx-st-grp${g.hidden ? ' hid' : ''}`}>
        <button type="button" className="mx-st-row grp" data-row={g.key} data-level="2" data-exp={String(g.open)} tabIndex={focusKey === g.key ? 0 : -1} onFocus={() => setFocusKey(g.key)}
          onClick={() => toggleOpen(g.key)} title="Right-click for quick links" {...bindMenu(`${g.label} · ${get(tree, g.nodeId).name}`, () => groupMenu({ row: g, hidden }))} data-type="group" data-parent={gInfo.parent}>
          <span className={`mx-st-chev${g.open ? ' open' : ''}`}>{I.chev}</span>
          <span className="mx-st-nm">{g.label}</span>
          {g.hidden && <span className="mx-st-tag">hidden</span>}
          <span className="mx-st-plus" aria-hidden="true">{I.plus}</span>
        </button>
        {g.items.length > 0 && <ul role="group" className="mx-st-ul anim">{g.items.map(p => pageRowEl(p, g))}</ul>}
      </li>
    )
  }
  const nodeEl = (r) => {
    const n = r.node
    const level = r.depth + 1
    const info = { type: 'node', id: n.id, parent: n.parentId || '', key: `n:${n.id}` }
    const draggable = n.kind !== 'org' && r.can && n.parentId
    const dp = draggable ? dnd(info, (d, after) => {
      const ids = visibleKids(tree, n.parentId, full)
      setPrefs(doc => setNodeOrder(doc, n.parentId, completeOrder(tree, n.parentId, full, reorder(ids, d.id, n.id, after))))
      patch({ sortBy: 'custom' }); uiSave({ ...saved.current, sortBy: 'custom' })
      say('Order saved. Sort is now Custom')
    }) : {}
    const spend = n.kind === 'workspace'
      ? <span className="mx-st-bar" title={`${exactUsd(n.spend)} this month`}><i style={{ width: `${Math.max(4, Math.min(100, Math.round((n.spend / (maxSpend(tree) || 1)) * 100)))}%` }} /></span>
      : <span className="mx-st-ct" title={`${exactUsd(n.spend)} this month`}>{usd(n.spend)}</span>
    const label = `${n.name}, ${KIND_WORD[n.kind]}${n.issues ? `, ${n.issues} open issue${n.issues > 1 ? 's' : ''}` : ''}${r.hidden ? ', hidden' : ''}${r.can ? '' : ', no access'}`
    return (
      <li key={r.key} role="treeitem" aria-level={level} aria-expanded={r.hasChildren ? r.open : undefined} aria-selected={r.current} className="mx-st-item">
        <div className={`mx-st-rw${dragClass(info)}`} {...dp} data-type="node" data-parent={info.parent} onContextMenu={(e) => { e.preventDefault(); openMenu(menuTitle(tree, n.id), folderMenu({ tree, ctx: full, id: n.id, groups, hasAdmin }), e.clientX, e.clientY, e.currentTarget.querySelector('[data-row]')) }}>
          <button type="button" className={`mx-st-row node tone-${deptTone(tree, n)}${r.current ? ' cur' : ''}${r.hidden ? ' hid' : ''}${r.can ? '' : ' locked'}`} data-row={n.id} data-row-id={n.id} data-node-id={n.id} data-level={level}
            data-exp={r.hasChildren ? String(r.open) : undefined} aria-current={r.current && page === 'overview' && tab === 'ws' ? 'true' : undefined} aria-label={label}
            tabIndex={focusKey === n.id || (!focusKey && r.current) ? 0 : -1} onFocus={() => setFocusKey(n.id)} onClick={() => onFolderClick(r)}
            title={`${n.unnamed ? `${n.name} (${n.id}). ` : ''}${r.can ? 'Right-click for quick links' : 'You do not have access to open this'}`}
            onKeyDown={(e) => { if (opensMenu(e)) { e.preventDefault(); e.stopPropagation(); const b = e.currentTarget.getBoundingClientRect(); openMenu(menuTitle(tree, n.id), folderMenu({ tree, ctx: full, id: n.id, groups, hasAdmin }), b.left + 24, b.bottom, e.currentTarget) } }}>
            <span className={`mx-st-chev${r.open ? ' open' : ''}`}>{r.hasChildren ? I.chev : null}</span>
            <span className="mx-st-ic">{n.kind === 'org' ? I.org : n.kind === 'department' ? <span className="mx-st-av">{n.name.charAt(0).toUpperCase()}</span> : I.ws}</span>
            <span className="mx-st-nm">{mark(n.name, full.q)}</span>
            {n.kind !== 'workspace' && <small className="mx-st-cnt" title={`${n.wsCount} workspace${n.wsCount === 1 ? '' : 's'} inside`}>{n.wsCount}</small>}
            {n.issues > 0 && <span className="mx-st-dot" title={`${n.issues} open issue${n.issues > 1 ? 's' : ''} here or inside`} />}
            {r.can && <span className="mx-st-plus hov" aria-hidden="true">{I.plus}</span>}
            {r.can ? spend : null}
            {r.hidden && <span className="mx-st-tag">hidden</span>}
          </button>
          {n.kind !== 'org' && r.can && (
            <button type="button" className={`mx-st-star${r.starred ? ' on' : ''}`} aria-pressed={r.starred} aria-label={`${r.starred ? 'Unstar' : 'Star'} ${n.name}`} tabIndex={-1}
              onClick={() => run({ type: 'star', nodeId: n.id })}>{r.starred ? I.starOn : I.star}</button>
          )}
        </div>
        {r.children.length > 0 && <ul role="group" className="mx-st-ul anim">{r.children.map(childEl)}</ul>}
      </li>
    )
  }
  const textRow = (key, label, onClick, cls = 'more', lvl = 2) => (
    <li key={key} role="none"><button type="button" role="treeitem" className={`mx-st-more ${cls}`} data-row={key} data-level={lvl} aria-level={lvl} tabIndex={focusKey === key ? 0 : -1} onFocus={() => setFocusKey(key)} onClick={onClick}>{label}</button></li>
  )
  const childEl = (c) => {
    if (c.type === 'node') return nodeEl(c)
    if (c.type === 'group') return groupEl(c)
    if (c.type === 'more-groups') return textRow(c.key, c.label, () => toggleOpen(c.key))
    if (c.type === 'others') return textRow(c.key, c.label, () => toggleOpen(c.key))
    if (c.type === 'more') return textRow(c.key, c.label, () => { if (!c.search) patch(s => ({ shown: { ...s.shown, [c.nodeId]: (s.shown[c.nodeId] || PAGE) + PAGE } })) })
    if (c.type === 'kids') {
      return (
        <li key={c.key} role="treeitem" aria-level={2} aria-expanded={c.open} className="mx-st-kids">
          <button type="button" className="mx-st-row kidsf" data-row={c.key} data-level="2" data-exp={String(c.open)} tabIndex={focusKey === c.key ? 0 : -1} onFocus={() => setFocusKey(c.key)} onClick={() => toggleOpen(c.key)}>
            <span className={`mx-st-chev${c.open ? ' open' : ''}`}>{I.chev}</span><span className="mx-st-ic">{I.people}</span><span className="mx-st-nm">{c.label}</span>
          </button>
          {c.open && c.children.length > 0 && <ul role="group" className="mx-st-ul anim">{c.children.map(childEl)}</ul>}
        </li>
      )
    }
    return null
  }
  const hn = prefs.hidden.length
  const depts = departmentsOf(tree).filter(d => !hiddenVia(tree, hidden, d.id))
  const activeChips = []
  if (full.showF !== 'all') activeChips.push([SHOWS.find(s => s[0] === full.showF)[1] + (full.showF === 'spend' ? ` $${full.spendMin}+` : ''), () => patch({ showF: 'all' })])
  if (full.deptF !== 'all' && get(tree, full.deptF)) activeChips.push([get(tree, full.deptF).name, () => patch({ deptF: 'all' })])
  if (full.sortBy !== 'name') activeChips.push([`Sort: ${SORTS.find(s => s[0] === full.sortBy)[1].toLowerCase()}`, () => setSort('name')])
  const chipRow = (label, ids, star) => {
    const list = chipNodes(tree, ids, full)
    if (!list.length) return null
    return (
      <div className="mx-st-chiprow" role="group" aria-label={label}>
        <span className="mx-st-clab">{label}</span>
        {list.map(n => <button key={n.id} type="button" className={`mx-st-chip${ctx0.cur === n.id ? ' on' : ''}`} onClick={() => chooseFolder(n)}>{star && <span className="mx-st-chipstar">{I.starOn}</span>}{n.name}</button>)}
      </div>
    )
  }
  const recentIds = recentChips(prefs, tree.rootId)

  return (
    <div className="mx-st" data-testid="scope-sidebar" onKeyDown={(e) => { if (e.key === 'Escape' && fopen) { setFopen(false) } }}>
      <div className="mx-st-tabs" role="tablist" aria-label="Menu">
        {sidebarTabs(area, adminHere).map(([k, t]) => (
          <button key={k} type="button" role="tab" aria-selected={tab === k} className={tab === k ? 'on' : ''} data-testid={`scope-tab-${k}`}
            onClick={() => patch(c => ({ tab: k, open: new Set([...c.open, c.cur]) }))}>{t}</button>
        ))}
      </div>
      {area === 'account' && backTo && <Link to={backTo} data-testid="scope-back-to-workspace" className="mx-st-back">&larr; Back to Workspace</Link>}
      {area !== 'account' && adminTo && <Link to={adminTo} data-testid="scope-go-to-admin" className="mx-st-back">Go to Config &rarr;</Link>}
      <div className="mx-st-fwrap">
        <div className="mx-st-sbar">
          <input ref={searchRef} className="mx-st-search" type="search" value={q} onChange={e => setQ(e.target.value)} placeholder="Find a workspace  ( / )" aria-label="Find a workspace" autoComplete="off" data-testid="scope-search" />
          <button type="button" className="mx-st-fbtn" aria-haspopup="true" aria-expanded={fopen} aria-controls="mx-st-fpop" aria-label="Sort and filter" onClick={() => setFopen(o => !o)}>
            {I.filter}{activeChips.length > 0 && <span className="mx-st-badge">{activeChips.length}</span>}
          </button>
          {(hn > 0 || ctx0.showHidden) && (
            <button type="button" className="mx-st-fbtn" aria-pressed={ctx0.showHidden} aria-label={ctx0.showHidden ? 'Hide the hidden items again' : `Show hidden items (${hn})`} title={ctx0.showHidden ? 'Hide the hidden items again' : `Show hidden items (${hn})`}
              onClick={() => patch(c => ({ showHidden: !c.showHidden }))} data-testid="scope-eye">
              {ctx0.showHidden ? I.eyeOff : I.eye}{hn > 0 && <span className="mx-st-badge">{hn}</span>}
            </button>
          )}
        </div>
        {fopen && (
          <div id="mx-st-fpop" className="mx-st-fpop" role="group" aria-label="Sort and filter">
            <div className="mx-st-frow"><span className="mx-st-fl" id="mx-st-sort">Sort</span>
              <div className="mx-st-seg" role="group" aria-labelledby="mx-st-sort">{SORTS.map(([v, t]) => <button key={v} type="button" aria-pressed={full.sortBy === v} className={full.sortBy === v ? 'on' : ''} onClick={() => setSort(v)}>{t}</button>)}</div></div>
            <div className="mx-st-frow"><span className="mx-st-fl" id="mx-st-show">Show</span>
              <div className="mx-st-seg wrap" role="group" aria-labelledby="mx-st-show">{SHOWS.map(([v, t]) => <button key={v} type="button" aria-pressed={full.showF === v} className={full.showF === v ? 'on' : ''} onClick={() => patch({ showF: v })}>{t}</button>)}</div>
              {full.showF === 'spend' && (
                <label className="mx-st-inl">Spend at least
                  <select value={full.spendMin} onChange={e => { const v = Number(e.target.value); patch({ spendMin: v }); saved.current = { ...saved.current, spendMin: v }; uiSave(saved.current) }}>
                    {SPEND_STEPS.map(s => <option key={s} value={s}>${s}</option>)}
                  </select></label>
              )}</div>
            <div className="mx-st-frow"><label className="mx-st-fl" htmlFor="mx-st-dept">In</label>
              <select id="mx-st-dept" value={full.deptF} onChange={e => patch({ deptF: e.target.value })}><option value="all">All departments</option>{depts.map(d => <option key={d.id} value={d.id}>{d.name}</option>)}</select></div>
            <div className="mx-st-flinks">
              <button type="button" className="mx-st-flink" onClick={() => { patch({ showF: 'all', deptF: 'all' }); setSort('name') }}>Clear all</button>
              {hn > 0 && <button type="button" className="mx-st-flink" onClick={() => { setPrefs(unhideAll(prefs)); patch({ showHidden: false }); say('Everything is visible again') }}>Unhide all ({hn})</button>}
            </div>
          </div>
        )}
      </div>
      {activeChips.length > 0 && <div className="mx-st-active">{activeChips.map(([t, clear]) => <button key={t} type="button" className="mx-st-fchip" aria-label={`Remove ${t}`} onClick={clear}>{t} <span aria-hidden="true">×</span></button>)}</div>}
      <div className="mx-st-count" aria-live="polite">{countLine(tree, full)}</div>
      {chipRow(`Starred (${prefs.stars.length}/8)`, prefs.stars, true)}
      {chipRow('Recent', recentIds, false)}
      <div className="mx-st-msg" role="status" aria-live="polite">{msg}</div>
      <ul ref={treeRef} className="mx-st-tree" role="tree" aria-label="Organization" onKeyDown={onTreeKey} data-testid="scope-tree">
        {nodeEl(rows)}
      </ul>
      {!rows.children.length && !rows.hasChildren && forced(full) && <p className="mx-st-empty">Nothing matches the search and filters. Clear them to see everything.</p>}
      {menu && <ScopeMenu menu={menu} onRun={run} onClose={() => { setMenu(null); const t = lastTrigger.current; if (t && t.focus) t.focus() }} />}
    </div>
  )
}

let spendCache = { tree: null, max: 0 }
function maxSpend(tree) {
  if (spendCache.tree !== tree) spendCache = { tree, max: Math.max(0, ...Object.values(tree.byId).filter(n => n.kind === 'workspace').map(n => n.spend)) }
  return spendCache.max
}

// One flat menu: role=menu / menuitem, arrows move, Enter runs, Escape closes, a click outside closes. Opened by right-click or Shift+F10.
function ScopeMenu({ menu, onRun, onClose }) {
  const box = useRef(null)
  const [idx, setIdx] = useState(() => Math.max(0, firstLive(menu.items)))
  useEffect(() => {
    const away = (e) => { if (box.current && !box.current.contains(e.target)) onClose() }
    const scroll = () => onClose()
    document.addEventListener('mousedown', away); document.addEventListener('scroll', scroll, true)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('scroll', scroll, true) }
  }, [onClose])
  useEffect(() => { const b = box.current && box.current.querySelectorAll('[role="menuitem"]')[idx]; if (b && b.focus) b.focus() }, [idx])
  const x = Math.max(4, Math.min(menu.x, (typeof window !== 'undefined' ? window.innerWidth : 1000) - 240))
  const y = Math.max(4, Math.min(menu.y, (typeof window !== 'undefined' ? window.innerHeight : 800) - 380))
  return (
    <div ref={box} className="mx-st-menu" role="menu" aria-label={menu.title} style={{ left: x, top: y }} data-testid="scope-menu"
      onKeyDown={(e) => { const r = menuKey(e.key, idx, menu.items); if (r.close) { e.preventDefault(); onClose() } else if (r.index !== idx || ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) { e.preventDefault(); setIdx(r.index) } }}>
      <div className="mx-st-mh" role="presentation">{menu.title}</div>
      {menu.items.map((it, i) => {
        if (it.sep) return <div key={it.id} className="mx-st-ms" role="separator" />
        return (
          <button key={it.id} type="button" role="menuitem" className="mx-st-mi" disabled={!!it.disabled} aria-disabled={it.disabled ? 'true' : undefined} tabIndex={i === idx ? 0 : -1}
            onClick={() => onRun(it.action)}><span>{it.label}</span>{it.hint ? <small>{it.hint}</small> : null}</button>
        )
      })}
    </div>
  )
}
