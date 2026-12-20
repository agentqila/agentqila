// The scope tree sidebar of the CLASSIC shell (spec 2026-11-25-scope-tree-sidebar.md, slice S3): the same tree, scope selection, compact pages,
// stars, recents, search, focus-the-branch and paging as the modern shell, in the Classic look (Tailwind utilities, the dark sidebar). The model is
// the modern one's pure modules (ds/scopeTree, folderPages, treeScope, scopeStart, scopePrefsOps); nothing is forked. Classic leaves out drag and
// drop, hide / unhide, custom order and the right-click menu (the modern interface has them): it never hides or reorders anything, so no page
// can vanish here, and it keeps whatever the person saved there untouched. When there is no tree (loading, failed, a plain install) it renders
// `fallback`, today's flat menu, with no wrapper.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { setScopeSidebarActive, useRequestedScope } from '../ds/scopeSidebarActive'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { scope as scopeCtl } from '../api'
import { useStore } from '../store'
import { parseWsPath } from '../shell'
import { setTreeLevel } from '../ds/viewLevel'
import { navTarget } from '../ds/sidebarNav'
import { debugOnFrom } from '../ds/debugSetup'
import { buildRows, chipNodes, countLine, defaultCtx, forced, get, under, selectNode, KIND_WORD, PAGE } from '../ds/scopeTree'
import { currentPageKey, groupRowsOf, hasAdminTab, pagesForFolder } from '../ds/folderPages'
import { pushRecent, recentChips, toggleStar } from '../ds/scopePrefsOps'
import { compactUsd, exactUsd } from '../ds/spendFormat'
import { folderTarget, pageHref, saveTreeScope, scopeOfNode } from '../ds/treeScope'
import { sidebarTab, sidebarTabs, startCtx } from '../ds/scopeStart'
import { useScopeTree } from '../shell-modern/useScopeTree'
import { useNavGroups } from '../shell-modern/useNavGroups'

export const CLASSIC_HELP = 'Drag and drop, hiding, custom order and the right-click menu are in the modern interface.'
const NO_ORG_VIEW = 'Organization-wide view: ask an admin'

const usd = compactUsd
const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-cyan-400'
const ROW = `flex w-full items-center gap-2 pr-3 py-1.5 text-left text-[13px] transition-all ${FOCUS}`
const IDLE = 'text-gray-500 hover:text-gray-300 hover:bg-white/5'
const ON = 'bg-cyan-500/10 text-cyan-400 font-semibold'
const indent = (level) => ({ paddingLeft: `${8 + (level - 1) * 12}px` })
const mark = (name, q) => {
  if (!q) return name
  const i = name.toLowerCase().indexOf(q.toLowerCase())
  return i < 0 ? name : <>{name.slice(0, i)}<mark className="bg-cyan-500/30 text-inherit rounded-sm">{name.slice(i, i + q.length)}</mark>{name.slice(i + q.length)}</>
}

/** The Classic sidebar body of the workspace pages and the Account console (AppShell). Props: AppShell's `area`, `areas`, `nav`, and the
 *  top bar's workspace; `fallback` is the flat menu it drew before. */
export default function ClassicScopeSidebar({ area, areas, nav, workspace, fallback, incidentBadge }) {
  const data = useScopeTree()
  const { groups } = useNavGroups({ legacy: false, area, areas, nav, workspace })
  const sources = useStore(s => s.sources)
  const location = useLocation()
  const sharedPaths = !!parseWsPath(location.pathname) || !!((areas || []).find(a => a.id === 'workspace') && parseWsPath(((areas || []).find(a => a.id === 'workspace')).to))
  return <ClassicScopeSidebarView {...data} area={area} groups={groups} pathname={location.pathname} debugOn={debugOnFrom(sources) === true} incidentBadge={incidentBadge} sharedPaths={sharedPaths} fallback={fallback} backTo={((areas || []).find(a => a.id === 'workspace') || {}).to} adminTo={((areas || []).find(a => a.id === 'account') || {}).to} />
}

// The drawing, given its data (a server render can pass a loaded tree).
export function ClassicScopeSidebarView({ area, groups, pathname, debugOn, incidentBadge, sharedPaths, fallback, backTo, adminTo, status, tree, prefs, setPrefs, search }) {
  const navigate = useNavigate()
  const [ctx0, setCtx0] = useState(() => (tree ? startCtx(tree, defaultCtx(), pathname, groups, undefined, area) : defaultCtx()))
  const [q, setQ] = useState('')
  const [msg, setMsg] = useState('')
  const [focusKey, setFocusKey] = useState('')
  const treeRef = useRef(null)
  const searchRef = useRef(null)
  const started = useRef(!!tree)
  const stars = useMemo(() => new Set(prefs.stars), [prefs.stars])
  // Classic never hides or reorders: hidden, custom order and page order stay empty here (the saved ones are left alone)
  const ctx = useMemo(() => ({ ...ctx0, q: q.trim(), stars }), [ctx0, q, stars])
  const patch = useCallback((p) => setCtx0(c => ({ ...c, ...(typeof p === 'function' ? p(c) : p) })), [])

  useEffect(() => {
    if (!tree || started.current) return
    started.current = true
    setCtx0(c => startCtx(tree, c, pathname, groups, undefined, area))
  }, [tree, pathname, groups]) // eslint-disable-line react-hooks/exhaustive-deps
  // The top Workspace / Admin strip changes the area; the tree's own Workspace / Admin tab follows it, so pressing Admin shows the Admin
  // pages (organization level) instead of leaving the workspace list in place. Runs when the area changes (and once the tree is ready).
  const lastArea = useRef(null)
  useEffect(() => {
    if (!tree || !area || lastArea.current === area) return
    const first = lastArea.current === null
    lastArea.current = area
    if (area === 'account') {
      const root = get(tree, tree.rootId)
      setCtx0(c => (root && root.canOpen ? selectNode(tree, c, root.id, { tab: 'admin' }) : { ...c, tab: 'admin' }))
    } else if (!first) {
      setCtx0(c => ({ ...c, tab: 'ws' }))
    }
  }, [tree, area])
  // another workspace chosen elsewhere (the top bar, a link): the tree follows unless that workspace is inside the folder already
  const urlWs = (parseWsPath(pathname) || {}).ws || ''
  useEffect(() => {
    if (!tree || !started.current || !urlWs) return
    const n = get(tree, urlWs)
    if (n && n.canOpen && ctx0.cur && !under(tree, urlWs, ctx0.cur)) {
      setCtx0(c => selectNode(tree, c, urlWs))
      saveTreeScope(urlWs)
    }
  }, [tree, urlWs]) // eslint-disable-line react-hooks/exhaustive-deps
  // a search the loaded part does not answer asks the server (it knows every node)
  useEffect(() => {
    const s = q.trim()
    if (!s || !tree || !search) return undefined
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
  const hasAdmin = hasAdminTab(groups, cur && cur.kind)   // only at a folder where the person has Admin rows
  const tab = sidebarTab(area, hasAdmin)
  const page = cur ? currentPageKey(pagesForFolder(groups, tab, cur.kind), pathname) : ''
  const full = useMemo(() => ({ ...ctx, tab, page }), [ctx, tab, page])
  const rows = useMemo(() => (tree && status === 'ready' ? buildRows(tree, full, { pagesFor: (n) => pagesForFolder(groups, tab, n.kind), groupRowsOf }) : null), [tree, status, full, groups, tab])
  const maxSpend = useMemo(() => (tree ? Math.max(0, ...Object.values(tree.byId).filter(n => n.kind === 'workspace').map(n => n.spend)) : 0), [tree])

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

  if (status !== 'ready' || !tree || !rows || !cur) return fallback || null

  const chooseFolder = (node, { tab: t, page: p, quiet } = {}) => {
    if (!node || !node.canOpen) return
    const sc = scopeOfNode(node, tree)
    if (ctx0.cur !== node.id) {
      saveTreeScope(node.id)
      setTreeLevel(sc.level, sc.department)
      try { scopeCtl.changeLevel(sc.level, sc.department) } catch { /* the page's switcher reads the default on its next mount */ }
      setPrefs(d => pushRecent(d, node.id, tree.rootId))
    }
    setCtx0(c => selectNode(tree, c, node.id, { tab: t || c.tab, page: p }))
    if (!quiet) { const to = folderTarget(pathname, sc, { sharedPaths }); if (to) navigate(to) }
  }
  const goPage = (node, p) => {
    if (!p.to) return
    chooseFolder(node, { tab, page: p.pageId, quiet: true })
    navigate(pageHref(navTarget(p, debugOn), scopeOfNode(node, tree)))
  }
  const toggleOpen = (key) => patch(c => { const o = new Set(c.open); if (o.has(key)) o.delete(key); else o.add(key); return { open: o } })
  const onFolderClick = (r) => {
    if (r.can && !r.current) chooseFolder(r.node)
    else if (r.hasChildren && !full.q) toggleOpen(r.id)
    else if (r.hasChildren) patch(c => ({ open: new Set([...c.open, r.id]) }))
  }
  const star = (id) => { const r = toggleStar(prefs, id); if (r.message) setMsg(r.message); else { setMsg(''); setPrefs(r.doc) } }

  // arrow keys inside the tree (WAI-ARIA tree): Up/Down/Home/End move, Right opens or enters, Left closes or goes to the parent
  const onTreeKey = (e) => {
    if (e.target.closest && e.target.closest('input,select')) return
    const all = [...treeRef.current.querySelectorAll('[data-row]')]
    const i = all.indexOf(document.activeElement)
    if (i < 0) return
    const el = all[i]
    const to = (j) => { e.preventDefault(); const t = all[Math.max(0, Math.min(all.length - 1, j))]; if (t) { setFocusKey(t.dataset.row); t.focus() } }
    if (e.key === 'ArrowDown') to(i + 1)
    else if (e.key === 'ArrowUp') to(i - 1)
    else if (e.key === 'Home') to(0)
    else if (e.key === 'End') to(all.length - 1)
    else if (e.key === 'ArrowRight') { if (el.dataset.exp === 'false') { e.preventDefault(); el.click() } else if (el.dataset.exp === 'true') to(i + 1) }
    else if (e.key === 'ArrowLeft') {
      if (el.dataset.exp === 'true') { e.preventDefault(); el.click() } else {
        const lvl = Number(el.dataset.level || 1)
        for (let j = i - 1; j >= 0; j--) if (Number(all[j].dataset.level || 1) < lvl) { to(j); return }
      }
    }
  }
  const tabIdx = (key, isCur) => (focusKey === key || (!focusKey && isCur) ? 0 : -1)

  const pageEl = (p) => {
    const n = get(tree, p.nodeId)
    const lead = <span className="w-6 h-6 shrink-0 rounded flex items-center justify-center bg-white/5 cc-text-meta font-mono" aria-hidden="true">{String(p.icon || '').slice(0, 2).toUpperCase() || '·'}</span>
    if (p.disabled) {
      return (
        <li key={p.key} role="treeitem" aria-level={3} aria-selected={false} aria-disabled="true">
          <span className={`${ROW} text-gray-700 cursor-not-allowed`} style={indent(3)} title={NO_ORG_VIEW} data-row={p.key} data-level="3" role="link" aria-disabled="true" tabIndex={tabIdx(p.key, false)} onFocus={() => setFocusKey(p.key)}>
            {lead}<span className="font-medium">{p.label}</span><span className="sr-only">{NO_ORG_VIEW}</span>
          </span>
        </li>
      )
    }
    return (
      <li key={p.key} role="treeitem" aria-level={3} aria-selected={p.current}>
        <Link to={pageHref(navTarget(p, debugOn), scopeOfNode(n, tree))} className={`${ROW} ${p.current ? `${ON} border-r-2 border-cyan-400` : IDLE}`} style={indent(3)} title={p.title}
          data-row={p.key} data-level="3" tabIndex={tabIdx(p.key, p.current)} aria-current={p.current ? 'page' : undefined} onFocus={() => setFocusKey(p.key)}
          onClick={(e) => { e.preventDefault(); goPage(n, p) }}>
          {lead}<span className="font-medium">{p.label}</span>
          {p.sum && <span className="cc-text-meta text-gray-600" title="Sums everything inside this folder">Σ</span>}
          {p.pageId === 'incidents' && incidentBadge ? <span className="ml-auto px-1.5 py-0.5 rounded border border-red-400/40 cc-text-meta font-mono text-red-300" title="Unresolved incidents (the detector is on)">{incidentBadge}</span> : null}
        </Link>
      </li>
    )
  }
  const groupEl = (g) => (
    <li key={g.key} role="treeitem" aria-level={2} aria-expanded={g.open}>
      <button type="button" className={`${ROW} cc-text-label font-bold uppercase tracking-[0.12em] text-gray-500 hover:text-gray-300`} style={indent(2)} data-row={g.key} data-level="2" data-exp={String(g.open)}
        tabIndex={tabIdx(g.key, false)} onFocus={() => setFocusKey(g.key)} onClick={() => toggleOpen(g.key)}>
        <span aria-hidden="true" className="w-3 cc-text-meta">{g.open ? '▾' : '▸'}</span><span>{g.label}</span>
      </button>
      {g.items.length > 0 && <ul role="group">{g.items.map(pageEl)}</ul>}
    </li>
  )
  const textRow = (key, label, onClick, lvl = 2) => (
    <li key={key} role="none"><button type="button" role="treeitem" aria-level={lvl} className={`${ROW} text-[12px] text-gray-500 hover:text-cyan-400`} style={indent(lvl)} data-row={key} data-level={lvl}
      tabIndex={tabIdx(key, false)} onFocus={() => setFocusKey(key)} onClick={onClick}>{label}</button></li>
  )
  const childEl = (c) => {
    if (c.type === 'node') return nodeEl(c)
    if (c.type === 'group') return groupEl(c)
    if (c.type === 'more-groups' || c.type === 'others') return textRow(c.key, c.label, () => toggleOpen(c.key))
    if (c.type === 'more') return textRow(c.key, c.label, () => { if (!c.search) patch(s => ({ shown: { ...s.shown, [c.nodeId]: (s.shown[c.nodeId] || PAGE) + PAGE } })) })
    if (c.type === 'kids') {
      return (
        <li key={c.key} role="treeitem" aria-level={2} aria-expanded={c.open}>
          <button type="button" className={`${ROW} text-[12px] text-gray-500 hover:text-gray-300`} style={indent(2)} data-row={c.key} data-level="2" data-exp={String(c.open)}
            tabIndex={tabIdx(c.key, false)} onFocus={() => setFocusKey(c.key)} onClick={() => toggleOpen(c.key)}>
            <span aria-hidden="true" className="w-3 cc-text-meta">{c.open ? '▾' : '▸'}</span><span>{c.label}</span>
          </button>
          {c.open && c.children.length > 0 && <ul role="group">{c.children.map(childEl)}</ul>}
        </li>
      )
    }
    return null
  }
  const nodeEl = (r) => {
    const n = r.node
    const level = r.depth + 1
    const label = `${n.name}, ${KIND_WORD[n.kind]}${n.issues ? `, ${n.issues} open issue${n.issues > 1 ? 's' : ''}` : ''}${r.can ? '' : ', no access'}`
    return (
      <li key={r.key} role="treeitem" aria-level={level} aria-expanded={r.hasChildren ? r.open : undefined} aria-selected={r.current}>
        <div className="flex items-center">
          <button type="button" className={`${ROW} min-w-0 flex-1 ${r.current ? ON : IDLE}${r.can ? '' : ' opacity-60 cursor-not-allowed'}`} style={indent(level)} data-row={n.id} data-level={level}
            data-exp={r.hasChildren ? String(r.open) : undefined} aria-label={label} tabIndex={tabIdx(n.id, r.current)} onFocus={() => setFocusKey(n.id)} onClick={() => onFolderClick(r)}
            title={n.unnamed || !r.can ? `${n.unnamed ? `${n.name} (${n.id}). ` : ''}${r.can ? '' : 'You do not have access to open this'}` : undefined}>
            <span aria-hidden="true" className="w-3 shrink-0 cc-text-meta">{r.hasChildren ? (r.open ? '▾' : '▸') : ''}</span>
            <span className="truncate">{mark(n.name, full.q)}</span>
            {n.kind !== 'workspace' && <small className="cc-text-meta font-mono text-gray-600">{n.wsCount}</small>}
            {n.issues > 0 && <span className="ml-1 w-2 h-2 shrink-0 rounded-full bg-red-500" title={`${n.issues} open issue${n.issues > 1 ? 's' : ''} here or inside`} data-testid="issue-dot" />}
            {r.can && (n.kind === 'workspace'
              ? <span className="ml-auto w-8 h-1 shrink-0 rounded-full bg-white/10 overflow-hidden" title={`${exactUsd(n.spend)} this month`}><i className="block h-full bg-cyan-500/70" style={{ width: `${Math.max(4, Math.min(100, Math.round((n.spend / (maxSpend || 1)) * 100)))}%` }} /></span>
              : <span className="ml-auto shrink-0 cc-text-meta font-mono text-gray-600" title={`${exactUsd(n.spend)} this month`}>{usd(n.spend)}</span>)}
          </button>
          {n.kind !== 'org' && r.can && (
            <button type="button" className={`shrink-0 px-2 py-1.5 text-[13px] ${r.starred ? 'text-amber-300' : 'text-gray-700 hover:text-gray-400'} ${FOCUS}`} aria-pressed={r.starred} aria-label={`${r.starred ? 'Unstar' : 'Star'} ${n.name}`}
              onClick={() => star(n.id)}><span aria-hidden="true">{r.starred ? '★' : '☆'}</span></button>
          )}
        </div>
        {r.children.length > 0 && <ul role="group">{r.children.map(childEl)}</ul>}
      </li>
    )
  }
  const chipRow = (label, ids, starred) => {
    const list = chipNodes(tree, ids, full)
    if (!list.length) return null
    return (
      <div className="px-3 py-1 flex flex-wrap items-center gap-1" role="group" aria-label={label}>
        <span className="w-full cc-text-label font-bold uppercase tracking-[0.12em] text-gray-600">{label}</span>
        {list.map(n => (
          <button key={n.id} type="button" onClick={() => chooseFolder(n)} aria-pressed={ctx0.cur === n.id}
            className={`px-2 py-0.5 rounded-full border cc-text-meta ${FOCUS} ${ctx0.cur === n.id ? 'border-cyan-400/60 text-cyan-400 bg-cyan-500/10' : 'border-white/10 text-gray-400 hover:text-gray-200'}`}>
            {starred && <span aria-hidden="true" className="text-amber-300 mr-1">★</span>}{n.name}
          </button>
        ))}
      </div>
    )
  }

  return (
    <div data-testid="classic-scope" title={CLASSIC_HELP}>
      <p id="classic-scope-help" className="sr-only">{CLASSIC_HELP}</p>
      <div className="flex border-b border-white/5" role="tablist" aria-label="Menu">
        {sidebarTabs(area, hasAdmin).map(([k, t]) => (
          <button key={k} type="button" role="tab" aria-selected={tab === k} data-testid={`classic-tab-${k}`}
            className={`flex-1 py-2 cc-text-meta font-mono ${FOCUS} ${tab === k ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}
            onClick={() => patch(c => ({ tab: k, open: new Set([...c.open, c.cur]) }))}>{t}</button>
        ))}
      </div>
      {area === 'account' && backTo && <Link to={backTo} data-testid="classic-back-to-workspace" className="block px-3 pt-2 cc-text-meta font-mono text-gray-400 hover:text-cyan-400 ">&larr; Back to Workspace</Link>}
      {area !== 'account' && adminTo && <Link to={adminTo} data-testid="classic-go-to-admin" className="block px-3 pt-2 cc-text-meta font-mono text-gray-400 hover:text-cyan-400 ">Go to Config &rarr;</Link>}
      <div className="px-3 pt-2">
        <input ref={searchRef} type="search" value={q} onChange={e => setQ(e.target.value)} placeholder="Find a workspace  ( / )" aria-label="Find a workspace" autoComplete="off" data-testid="classic-search"
          className={`w-full rounded bg-white/5 border border-white/10 px-2 py-1 text-[12px] text-gray-300 placeholder-gray-600 ${FOCUS}`} />
        <div className="py-1 cc-text-meta font-mono text-gray-600" aria-live="polite">{countLine(tree, full)}</div>
      </div>
      {chipRow(`Starred (${prefs.stars.length}/8)`, prefs.stars, true)}
      {chipRow('Recent', recentChips(prefs, tree.rootId), false)}
      <div className="px-3 cc-text-meta text-amber-300" role="status" aria-live="polite">{msg}</div>
      <ul ref={treeRef} role="tree" aria-label="Organization" aria-describedby="classic-scope-help" onKeyDown={onTreeKey} data-testid="classic-tree" className="py-1">
        {nodeEl(rows)}
      </ul>
      {!rows.children.length && !rows.hasChildren && forced(full) && <p className="px-3 py-2 text-[12px] text-gray-600">Nothing matches the search. Clear it to see everything.</p>}
    </div>
  )
}
