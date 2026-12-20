import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { orgTreeApi } from '../../workspaceApi'
import PageFrame from '../../components/ds/PageFrame'
import { usePolling } from '../../components/ds/usePolling'
import { isScopeChange } from '../../api'
import { saveLevel, forgetLevel } from '../../ds/viewLevel'
import TreeView from '../../components/ds/TreeView'
import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import { Skeleton, StatusDots } from '../../components/ds/OrgTreePanels'
import { AddMenu, KindIcon, RowFigures } from '../../components/ds/OrgTreeNavParts'
import { expandAllIds, loadExpanded, needsChildren, saveExpanded, setupLeafTarget, stepOf, withStep } from '../../ds/orgTreeNav'
import { requestScope, useScopeSidebarActive } from '../../ds/scopeSidebarActive'
import OrgTreeIntro from '../../components/ds/OrgTreeIntro'
import OrgTreeTabPanel from '../../components/ds/OrgTreeTabPanel'
import { OrgNameEditor } from '../../components/ds/OrgTreeLeaf'
import {
  FALLBACK_NOTE, KIND_LABEL, SHIPPED_TABS, clearLooking, emptyState, expandFor, forget, levelWrites, loadLooking, lookingAt, mergeNodes,
  pickTab, readUrl, rowsOf, saveLooking, writeUrl,
} from '../../ds/orgTree'

// The Organization page: the shape of the organization as a tree, and for the node you pick, its settings and where each comes
// from. The server (Rust cc-policy org_tree) decides what you see and may change; this page draws it. One endpoint serves the
// tree, a page of children, a search, the selection and every tab (GET /api/account/org-tree).

const SEARCH_DELAY_MS = 250
const REFRESH_MS = 15000  // a new agent shows up by itself: the visible tree re-reads this often
const PAGE_ID = 'organization-tree'

export default function OrganizationTree() {
  const location = useLocation()
  const navigate = useNavigate()
  const url = readUrl(location.search)
  const [state, setState] = useState(emptyState())
  const [expanded, setExpanded] = useState(() => loadExpanded())
  const [loadingKids, setLoadingKids] = useState(new Set())
  const [sel, setSel] = useState(null)
  const [tabs, setTabs] = useState([])
  const [viewer, setViewer] = useState(null)
  const [notes, setNotes] = useState([])
  const [status, setStatus] = useState('loading') // loading | ready | error | denied
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [query, setQuery] = useState('')
  const [found, setFound] = useState(null) // {state, expanded, matches}
  const [announce, setAnnounce] = useState('')
  const [looking, setLooking] = useState(loadLooking())
  const [drawer, setDrawer] = useState(false)
  const [ver, setVer] = useState(0)
  const alive = useRef(true)
  // the scope tree sidebar already shows the tree: this page then drops its own copy (it stays when the sidebar is the flat menu)
  const sidebar = useScopeSidebarActive()
  const sidebarRef = useRef(false)
  sidebarRef.current = sidebar
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])

  const tab = pickTab(tabs, url.tab)

  const apply = useCallback((resp, { reset }) => {
    if (reset) requested.current.clear()
    setState(s => mergeNodes(reset ? emptyState() : s, resp.nodes, resp.pages))
    setExpanded(e => new Set([...e, ...expandFor(resp)]))
    if (resp.selected) { setSel(resp.selected); setAnnounce(resp.selected.announce || '') }
    if (resp.tabs) setTabs(resp.tabs.filter(t => SHIPPED_TABS.includes(t.key)))
    setViewer(resp.viewer || null)
    setNotes(resp.notes || [])
  }, [])

  const select = useCallback(async (id, { reset = false, keepTab = false, tab: tabTo, step: stepTo } = {}) => {
    try {
      const resp = await orgTreeApi.read({ select: id })
      if (!alive.current) return
      apply(resp, { reset })
      setStatus('ready'); setNote('')
      const next = withStep(writeUrl(location.search, { node: resp.selected.id, tab: tabTo !== undefined ? tabTo : keepTab ? url.tab : '' }), stepTo !== undefined ? stepTo : keepTab ? stepOf(location.search) : '')
      if (next !== location.search) navigate({ pathname: location.pathname, search: next }, { replace: true })
      // the tree selection becomes the level the data pages are looked at from (one way, shown as a chip)
      for (const w of levelWrites(resp.selected)) saveLevel(w.page, w.level, w.department)
      saveLooking(resp.selected); setLooking(loadLooking())
      if (sidebarRef.current) requestScope(resp.selected.id)   // the sidebar selects the same folder, so the two never disagree
    } catch (e) {
      if (!alive.current || isScopeChange(e)) return
      if (e.status === 403 || e.status === 404) {
        if (id) { setNote(FALLBACK_NOTE); return select('', { reset: true }) }  // fall back to the highest node the viewer may open
        setStatus('denied'); return
      }
      setError(e.message || 'The tree could not be read.'); setStatus('error')
    }
  }, [apply, location.pathname, location.search, navigate, url.tab])  // eslint-disable-line react-hooks/exhaustive-deps

  // first load: the node in the URL if the server allows it, else the highest the viewer may open
  useEffect(() => { select(url.node, { reset: true, keepTab: true }) }, [])  // eslint-disable-line react-hooks/exhaustive-deps

  // keep the tree current: a brand-new agent appears under its workspace without anyone registering it, so while the page is visible
  // the selection and the open Agents and Workflows groups are read again every REFRESH_MS
  const live = useRef({ sel: null, expanded: new Set() })
  live.current = { sel, expanded }
  usePolling(async () => {
    const { sel: cur, expanded: open } = live.current
    if (!cur) return
    const merge = resp => { if (alive.current) setState(s => mergeNodes(s, resp.nodes, resp.pages)) }
    const reads = [orgTreeApi.read({ select: cur.id })]
    for (const id of open) if (id.startsWith('grp:') && !id.endsWith(':data')) reads.push(orgTreeApi.read({ parent: id }))
    await Promise.all(reads.map(r => r.then(merge, () => {})))
  }, REFRESH_MS, [], { enabled: status === 'ready' })

  const fetchChildren = useCallback(async (id, after = '') => {
    setLoadingKids(s => new Set(s).add(id))
    try {
      const resp = await orgTreeApi.read({ parent: id, after })
      if (!alive.current) return
      setState(s => mergeNodes(s, resp.nodes, resp.pages))
    } catch (e) {
      if (alive.current && !isScopeChange(e)) setError(e.message || 'Children could not be read.')
    } finally {
      if (alive.current) setLoadingKids(s => { const n = new Set(s); n.delete(id); return n })
    }
  }, [])

  // an open node whose children are not here yet (a remembered expansion, "Expand all") is read once
  const requested = useRef(new Set())
  const [openAll, setOpenAll] = useState(false)
  useEffect(() => {
    if (found || status !== 'ready') return
    for (const id of needsChildren(state, expanded, requested.current).slice(0, 12)) { requested.current.add(id); fetchChildren(id) }
    if (openAll) {
      const want = expandAllIds(state).filter(id => !expanded.has(id))
      if (want.length) setExpanded(e => new Set([...e, ...want]))
    }
  }, [state, expanded, openAll, found, status, fetchChildren])
  useEffect(() => { saveExpanded(expanded) }, [expanded])
  const expandAll = () => { setOpenAll(true); setExpanded(e => new Set([...e, ...expandAllIds(state)])) }
  const collapseAll = () => { setOpenAll(false); setExpanded(new Set(state.roots.slice(0, 1))) }

  const toggle = useCallback((id) => {
    setExpanded(e => { const n = new Set(e); if (n.has(id)) n.delete(id); else n.add(id); return n })
    const node = state.nodes[id]
    if (node && node.has_children && !expanded.has(id) && !(state.children[id] || []).length) { requested.current.add(id); fetchChildren(id) }
  }, [state, expanded, fetchChildren])

  // search: matches plus their ancestors in one call (debounced); an empty box shows the tree again
  useEffect(() => {
    const q = query.trim()
    if (!q) { setFound(null); return undefined }
    const t = setTimeout(async () => {
      try {
        const resp = await orgTreeApi.read({ q })
        if (!alive.current) return
        setFound({ state: mergeNodes(emptyState(), resp.nodes, {}), expanded: expandFor(resp), total: resp.matches ? resp.matches.total : 0 })
      } catch (e) { if (alive.current && !isScopeChange(e)) setFound({ state: emptyState(), expanded: new Set(), total: 0, error: true }) }
    }, SEARCH_DELAY_MS)
    return () => clearTimeout(t)
  }, [query])

  const shownState = found ? found.state : state
  const rows = useMemo(() => rowsOf(shownState, { expanded: found ? found.expanded : expanded, loading: loadingKids }).map(r => (r.node ? {
    ...r, icon: <KindIcon kind={r.kind} />,
    chip: r.crumb ? 'path only' : r.node.chip,
    trailing: !r.crumb ? <><RowFigures node={r.node} />{r.node.status ? <StatusDots status={r.node.status} /> : null}</> : undefined,
  } : r)), [shownState, expanded, found, loadingKids])

  const onOpen = (id) => {
    if (id.startsWith('more:')) { const p = id.slice(5); const pg = state.pages[p]; if (pg && pg.next != null) fetchChildren(p, pg.next); return }
    const node = shownState.nodes[id]
    if (!node) return
    const leaf = setupLeafTarget(node)  // a client or application opens the Setup tab of its workspace on its step
    if (leaf) { setDrawer(false); select(leaf.node, { tab: leaf.tab, step: leaf.step }); return }
    if (node.selectable === false) { if (node.has_children) toggle(id); return }  // a group opens and closes
    setDrawer(false)
    select(id, { reset: false })
  }

  const setTab = (key) => navigate({ pathname: location.pathname, search: withStep(writeUrl(location.search, { node: sel ? sel.id : url.node, tab: key }), '') }, { replace: true })
  const step = stepOf(location.search)
  const setStep = (k) => navigate({ pathname: location.pathname, search: withStep(location.search, k) }, { replace: true })
  const addTo = (a) => navigate({ pathname: location.pathname, search: withStep(writeUrl(location.search, { node: sel.id, tab: a.tab }), a.step) }, { replace: true })
  const back = () => { forgetLevel(); clearLooking(); setLooking(null) }
  const chip = lookingAt(sel)

  if (status === 'loading') return <div className="p-4"><Skeleton rows={6} label="Loading the organization" /></div>
  if (status === 'error') return <div className="p-4"><Alert tone="error" title="The organization could not be loaded" action={<button type="button" className="underline" onClick={() => { setStatus('loading'); select(url.node, { reset: true }) }}>Try again</button>}>{error}</Alert></div>
  if (status === 'denied' || !sel) return <div className="p-4"><EmptyState testid="org-tree-denied" title="Nothing to show here" body="Your account does not hold a place in the organization tree. Ask an administrator to add you to a workspace or department." /></div>

  return (
    <div className="space-y-3" data-testid="org-tree-page" data-page={PAGE_ID}>
      <PageFrame heading={<h1 className="text-lg font-bold text-white" data-testid="org-tree-title">Organization tree</h1>}
        actions={<>
          <Link to="/account/get-started" className="text-xs text-cyan-300 hover:underline" data-testid="org-tree-get-started">Get started</Link>
          {looking && (
            <p role="status" className="flex items-center gap-2 text-xs rounded border border-cyan-400/30 bg-cyan-400/10 px-2 py-1 text-cyan-200" data-testid="org-looking-chip">
              <span>Looking at: {looking.name}</span>
              <button type="button" onClick={back} className="underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded" data-testid="org-looking-back">Back to my default</button>
            </p>
          )}
        </>} />
      {viewer?.placeholder ? <OrgTreeIntro /> : null}
      {notes.map(n => <p key={n} role="note" className="text-xs text-sky-200 rounded border border-sky-500/30 bg-sky-500/[0.07] px-3 py-2" data-testid="org-tree-note">{n}</p>)}
      {note && <Alert tone="info" testid="org-tree-fallback">{note}</Alert>}
      <div role="status" aria-live="polite" className="sr-only" data-testid="org-tree-live">{announce}</div>
      <div className={`grid gap-4 ${viewer?.single_node || sidebar ? '' : 'sm:grid-cols-[minmax(220px,300px)_1fr]'}`}>
        {!sidebar && <button type="button" className="sm:hidden rounded border border-white/15 px-3 py-2 text-sm text-gray-200 justify-self-start" aria-expanded={drawer} aria-controls="org-tree-drawer"
          onClick={() => setDrawer(d => !d)} data-testid="org-tree-drawer-toggle">{drawer ? 'Hide the tree' : `Browse the tree (${sel.name})`}</button>}
        {!viewer?.single_node && !sidebar && (
          <nav id="org-tree-drawer" aria-label="Organization tree" className={`${drawer ? 'block' : 'hidden'} sm:block min-w-0 space-y-2`} data-testid="org-tree-nav">
            <label className="block">
              <span className="sr-only">Search the tree</span>
              <input type="search" value={query} onChange={e => setQuery(e.target.value)} placeholder="Search departments and workspaces" maxLength={64}
                className="w-full bg-gray-900 text-gray-200 rounded border border-white/20 px-2 py-1.5 text-sm" data-testid="org-tree-search" />
            </label>
            {found && found.error && <p role="alert" className="text-xs text-red-300">The search failed. Try again.</p>}
            {found && !found.error && <p role="status" className="text-xs text-gray-500" data-testid="org-tree-search-count">{found.total === 0 ? 'No match.' : `${found.total} match${found.total === 1 ? '' : 'es'}`}</p>}
            <div className="flex items-center gap-2 text-xs">
              <button type="button" className="text-cyan-300 hover:underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded" onClick={expandAll} data-testid="org-tree-expand-all">Expand all</button>
              <span aria-hidden="true" className="text-gray-600">|</span>
              <button type="button" className="text-cyan-300 hover:underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded" onClick={collapseAll} data-testid="org-tree-collapse-all">Collapse all</button>
            </div>
            {rows.length === 0 && !found && <p className="text-xs text-gray-500" data-testid="org-tree-empty">Nothing to show in the tree yet.</p>}
            <TreeView rows={rows} selectedId={sel.id} onToggle={toggle} onOpen={onOpen} label="Organization tree" testid="org-tree" guides virtualize={480} />
          </nav>
        )}
        <section aria-label={`${sel.name}, ${KIND_LABEL[sel.kind] || sel.kind}`} className="min-w-0 space-y-3" data-testid="org-tree-panel">
          <header className="space-y-1">
            <nav aria-label="Path" className="text-xs text-gray-500 flex flex-wrap items-center gap-1">
              {(sel.breadcrumb || []).map((c, i, a) => (
                <span key={c.id} className="flex items-center gap-1">
                  {c.selectable && c.id !== sel.id ? <button type="button" className="hover:underline" onClick={() => select(c.id)}>{c.name}</button> : <span>{c.name}</span>}
                  {i < a.length - 1 && <span aria-hidden="true">›</span>}
                </span>
              ))}
            </nav>
            <h2 className="text-base font-semibold text-gray-100 flex items-center gap-2" data-testid="org-tree-heading">{sel.name} <span className="rounded border border-white/15 px-1 cc-text-label font-normal text-gray-400" data-testid="org-kind-badge">{sel.kind === 'org' ? 'ORG' : KIND_LABEL[sel.kind]}</span>
              {!sel.editable && <span className="cc-text-label font-normal rounded border border-white/15 px-1.5 text-gray-400" data-testid="org-readonly">Read only</span>}
            </h2>
            <p className="text-xs text-gray-500 flex flex-wrap items-center gap-3"><Link to={(sel.links && sel.links.detail) || '/account'} className="text-cyan-300 hover:underline">Open the full page</Link>
              <AddMenu items={(state.nodes[sel.id] || {}).add} onTab={addTo} /></p>
          </header>
          {sel.can_rename && <OrgNameEditor key={`${sel.name}:${sel.named}`} name={sel.name} named={sel.named} onSaved={() => { setVer(v => v + 1); select(sel.id, { reset: true, keepTab: true }) }} />}
          <div role="tablist" aria-label="Settings of this node" className="flex flex-wrap gap-1 border-b border-white/10">
            {tabs.map(t => (
              <button key={t.key} type="button" role="tab" id={`org-tab-${t.key}`} aria-selected={t.key === tab} aria-controls="org-tab-body" tabIndex={t.key === tab ? 0 : -1}
                data-testid={`org-tab-${t.key}`} onClick={() => setTab(t.key)}
                onKeyDown={e => {
                  const i = tabs.findIndex(x => x.key === t.key); const d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0
                  if (d) { e.preventDefault(); const n = tabs[(i + d + tabs.length) % tabs.length]; setTab(n.key); document.getElementById(`org-tab-${n.key}`)?.focus() }
                }}
                className={`px-3 py-1.5 text-sm rounded-t focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 ${t.key === tab ? 'text-cyan-300 border-b-2 border-cyan-400' : 'text-gray-400 hover:text-gray-200'}`}>{t.label}</button>
            ))}
          </div>
          <div id="org-tab-body" role="tabpanel" aria-labelledby={`org-tab-${tab}`} className="min-h-[220px]">
            <OrgTreeTabPanel key={`${sel.id}:${tab}:${ver}`} node={sel} tab={tab} onSelect={onOpen} step={step} onStep={setStep} onChanged={() => { setVer(v => v + 1); select(sel.id, { keepTab: true }) }} />
          </div>
          {sidebar && tab === 'overview' && <BelowList state={state} rootId={sel.id} expanded={expanded} loading={loadingKids} onToggle={toggle} onOpen={onOpen} />}
        </section>
      </div>
    </div>
  )
}

/* The levels below the selected node (applications, data and their assets), drawn from the tree this page already loaded, so they stay
   reachable when the left tree is hidden. A row opens that node here (and the sidebar follows); a group opens and closes. */
function BelowList({ state, rootId, expanded, loading, onToggle, onOpen }) {
  const kids = (id) => (state.children[id] || []).map(k => state.nodes[k]).filter(Boolean)
  const top = kids(rootId)
  if (!top.length && !(state.nodes[rootId] || {}).has_children) return null
  const row = (n, depth) => {
    const open = expanded.has(n.id)
    return (
      <li key={n.id} role="treeitem" aria-expanded={n.has_children ? open : undefined}>
        <div className="flex items-center gap-1 py-0.5" style={{ paddingLeft: depth * 16 }}>
          {n.has_children ? <button type="button" aria-label={`${open ? 'Collapse' : 'Expand'} ${n.name}`} onClick={() => onToggle(n.id)} className="w-5 text-gray-400 hover:text-gray-200">{open ? '▾' : '▸'}</button> : <span className="w-5" />}
          <KindIcon kind={n.kind} />
          {n.selectable === false ? <span className="text-sm text-gray-300">{n.name}</span>
            : <button type="button" onClick={() => onOpen(n.id)} className="text-sm text-cyan-300 hover:underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded">{n.name}</button>}
          {loading.has(n.id) && <span className="text-xs text-gray-500">loading</span>}
        </div>
        {open && kids(n.id).length > 0 && <ul role="group">{kids(n.id).map(k => row(k, depth + 1))}</ul>}
      </li>
    )
  }
  return (
    <details className="mt-3 rounded-lg border border-white/10 px-3 py-2" data-testid="org-below">
      <summary className="cursor-pointer text-sm text-gray-200">Everything inside (applications, data and assets)</summary>
      <ul role="tree" aria-label="Levels below this node" className="mt-2">{top.map(n => row(n, 0))}</ul>
    </details>
  )
}
