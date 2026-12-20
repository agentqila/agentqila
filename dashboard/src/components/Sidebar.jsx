import { useEffect, useRef, useState } from 'react'
import LiveUpdates from './ds/LiveUpdates'
import { NavLink, useLocation } from 'react-router-dom'
import { apiFetch } from '../api'
import { usePolling } from './ds/usePolling'
import NavIcon from './NavIcon'
import { useStore } from '../store'
import { areaFor, areasFor, navFor, NAV } from '../shell'
import { DEBUG_PATHS, pollState } from '../ds/debug'
import { debugItemVisible, heldBadge, navTarget, navActive } from '../ds/sidebarNav'
import { debugOnFrom } from '../ds/debugSetup'
import { badgeText } from '../ds/incidentsBoard'
import { openCount } from '../ds/actionCard'
import { actionsBadgeText, isActionsNav } from '../ds/actionsBadge'
import { BUNDLE_VERSION, footerLine, versionProblems } from '../versionInfo'
import { noDataText } from '../ds/capture/registry'
import { isPlanned } from '../ds/capture/planned'
import { usePlannedShown } from '../ds/capture/usePlanned'
import { navItemAllowed, useExcludedMap } from '../ds/capability'
import NavGroupFrame from './NavGroupFrame'
import { carvedOut } from '../shell'

// Application version, native core and build commit from GET /api/version; amber with a count when the page, the
// server, the core or the proxy disagree (the title lists what to do).
export function VersionFooter() {
  const [api, setApi] = useState(null)
  useEffect(() => {
    let live = true
    apiFetch('/api/version').then(r => (r.ok ? r.json() : null)).then(d => { if (live) setApi(d) }).catch(() => {})
    return () => { live = false }
  }, [])
  const problems = versionProblems(BUNDLE_VERSION, api)
  return (
    <div className="text-[10px] font-mono" title={problems.join('\n') || 'Page, server, core and proxy run one version'}>
      <span className={problems.length ? 'text-amber-400' : 'text-gray-700'}>{footerLine(BUNDLE_VERSION, api)}</span>
      {problems.length > 0 && <span className="ml-1 text-amber-400" aria-label="version mismatch">⚠ {problems.length}</span>}
    </div>
  )
}

// Held-request count for the Debug badge: the proxy's /v1/debug/paused through the dashboard (404 = debug mode off, no badge).
// 5 s while debug mode is on, 60 s otherwise; a failed poll keeps the last answer.
function useHeld(on) {
  const [h, setH] = useState({ state: 'off', paused: [] })
  const next = useRef(60000)
  // Paused while the tab is hidden; the cadence follows the answer (below); an error backs off.
  usePolling(async () => {
      next.current = 60000
      try {
        const r = await apiFetch(DEBUG_PATHS.paused, { keepSession: true })
        const state = pollState(r.status)
        let paused = []
        if (state === 'ok') { try { const d = await r.json(); paused = Array.isArray(d && d.paused) ? d.paused : [] } catch { paused = [] } ; next.current = 5000 }
        if (state !== 'ok' && on === true) next.current = 5000  // the sources say on: keep asking until the count answers
        setH({ state, paused })
      } catch (e) { throw e /* keep the last answer; the poller backs off */ }
  }, () => next.current, [on])
  return h
}

// Unresolved-incident count for the Incidents item. The server decides whether it shows (detector on and has history);
// off, still warming up, not allowed or unreachable: no badge. 60 s; a failed poll keeps the last answer.
function useIncidentBadge() {
  const [text, setText] = useState(null)
  usePolling(async () => {  // a failed poll keeps the last answer and backs off
    const r = await apiFetch('/api/incidents/summary', { keepSession: true })
    const d = r.ok ? await r.json() : null
    setText(badgeText(d))
  }, 60000, [])
  return text
}

// Open-action count for the Actions item (the server's `yours.actions`); zero, unreadable or unavailable: no badge.
function useActionsBadge() {
  const [text, setText] = useState(null)
  usePolling(async () => {
    const r = await apiFetch('/api/actions', { keepSession: true })
    const d = r.ok ? await r.json() : null
    setText(actionsBadgeText(openCount(d)))
  }, 60000, [])
  return text
}

const linkClass = ({ isActive }, compact) =>
  `flex items-center gap-3 px-5 ${compact ? 'py-1.5' : 'py-2'} text-[13px] transition-all ${
    isActive
      ? 'bg-cyan-500/10 text-cyan-400 border-r-2 border-cyan-400 font-semibold'
      : 'text-gray-500 hover:text-gray-300 hover:bg-white/3'
  }`

// `navSource`: which sidebar to draw (area -> sections); the default is the current one. A test passes NAV_LEGACY to prove the rollback shape.
export default function Sidebar({ navSource = NAV }) {
  const eventCount = useStore(s => s.eventCount)
  const ctx = useStore(s => s.catalogContext)
  const excluded = useExcludedMap()
  const sources = useStore(s => s.sources)
  const debugOn = debugOnFrom(sources)  // the proxy's state (Data sources); null = not known yet
  const held = useHeld(debugOn)
  const incidentBadge = useIncidentBadge()
  const actionsBadge = useActionsBadge()
  const plannedShown = usePlannedShown()
  const location = useLocation()
  const area = areaFor(location.pathname)

  return (
    <aside className="w-56 bg-[#0a0e17] border-r border-white/5 flex flex-col">
      {/* Brand */}
      <div className="px-5 py-5 border-b border-white/5">
        <div className="flex items-center gap-2">
          <div className="w-7 h-7 rounded-lg bg-gradient-to-br from-cyan-500 to-blue-600 flex items-center justify-center text-[10px] font-black text-white">AQ</div>
          <div>
            <h1 className="text-sm font-bold text-white tracking-tight">AgentQila</h1>
            <p className="text-[10px] text-gray-600 font-mono">Enterprise Platform</p>
          </div>
        </div>
      </div>

      {/* Areas: Dashboard, Catalog, Admin (admins only) */}
      <div className="flex border-b border-white/5" role="tablist" aria-label="Areas">
        {areasFor(ctx).map(a => (
          <NavLink key={a.id} to={a.to} role="tab" aria-selected={area === a.id} data-testid={`area-${a.id}`}
            className={`flex-1 text-center py-2 text-[11px] font-mono ${
              area === a.id ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}>
            {a.label}
          </NavLink>
        ))}
      </div>

      {/* Navigation for the area */}
      <nav className="flex-1 py-2 overflow-y-auto" aria-label="Main">
        {navFor(area, ctx, navSource).map(section => ({ ...section, items: section.items.filter(n => (!n.debugOnly || debugItemVisible(held.state, debugOn)) && navItemAllowed(n, excluded)) })).filter(section => section.items.length).map(section => (
          <NavGroupFrame key={section.section || 'main'} section={section} items={section.items}>
            {section.items.map(n => (n.disabled ? (
              // a disabled row stays in the tab order (role link, aria-disabled) and says why in an accessible description, not only on hover
              <span key={n.to} role="link" tabIndex={0} title={n.reason} aria-disabled="true" aria-describedby={`nav-why-${n.to.replace(/[^a-z0-9]/gi, '-')}`}
                className={`flex items-center gap-3 px-5 py-2 text-[13px] text-gray-700 cursor-not-allowed${n.child ? ' pl-10' : ''}`}>
                <span className="w-6 h-6 rounded flex items-center justify-center bg-white/5"><NavIcon code={n.icon} /></span>
                <span className="font-medium">{n.label}</span>
                <span id={`nav-why-${n.to.replace(/[^a-z0-9]/gi, '-')}`} className="sr-only">{n.reason}</span>
              </span>
            ) : (
              <NavLink key={n.to} to={navTarget(n, debugItemVisible(held.state, debugOn))} end={n.to === '/' || n.to === '/admin' || n.to === '/context-catalog'} title={n.title} data-testid={`nav-${n.to === '/' ? 'overview' : n.to.slice(1).replace(/[/]/g, '-')}`}
                className={(st) => `${linkClass(navActive(n, location.pathname) ? { ...st, isActive: true } : (st.isActive && carvedOut(n.to, location.pathname) ? { ...st, isActive: false } : st), section.defaultOpen)}${n.child ? ' pl-10 text-[12px]' : ''}`}>
                <span className="w-6 h-6 rounded flex items-center justify-center bg-white/5"><NavIcon code={n.icon} /></span>
                <span className="font-medium">{n.label}</span>
                {n.debugHeld && heldBadge(held.state, held.paused) ? (
                  <span className="ml-auto px-1.5 py-0.5 rounded border border-amber-400/40 text-[10px] font-mono text-amber-300"
                    title="Requests the proxy is holding for debug" data-testid="held-badge">{heldBadge(held.state, held.paused)}</span>
                ) : null}
                {incidentBadge && /\/incidents$/.test(n.to) ? (
                  <span className="ml-auto px-1.5 py-0.5 rounded border border-red-400/40 text-[10px] font-mono text-red-300"
                    title="Unresolved incidents (the detector is on)" data-testid="incidents-badge">{incidentBadge}</span>
                ) : null}
                {actionsBadge && isActionsNav(n.to) ? (
                  <span className="ml-auto px-1.5 py-0.5 rounded border border-cyan-400/40 cc-text-label font-mono text-cyan-300"
                    title="Open actions that are yours" aria-label={`${actionsBadge} open actions`} data-testid="actions-badge">{actionsBadge}</span>
                ) : null}
                {n.badgeNoData && (!isPlanned(n.badgeNoData) || plannedShown) ? (
                  <span className="ml-auto px-1.5 py-0.5 rounded border border-white/10 text-[10px] font-mono text-gray-600" data-testid="nav-no-data" data-capture-id={n.badgeNoData}
                    title={`No data available. ${noDataText(n.badgeNoData).why}`}>n/a</span>
                ) : null}
              </NavLink>
            )))}
          </NavGroupFrame>
        ))}
      </nav>

      {/* Status footer */}
      <div className="px-5 py-3 border-t border-white/5 space-y-2">
        <div className="flex items-center justify-between">
          <LiveUpdates />
          <span className="text-[10px] text-gray-700 font-mono tabular-nums">{eventCount} events</span>
        </div>
        <VersionFooter />
      </div>
    </aside>
  )
}
