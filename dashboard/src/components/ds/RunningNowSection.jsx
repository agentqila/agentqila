import React, { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { fetchJson, errText } from '../../runsShared'
import { keepIfSame } from '../../ds/keepWhileRefreshing'
import { usePolling, useNow } from './usePolling'
import { useOrgRead, useWsTo } from './useHubBase'
import { useCapability } from '../../ds/capability'
import InfoTip from './InfoTip'
import EtaChip from './EtaChip'
import { parseWsPath } from '../../shell'
import { clientsFromSearch, clientsParam } from '../../ds/clientFilter'
import { LIST_POLL_MS, unavailableReason } from '../../ds/eta'
import { SUBTITLE, LIMITED_TEXT, WAIT_TEXT, EMPTY_TEXT, runningUrl, badgeText, countText, failedText, readFold, writeFold, resolveOpen } from '../../ds/runningNow'
import { etaItems, rootItems, filterClients, group, notes, summaryText, capText, visibleGroups, rowModel, COST_NOTE, CAP, DASH } from '../../ds/runningGroups'
import { buildForest, search, isOpen, highlight, summaryOf, progressOf, showingText, noMatchText, setAll, setOne, foldKey, readFolds, writeFolds } from '../../ds/runningTree'
import { entityRoute } from '../../ds/entityLinks'
import { quietItems, quietText, timeOf, QUIET_MIN, SINCE_TIP, ACTIVE_TIP } from '../../ds/runActivity'
import { useStore } from '../../store'
import { currentWorkspace } from '../../api'

const ETA_URL = '/api/eta/live'
const ROOTS_POLL_MS = 15000
const ACTIVE_ONLY = { to: '/runs?active=1' }
const PANEL_ID = 'running-now-section-panel'
const LIST_ID = 'running-now-list'
const storage = () => { try { return window.localStorage } catch { return null } }

const Dash = () => <span className="text-gray-400">{DASH}</span>
// The word is always shown next to the dot: colour only reinforces it.
const ACT_TONE = { computing: 'bg-emerald-400', 'in a tool': 'bg-cyan-400', 'maybe waiting': 'bg-amber-400', waiting: 'bg-amber-400', idle: 'bg-gray-400', 'no activity': 'bg-gray-400' }
const FOCUS = 'rounded focus-visible:ring-2 focus-visible:ring-cyan-300'

/* Text with the search match marked (a <mark>, read as the text itself). */
function Hl({ text, q }) {
  const parts = highlight(text, q)
  return <>{parts.map((p, i) => (p.mark ? <mark key={i} className="bg-cyan-400/25 text-cyan-100 rounded-sm px-px">{p.text}</mark> : <React.Fragment key={i}>{p.text}</React.Fragment>))}</>
}

/* A short id in monospace with a copy button for the full id (never for a hidden parent: it has no id here). */
function ShortId({ id, short }) {
  const [done, setDone] = useState(false)
  const copy = () => {
    try {
      const c = typeof navigator !== 'undefined' && navigator.clipboard
      if (!c) return
      c.writeText(id).then(() => { setDone(true); setTimeout(() => setDone(false), 1500) }, () => {})
    } catch { /* no clipboard: the full id is still in the title */ }
  }
  return (
    <span className="inline-flex items-center gap-0.5 shrink-0">
      <span className="font-mono text-xs text-gray-400" title={id}>{short}</span>
      <button type="button" onClick={copy} aria-label={`Copy run id ${short}`} title="Copy the full run id" data-testid="running-now-copy"
        className={`inline-flex items-center justify-center w-6 h-6 text-gray-400 hover:text-white hover:bg-white/5 ${FOCUS}`}>
        <svg aria-hidden="true" viewBox="0 0 16 16" className="w-3.5 h-3.5" fill="none" stroke="currentColor" strokeWidth="1.5"><rect x="5" y="5" width="8" height="8" rx="1.5" /><path d="M3 10.5V4a1 1 0 0 1 1-1h6.5" /></svg>
      </button>
      <span className="sr-only" role="status">{done ? 'copied' : ''}</span>
    </span>
  )
}

/* The fold button of one parent (any depth): a real button naming the child list it controls; a same-width spacer for a leaf
   so names stay aligned. */
function Fold({ n, open, onFold, label }) {
  if (!n.children.length && !n.more) return <span aria-hidden="true" className="w-6 h-6 shrink-0" />
  return (
    <button type="button" aria-expanded={open} aria-controls={n.domId} onClick={() => onFold(n.key, !open)} data-testid="running-now-fold"
      aria-label={`${open ? 'Collapse' : 'Expand'} ${label}`}
      className={`inline-flex items-center justify-center w-6 h-6 shrink-0 text-gray-400 hover:text-white hover:bg-white/5 ${FOCUS}`}>
      <svg aria-hidden="true" viewBox="0 0 16 16" className={`w-3.5 h-3.5 transition-transform duration-150 motion-reduce:transition-none ${open ? 'rotate-90' : ''}`} fill="none" stroke="currentColor" strokeWidth="2"><path d="M6 4l4 4-4 4" /></svg>
    </button>
  )
}

/* One run: an aligned grid from md up (fold, state, name, model, elapsed, time left), wrapping on a phone; the details line under it. */
function Row({ m, n, q, nowMs, fold }) {
  const tone = ACT_TONE[m.activity] || 'bg-cyan-400'
  const t = timeOf(n.item, nowMs)
  const prog = progressOf(m.est)
  const a = m.act
  return (
    <div className="flex items-start gap-1 rounded px-1 py-1 hover:bg-white/[0.03] focus-within:bg-white/[0.03]" data-testid="running-now-row" data-kind={m.kind} data-depth={n.depth}>
      {fold}
      <div className="flex-1 min-w-0">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 md:grid md:grid-cols-[6.5rem_minmax(0,1fr)_minmax(0,9rem)_8.5rem_minmax(0,13rem)] md:min-h-6">
        <span className="inline-flex items-center gap-1.5 text-xs text-gray-300 shrink-0" data-testid="running-now-activity" title={a.tip || undefined}>
          <span aria-hidden="true" className={`w-2 h-2 rounded-full ${tone}`} />{m.activity || 'active'}
        </span>
        <span className="flex items-center gap-1 min-w-0 basis-full md:basis-auto order-first md:order-none">
          <Link to={m.href} aria-label={m.linkName} title={m.label} className={`truncate text-sm text-gray-100 hover:text-cyan-300 hover:underline ${FOCUS}`}><Hl text={m.label} q={q} /></Link>
          <ShortId id={m.run_id} short={m.short} />
        </span>
        <span className="truncate font-mono text-xs text-gray-400" title={m.model}><span className="sr-only">model </span>{m.model === DASH ? <Dash /> : <Hl text={m.model} q={q} />}</span>
        <span className="flex flex-col font-mono text-xs text-gray-300 tabular-nums">
          <span className="whitespace-nowrap" title={SINCE_TIP} data-testid="running-now-elapsed">{t.since === DASH ? <Dash /> : t.since}<span className="cc-text-meta text-gray-400"> since start</span></span>
          {t.active ? <span className="whitespace-nowrap cc-text-meta text-gray-400" title={ACTIVE_TIP} data-testid="running-now-active">active {t.active}</span> : null}
        </span>
        <span className="min-w-0 flex flex-col gap-0.5">
          {a.since ? <span className="cc-text-meta font-mono text-gray-400" title={a.tip} data-testid="running-now-idle">{a.since}</span>
            : a.cause ? <span className="cc-text-meta font-mono text-amber-300" title={a.tip} data-testid="running-now-waiting">waiting {a.cause}</span>
            : m.est ? <EtaChip est={m.est} /> : <Dash />}
          {prog != null ? (
            <span aria-hidden="true" className="block h-0.5 w-full max-w-[10rem] rounded bg-white/10 overflow-hidden" title="elapsed active time against elapsed plus the estimate (est.)" data-testid="running-now-progress">
              <span className="block h-full bg-cyan-400/70" style={{ width: `${Math.round(prog * 100)}%` }} />
            </span>
          ) : null}
        </span>
      </div>
      <div className="cc-text-meta text-gray-400 font-mono truncate">
        {m.tool ? <><span className="text-gray-300">{m.tool}</span> in flight</> : m.tool === null ? 'no tool in flight' : `tool ${DASH}`}
        {' · '}last activity {m.last} · <span className="tabular-nums">{m.calls}</span> · <span className="tabular-nums">{m.cost}</span>
      </div>
      </div>
      <span className="sr-only">{m.text}</span>
    </div>
  )
}

/* A parent at a glance: all descendants, running time, the soonest existing estimate; the agents view for a root session. */
function ParentSummary({ n, nowMs, agentsHref, label }) {
  const s = summaryOf(n, nowMs)
  return (
    <div className="cc-text-meta font-mono text-gray-400 pl-8 flex flex-wrap gap-x-2" data-testid="running-now-parent-summary">
      <span data-testid="running-now-subcount">{s.countText}</span>
      <span aria-hidden="true">·</span><span title={SINCE_TIP}>{s.sinceText} since start</span>
      <span aria-hidden="true">·</span><span>soonest {s.soonestText}</span>
      {agentsHref ? <><span aria-hidden="true">·</span><Link to={agentsHref} aria-label={`Open the agents view of ${label}`} className={`underline hover:text-white ${FOCUS}`}>agents view</Link></> : null}
    </div>
  )
}

/* One node at any depth: its row (or the reference / redacted header of a root), its summary when it has children, and its
   child list, indented with a connector line. Folded children are not rendered; the list element stays so aria-controls holds. */
function Node({ n, ctx }) {
  const { nowMs, to, q, sr, folds, onFold } = ctx
  const open = isOpen(n, folds, sr.active ? sr.autoOpen : null)
  const isParent = n.children.length > 0 || n.more > 0
  const redacted = n.kind === 'redacted'
  const href = n.item || redacted || !n.id ? null : to(entityRoute('run', n.id))
  const m = n.item ? rowModel(n.item, nowMs, to) : null
  if (m) m.href = to(entityRoute('run', n.item.id))
  const label = m ? m.label : n.label
  const fold = <Fold n={n} open={open} onFold={onFold} label={label} />
  const kids = sr.active ? n.children.filter(c => sr.show.has(c.key)) : n.children
  const agentsHref = n.depth === 0 && isParent && !redacted && n.id ? to(`/runs/${encodeURIComponent(n.id)}?tab=agents`) : null
  return (
    <li data-testid={n.depth ? undefined : 'running-now-group'} className={n.depth ? '' : 'py-1'}>
      {m ? <Row m={m} n={n} q={q} nowMs={nowMs} fold={fold} /> : (
        <div className="flex flex-wrap items-center gap-x-2 px-1 py-1 text-sm" data-testid="running-now-header" data-kind={n.kind}>
          {fold}
          {href ? <><Link to={href} aria-label={`Open run ${n.short}`} className={`text-gray-100 hover:text-cyan-300 hover:underline ${FOCUS}`}><Hl text={label} q={q} /></Link><ShortId id={n.id} short={n.short} /></>
            : <span className="text-gray-300 italic" data-testid="running-now-redacted">{label}</span>}
          {n.kind === 'reference' ? <span className="cc-text-meta text-gray-400">· the run itself has no activity listed</span> : null}
        </div>
      )}
      {isParent ? <ParentSummary n={n} nowMs={nowMs} agentsHref={agentsHref} label={label} /> : null}
      {isParent ? (
        <ul id={n.domId} hidden={!open} className="ml-3 pl-2 border-l border-white/10" aria-label={`Sub-agents of ${label}`}>
          {open ? kids.map(c => <Node key={c.key} n={c} ctx={ctx} />) : null}
          {open && n.more ? <li className="cc-text-meta text-gray-400 py-1 pl-8" data-testid="running-now-more">{n.more} more below this depth (the delegation depth limit)</li> : null}
        </ul>
      ) : null}
    </li>
  )
}

/* Search, Expand all, Collapse all and the polite count. Escape clears the search. */
function Toolbar({ query, onQuery, onAll, sr }) {
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <form role="search" aria-label="Running runs" className="flex-1 min-w-[10rem] max-w-md" onSubmit={e => e.preventDefault()}>
        <input type="search" value={query} aria-label="Search running runs" placeholder="Search name, agent, task, client, model, id"
          onChange={e => onQuery(e.target.value)} onKeyDown={e => { if (e.key === 'Escape' && query) { e.preventDefault(); e.stopPropagation(); onQuery('') } }}
          data-testid="running-now-search"
          className="w-full h-8 rounded border border-white/20 bg-white/5 px-2 text-sm text-gray-100 placeholder:text-gray-400 hover:border-white/30" />
      </form>
      <button type="button" onClick={() => onAll(true)} data-testid="running-now-expand-all" className={`h-8 px-2 text-xs text-gray-300 border border-white/20 hover:text-white hover:bg-white/5 ${FOCUS}`}>Expand all</button>
      <button type="button" onClick={() => onAll(false)} data-testid="running-now-collapse-all" className={`h-8 px-2 text-xs text-gray-300 border border-white/20 hover:text-white hover:bg-white/5 ${FOCUS}`}>Collapse all</button>
      <span className="cc-text-meta text-gray-400" role="status" aria-live="polite" data-testid="running-now-search-count">{sr.active ? showingText(sr.matches, sr.total) : ''}</span>
    </div>
  )
}

/* The model of what is shown from one read: `source` 'eta' (rows of GET /api/eta/live) or 'roots' (GET /api/runs/running). */
function model(view, clients) {
  const d = view.data
  if (!d || d.available === false || d.unavailable) return { items: [], groups: [], notes: [] }
  const items = filterClients(view.source === 'eta' ? etaItems(d) : rootItems(d), clients)
  return { items, groups: group(items), notes: notes(items) }
}

/* Presentation only: `view` = { phase: 'wait' | 'limited' | 'loading' | 'ok', data, error, source }. ONE list of the runs active
   now as a tree under their root session (ds/runningTree.js), each run with its estimate chip when estimates are on. Every parent
   folds (folds = the viewer's saved choices by node key); a search filters and opens the ancestors of what matches. The section
   folds with the same pattern as Needs attention (a button with aria-expanded and aria-controls, the body hidden but mounted). */
export function RunningNowView({ view, open, onToggle, nowMs, to, clients = [], expanded = false, onExpand = () => {}, query = '', onQuery = () => {}, folds = {}, onFold = () => {}, onAll = () => {} }) {
  const d = view.data
  const eta = view.source === 'eta'
  const m = model(view, clients)
  const unavailable = d && d.available === false
  const etaOff = eta && d && d.unavailable
  const count = eta ? (d && !unavailable && !etaOff ? m.items.length : null)
    : d && !unavailable && typeof d.count === 'number' ? d.count : null
  const forest = buildForest(m.groups)
  const sr = search(forest, query)
  const roots = sr.active ? forest.filter(r => sr.show.has(r.key)) : visibleGroups(forest, expanded)
  const capped = !sr.active && m.groups.length > CAP
  const ctx = { nowMs, to, q: sr.active ? sr.q : '', sr, folds, onFold }
  const note = view.phase === 'limited' ? LIMITED_TEXT : view.phase === 'wait' ? WAIT_TEXT : view.phase === 'loading' ? 'Reading…'
    : !d ? failedText(view.error) : etaOff ? failedText(unavailableReason(d.unavailable))
    : unavailable ? countText(d)
    : eta ? (m.items.length ? capText(m.groups, m.items) : 'No run has been active in the last hour.') : countText(d)
  const subtitle = eta && m.items.length ? summaryText(m.items, nowMs) : eta ? EMPTY_TEXT : SUBTITLE
  return (
    <section className="glass-card p-3" data-testid="running-now-section" aria-label="Running now" data-open={open ? 'true' : 'false'}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <button type="button" aria-expanded={open} aria-controls={PANEL_ID} onClick={onToggle} data-testid="running-now-section-toggle" className="flex items-center gap-2 text-left group">
          <span aria-hidden="true" className={`text-gray-400 group-hover:text-white text-xs transition-transform motion-reduce:transition-none ${open ? 'rotate-90' : ''}`}>▶</span>
          <h3 className="text-sm font-bold text-white">Running now <span className={`text-xs font-mono ${count ? 'text-emerald-300' : 'text-gray-400'}`} data-testid="running-now-section-badge">{eta ? (count == null ? DASH : String(count)) : badgeText(d)}</span></h3>
        </button>
        <span className="text-xs font-mono text-gray-400" data-testid="running-now-summary"><span data-testid="running-now-section-subtitle">{subtitle}</span></span>
        <InfoTip label="What counts as running" testid="running-now-section-help">
          {eta ? <>{`A run is running while it keeps sending requests. Silent for a few minutes it may be waiting for a person. Silent for ${QUIET_MIN}+ min with no tool in flight and nothing observed it waits on, it is shown as idle (an agent that finished its turn looks like this); it is shown as waiting only for an observed wait, such as a sub-agent still working. Time is since the start, with the active time (model-call activity) beside it.`} <span>{COST_NOTE}</span></> : 'A run is listed while its agent family has an open span, or a model call, in the last 2 minutes. Cost is an estimate from the price table; the dash means not recorded.'}
        </InfoTip>
        {!open ? <span className="text-xs font-mono text-gray-400" role="status" aria-live="polite" data-testid="running-now-section-summary">{note}</span> : null}
      </div>
      <div id={PANEL_ID} hidden={!open} className="mt-2" data-testid="running-now-section-panel">
        {open ? <div className="text-xs font-mono text-gray-400" data-testid="running-now-section-summary-open">{note}{view.error && d ? <span className="text-gray-400"> · refresh {failedText(view.error)}</span> : null}</div> : null}
        {m.notes.length ? (
          <ul className="mt-1 space-y-0.5" data-testid="running-now-notes">
            {m.notes.map(n => <li key={n} className="cc-text-meta font-mono text-gray-400">{n}</li>)}
          </ul>
        ) : null}
        {m.groups.length ? (
          <div data-testid="running-now">
            <Toolbar query={query} onQuery={onQuery} onAll={o => onAll(o, forest)} sr={sr} />
            {sr.active && !roots.length ? (
              <p className="mt-2 text-sm text-gray-300" data-testid="running-now-nomatch">{noMatchText(query.trim())}{' '}
                <button type="button" onClick={() => onQuery('')} data-testid="running-now-search-clear" className={`underline text-cyan-300 hover:text-white ${FOCUS}`}>Clear search</button>
              </p>
            ) : null}
            <ul id={LIST_ID} className="mt-1 divide-y divide-white/5" data-testid="running-now-section-list">
              {roots.map(r => <Node key={r.key} n={r} ctx={ctx} />)}
            </ul>
            {capped ? (
              <div className="mt-1 flex flex-wrap items-center gap-x-3 text-xs font-mono text-gray-400" data-testid="running-now-cap">
                <span>{capText(m.groups, m.items)}</span>
                <button type="button" aria-expanded={expanded} aria-controls={LIST_ID} onClick={onExpand} className="underline text-gray-300 hover:text-white" data-testid="running-now-show-all">
                  {expanded ? 'show fewer' : `show all ${m.groups.length}`}
                </button>
                <Link to={to(ACTIVE_ONLY.to)} className="underline">Runs, active only</Link>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  )
}

/* The Quiet runs strip of the Overview, from the SAME rows as the list above and the same rule (ds/runActivity.js): its quiet runs
   are exactly the list's idle / no-activity runs. Wording about activity only, never "stuck"; the stuck alerts are separate. */
export function QuietRunsView({ items, nowMs, to }) {
  const q = quietItems(items, nowMs)
  return (
    <div className="glass-card p-3 text-xs font-mono" data-testid="quiet-runs">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-bold text-white">Quiet runs</h3>
        <span className="text-gray-300" role="status" aria-live="polite" data-testid="quiet-runs-summary">{quietText(q.length, QUIET_MIN)}</span>
      </div>
      {q.length ? (
        <ul className="mt-1 space-y-0.5">
          {q.map(i => (
            <li key={i.id} className="cc-text-meta text-gray-400" data-testid="quiet-runs-row">
              <Link to={to(entityRoute('run', i.id))} title={i.id} className={`text-cyan-300 hover:underline ${FOCUS}`}>{String(i.id).slice(0, 8)}</Link>
              {' · '}{rowModel(i, nowMs, to).label} · {rowModel(i, nowMs, to).act.since}
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}

/* Overview, Today: the runs active now, ONE read polled while the section is mounted and the tab is visible: GET /api/eta/live
   (30 s; every run active in the last hour with its estimate, sub-agents with their parent) while the feature:run-eta capability
   is on, else GET /api/runs/running (15 s; root runs only, no estimates). An estimate that is switched off on this install
   switches to the second read. Shared mode waits for the shell's catalog context (nothing is asked before the mode is known);
   a principal without an org-wide read reads it only inside a workspace, where the read is the workspace's own. Fold choices
   are remembered per user and workspace (cc.runningNow.v2:<user>:<workspace>); the search is not remembered. */
export default function RunningNowSection({ quietFallback = null } = {}) {
  const gate = useOrgRead()
  const { excluded } = useCapability('feature:run-eta')
  const { pathname, search: qs } = useLocation()
  const inWs = !!parseWsPath(pathname)
  const to = useWsTo()
  const phaseGate = gate === 'wait' ? 'wait' : gate === 'limited' && !inWs ? 'limited' : 'ok'
  const selected = useMemo(() => clientsFromSearch(qs), [qs])
  const clients = useMemo(() => clientsParam(selected), [selected])
  const [etaOff, setEtaOff] = useState(false)
  const source = excluded || etaOff ? 'roots' : 'eta'
  const url = source === 'eta' ? ETA_URL : runningUrl(clients)
  const [res, setRes] = useState({ url: '', data: null, error: '' })   // tagged with the url it answers: another selection's list is never shown
  const [saved, setSaved] = useState(() => readFold(storage()))
  const [expanded, setExpanded] = useState(false)
  const nowMs = useNow(10000)
  usePolling(() => fetchJson(url).then(
    v => { if (source === 'eta' && v && v.unavailable && v.unavailable !== 'error') setEtaOff(true); setRes(c => keepIfSame(c, { url, data: v, error: '' })) },
    e => { setRes(c => ({ url, data: c.url === url ? c.data : null, error: errText(e) })); throw e },
  ), source === 'eta' ? LIST_POLL_MS : ROOTS_POLL_MS, [url], { enabled: phaseGate === 'ok' })
  const mine = res.url === url ? res : { data: null, error: '' }
  const view = phaseGate !== 'ok' ? { phase: phaseGate, data: null, error: '', source }
    : mine.data || mine.error ? { phase: 'ok', data: mine.data, error: mine.error, source } : { phase: 'loading', data: null, error: '', source }
  const count = !mine.data ? undefined : source === 'eta' ? (mine.data.unavailable ? undefined : filterClients(etaItems(mine.data), selected).length)   // the filtered count: badge, default fold and subtitle agree
    : typeof mine.data.count === 'number' ? mine.data.count : undefined
  const open = resolveOpen(saved, count)
  const onToggle = useCallback(() => { setSaved(!open); writeFold(storage(), !open) }, [open])
  const onExpand = useCallback(() => setExpanded(x => !x), [])
  const user = useStore((s) => s.user)
  const epoch = useStore((s) => s.scopeEpoch)   // a workspace change re-reads the remembered folds
  const key = foldKey(user && (user.username || user.sub), currentWorkspace())
  const [folds, setFolds] = useState(() => readFolds(storage(), key))
  useEffect(() => { setFolds(readFolds(storage(), key)) }, [key, epoch])
  const [query, setQuery] = useState('')
  const onFold = useCallback((k, o) => setFolds(f => { const nf = setOne(f, k, o); writeFolds(storage(), key, nf); return nf }), [key])
  const onAll = useCallback((o, forest) => setFolds(f => { const nf = setAll(forest, o, f); writeFolds(storage(), key, nf); return nf }), [key])
  const quiet = source === 'eta' && view.phase === 'ok' && mine.data && !mine.data.unavailable
    ? <QuietRunsView items={filterClients(etaItems(mine.data), selected)} nowMs={nowMs} to={to} /> : source === 'roots' ? quietFallback : null
  return <>
    <RunningNowView view={view} open={open} onToggle={onToggle} nowMs={nowMs} to={to} clients={source === 'eta' ? selected : []} expanded={expanded} onExpand={onExpand}
      query={query} onQuery={setQuery} folds={folds} onFold={onFold} onAll={onAll} />
    {quiet}
  </>
}
