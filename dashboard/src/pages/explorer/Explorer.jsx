import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import TreeView from '../../components/ds/TreeView'
import EmptyState from '../../components/ds/EmptyState'
import { ASSET_KIND_LABELS, buildIndex, expandForPath, explorerPath, kindLabel, kindOfId, searchRequest,
  visibleRows } from '../../ds/explorer'
import { currentWorkspace, isScopeChange } from '../../api'
import { isCurrentWorkspaceAnswer, wsPath } from '../../shell'
import { catalogApi } from '../../workspaceApi'
import { useStore } from '../../store'
import NodePage from './NodePage'
import CatalogScopeLine from './CatalogScopeLine'
import AssetPage from './AssetPage'
import { NotFound } from './common'
import Alert from '../../components/ds/Alert'

// The Catalog Explorer (slice 3 spec 6): one explorer for local mode (`/context-catalog`) and a workspace (`/w/:ws/context-catalog`).
// Left: the tree (organization, catalogs, schemas from GET /api/catalog/tree; a schema's assets fetched on its first
// expand), a client-side filter over the loaded names and the server search. Right: the page of the node or asset in
// the URL (`:nodeId`, `:tab`). Everything shown is what the server (Rust) answered; the client decides nothing.

const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 placeholder:text-gray-600 focus:outline-none focus:border-cyan-500/40'

function mark(name) {
  try { if (typeof performance !== 'undefined' && performance.mark) performance.mark(name) } catch { /* no perf API */ }
}

// The nodes under the bound catalogs (and the top node), or every node when `bound` is not given.
export function boundNodes(nodes, bound) {
  if (!Array.isArray(bound)) return nodes
  const cats = new Set(bound)
  return (nodes || []).filter(n => n.kind === 'org' || (n.kind === 'catalog' ? cats.has(n.id) : cats.has(n.parent)))
}

function SearchHits({ result, base, onClear }) {
  if (!result) return null
  if (result.error) return <Alert>{result.error}</Alert>
  if (result.loading) return <p className="cc-text-label text-cyan-400 font-mono animate-pulse">Searching…</p>
  const d = result.data || {}
  const assets = Array.isArray(d.assets) ? d.assets : []
  const nodes = Array.isArray(d.nodes) ? d.nodes : []
  return (
    <div className="mt-3 border-t border-white/5 pt-2 space-y-1" data-testid="search-results">
      <div className="flex items-center justify-between cc-text-label uppercase tracking-wider text-gray-500">
        <span>Search results</span>
        <button type="button" className="normal-case tracking-normal hover:text-gray-300" onClick={onClear}>Clear</button>
      </div>
      {assets.length + nodes.length === 0 && <p className="cc-text-label text-gray-600">No matches you can see.</p>}
      {nodes.map(n => (
        <Link key={n.id} to={explorerPath(base, n.id)} data-testid={`search-hit-${n.id}`}
          className="block rounded px-2 py-1 text-[12px] font-mono text-gray-300 hover:bg-white/[0.04]">
          {n.name} <span className="cc-text-label text-gray-600">{kindLabel(n.kind)}</span>
        </Link>
      ))}
      {assets.map(a => (
        <Link key={a.id} to={explorerPath(base, a.id)} data-testid={`search-hit-${a.id}`}
          className="block rounded px-2 py-1 text-[12px] font-mono text-gray-300 hover:bg-white/[0.04]">
          <span>{a.name}</span> <span className="cc-text-label text-gray-600">{kindLabel(a.kind)}</span>
          {a.path && <div className="cc-text-label text-gray-600 truncate">{a.path}</div>}
        </Link>
      ))}
      {d.truncated && <p className="cc-text-label text-gray-600">More matches: narrow the search.</p>}
    </div>
  )
}

export default function Explorer({ base = '/context-catalog', bound, ws = null, bindings }) {
  const { nodeId, tab } = useParams()
  const navigate = useNavigate()
  const ctx = useStore(s => s.catalogContext)
  const isAdmin = !!ctx && ctx.role === 'admin'
  const setNodes = useStore(s => s.setCatalogNodes)
  // The tree this explorer was answered (for its workspace); never the shell's store copy, which may still hold
  // another workspace's tree while this one's read is in flight (a switch).
  const [ownNodes, setOwnNodes] = useState(null)
  const [treeState, setTreeState] = useState({ loading: true, error: '', version: 0 })
  const [assets, setAssets] = useState({})
  const inFlight = useRef(new Set())
  const treeLoaded = useRef(false)
  // Bumped when the loaded asset lists are dropped (a new catalog version) and on each search: an answer to an older
  // request is discarded rather than shown over a newer one.
  const assetGen = useRef(0)
  const searchSeq = useRef(0)
  const [expanded, setExpanded] = useState(null)
  const [query, setQuery] = useState('')
  const [kind, setKind] = useState('')
  const [search, setSearch] = useState(null)
  const [assetSchema, setAssetSchema] = useState(null)

  // The tree answer (the first read joins the shell's of the same epoch); read again, fresh, after a create (a new
  // catalog version).
  const loadTree = useCallback((fresh = false) => {
    let live = true
    catalogApi.tree({ fresh }).then(
      n => {
        if (!live || !isCurrentWorkspaceAnswer(ws, currentWorkspace())) return  // a late answer of another workspace
        setNodes(n)
        setOwnNodes(n)
        // A reload follows a write (a new catalog version): the loaded asset lists are read again.
        if (treeLoaded.current) { assetGen.current += 1; setAssets({}); inFlight.current = new Set() }
        treeLoaded.current = true
        setTreeState(s => ({ loading: false, error: '', version: s.version + 1 }))
      },
      e => { if (live && !isScopeChange(e)) setTreeState(s => ({ ...s, loading: false, error: e.message || 'unavailable' })) })
    return () => { live = false }
  }, [setNodes, ws])
  useEffect(() => loadTree(), [loadTree, ws])
  const reloadTree = useCallback(() => { loadTree(true) }, [loadTree])

  const boundKey = Array.isArray(bound) ? bound.join(',') : null
  const nodes = useMemo(() => boundNodes(ownNodes || [], bound), [ownNodes, boundKey]) // eslint-disable-line react-hooks/exhaustive-deps
  const index = useMemo(() => buildIndex(nodes), [nodes])
  const id = nodeId || index.roots[0] || null
  const pageKind = kindOfId(id)
  const schemaOfAsset = pageKind === 'asset' && assetSchema && assetSchema.id === id ? assetSchema.schema : null

  // The ids from the root to the open page (an asset: its schema's path, then the asset).
  const selectedPath = useMemo(() => {
    if (!id) return []
    if (pageKind === 'asset') return schemaOfAsset ? [...expandForPath(index, schemaOfAsset), schemaOfAsset, id] : []
    return index.byId.has(id) ? [...expandForPath(index, id), id] : []
  }, [index, id, pageKind, schemaOfAsset])

  // Opening another page keeps what is expanded and opens the path to it.
  useEffect(() => {
    const above = selectedPath.slice(0, -1)
    if (above.length) setExpanded(prev => (prev && above.some(x => !prev.has(x)) ? new Set([...prev, ...above]) : prev))
  }, [selectedPath])

  const openIds = useMemo(() => (expanded == null ? new Set([...index.roots, ...selectedPath]) : expanded), [expanded, index, selectedPath])

  // A schema's assets are read on its first expand (its node answer lists them when I may read it).
  useEffect(() => {
    for (const sid of openIds) {
      if (kindOfId(sid) !== 'namespace' || !index.byId.has(sid) || assets[sid] !== undefined || inFlight.current.has(sid)) continue
      if (sid === id) continue // the open schema's page reads it and seeds the list (onSchemaAssets)
      inFlight.current.add(sid)
      const gen = assetGen.current
      catalogApi.node(sid).then(
        d => { if (gen === assetGen.current) setAssets(a => ({ ...a, [sid]: Array.isArray(d && d.assets) ? d.assets : [] })) },
        e => { if (gen === assetGen.current && !isScopeChange(e)) setAssets(a => ({ ...a, [sid]: [] })) })
    }
  }, [openIds, index, assets, id])

  const onSchemaAssets = useCallback((sid, list) => {
    setAssets(a => (a[sid] === list ? a : { ...a, [sid]: list }))
  }, [])

  // Under a filter every row leading to a match is shown expanded (visibleRows ignores `expanded`), so the tree's
  // toggles are not passed while a query is typed.
  const toggle = useCallback(tid => {
    setExpanded(prev => {
      const s = new Set(prev == null ? [...index.roots, ...selectedPath] : prev)
      if (s.has(tid)) s.delete(tid); else s.add(tid)
      return s
    })
  }, [index, selectedPath])

  const open = useCallback(tid => navigate(explorerPath(base, tid)), [navigate, base])

  const bindingOf = useMemo(() => new Map((bindings || []).filter(b => b && b.catalog).map(b => [b.catalog, b.access])), [bindings])
  const rows = useMemo(() => {
    const out = visibleRows(index, { expanded: openIds, assets, query, selectedPath })
    if (!ws) return out
    return out.map(r => (r.kind === 'catalog' && bindingOf.get(r.id) === 'read_only' ? { ...r, chip: 'read only' } : r))
  }, [index, openIds, assets, query, selectedPath, ws, bindingOf])

  // Perf marks (spec 6.3): after the first paint of a tree answer, and after each filter update.
  useEffect(() => { if (treeState.version > 0) mark('cc:explorer:tree-painted') }, [treeState.version])
  const firstQuery = useRef(true)
  useEffect(() => {
    if (firstQuery.current) { firstQuery.current = false; return }
    mark('cc:explorer:filtered')
  }, [query])

  const runSearch = () => {
    const seq = ++searchSeq.current
    const req = searchRequest(query, kind)
    if (!req) { setSearch({ error: 'Type at least 2 characters to search all assets.' }); return }
    setSearch({ loading: true })
    catalogApi.search(req).then(
      data => { if (seq === searchSeq.current) setSearch({ data }) },
      e => { if (seq === searchSeq.current && !isScopeChange(e)) setSearch({ error: e.message || 'search unavailable' }) })
  }

  let page = null
  if (!id) {
    page = treeState.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
      : <EmptyState title="Nothing to browse yet" body={ws ? 'No catalog is bound to this workspace yet.' : 'No catalogs exist yet.'} />
  } else if (pageKind === 'asset') {
    page = <AssetPage key={id} id={id} tab={tab} base={base} ws={ws} isAdmin={isAdmin} onResolved={setAssetSchema} />
  } else if (pageKind) {
    page = <NodePage key={id} id={id} tab={tab} base={base} ws={ws} isAdmin={isAdmin} index={index} bindings={bindings}
      onSchemaAssets={onSchemaAssets} onTreeChanged={reloadTree} />
  } else {
    page = <NotFound />
  }

  return (
    <div className="space-y-3" data-testid="catalog-page">
    <CatalogScopeLine onChange={reloadTree} />
    <div className="flex flex-col md:flex-row gap-6" data-testid="catalog-columns">
      <section className="md:w-72 shrink-0 rounded-lg border border-white/5 p-3 space-y-2" aria-label="Explorer">
        <div className="flex gap-1">
          <input aria-label="Filter the tree" placeholder="Filter…" className={`${INPUT} flex-1 min-w-0`} value={query}
            data-testid="tree-filter" onChange={e => setQuery(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); runSearch() } }} />
          <select aria-label="Asset kind" className={INPUT} value={kind} onChange={e => setKind(e.target.value)} data-testid="search-kind">
            <option value="">All kinds</option>
            {Object.entries(ASSET_KIND_LABELS).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
          </select>
        </div>
        <button type="button" onClick={runSearch} data-testid="search-all"
          className="cc-text-label font-mono text-cyan-300 hover:text-cyan-200">Search all assets ↵</button>
        <div><Link to={ws ? wsPath(ws, '/prompts') : '/prompts'} data-testid="explore-prompts-link" className="cc-text-label font-mono text-cyan-300 hover:text-cyan-200"
          title="Versioned system and template prompts: versions, labels such as production, and rollback">Prompts: versions and labels</Link></div>
        {ws ? <div><Link to={wsPath(ws, '/tools')} data-testid="explore-tools-link" className="cc-text-label font-mono text-cyan-300 hover:text-cyan-200"
          title="The registered tools and MCP servers of these catalogs: who may use each, the MCP gateway and what was withheld">Tools and MCP servers: access and decisions</Link></div> : null}
        {treeState.error ? <Alert>{treeState.error}</Alert>
          : rows.length ? <TreeView rows={rows} selectedId={id} onToggle={query.trim() ? undefined : toggle} onOpen={open} label="Catalog tree" testid="catalog-tree" />
            : treeState.loading ? <p className="text-gray-600 text-xs">Loading…</p>
              : <p className="text-gray-600 text-xs">{query.trim() ? 'No loaded names match. Press Enter to search all assets.' : 'Nothing to browse yet.'}</p>}
        <SearchHits result={search} base={base} onClear={() => { searchSeq.current += 1; setSearch(null) }} />
      </section>
      <section className="flex-1 min-w-0 rounded-lg border border-white/5 p-4 text-sm text-gray-300">{page}</section>
    </div>
    </div>
  )
}
