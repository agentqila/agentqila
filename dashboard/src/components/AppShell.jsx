import { useRef } from 'react'
import LiveUpdates from './ds/LiveUpdates'
import NavIcon from './NavIcon'
import { NavLink, useLocation } from 'react-router-dom'
import { navItemAllowed, useExcludedMap } from '../ds/capability'
import NavGroupFrame from './NavGroupFrame'
import { useStore } from '../store'
import { VersionFooter } from './Sidebar'
import DebugBanner from './DebugBanner'
import NavFrame, { MAIN_ID } from './ds/NavFrame'
import SidebarResizer, { useSidebarWidth } from './ds/SidebarResizer'
import { debugOnFrom } from '../ds/debugSetup'
import { navTarget, navActive } from '../ds/sidebarNav'
import { carvedOut, rowIsExact } from '../shell'
import ClassicScopeSidebar from './ClassicScopeSidebar'

const linkClass = ({ isActive }, compact) =>
  `flex items-center gap-3 px-5 ${compact ? 'py-1.5' : 'py-2'} text-[13px] transition-all ${
    isActive
      ? 'bg-cyan-500/10 text-cyan-400 border-r-2 border-cyan-400 font-semibold'
      : 'text-gray-500 hover:text-gray-300 hover:bg-white/3'
  }`

// One sidebar section (NavGroupFrame draws the group). An entry is left out when the capability policy excludes every tab of its page
// (ds/capability.js navItemAllowed), as the local sidebar does.
function NavSection({ section, end }) {
  const excluded = useExcludedMap()
  const { pathname } = useLocation()
  const debugOn = debugOnFrom(useStore(s => s.sources)) === true  // the Debug row opens Setup while debug mode is off
  const items = section.items.filter(i => !i.hidden && navItemAllowed(i, excluded))
  return (
    <NavGroupFrame section={section} items={items}>
      {items.map(n => (
        <NavLink key={n.to} to={navTarget(n, debugOn)} end={end(n.to)} title={n.title} className={(st) => `${linkClass(navActive(n, pathname) ? { ...st, isActive: true } : (st.isActive && carvedOut(n.to, pathname) ? { ...st, isActive: false } : st), section.defaultOpen)}${n.child ? ' pl-10 text-[12px]' : ''}`}>
          <span className="w-6 h-6 rounded flex items-center justify-center bg-white/5"><NavIcon code={n.icon} /></span>
          <span className="font-medium">{n.label}</span>
        </NavLink>
      ))}
    </NavGroupFrame>
  )
}

// The shell of the workspace pages and the Account console (spec 8; Layout stays for local mode). area: the open
// area id; areas: [{id, label, to}] tabs above the navigation; nav: [{section, items: [{to, label, icon, hidden}]}];
// topBar: the TopBar element. R1 pages render inside it unchanged.
export default function AppShell({ area, areas, nav, topBar, children }) {
  const eventCount = useStore(s => s.eventCount)
  const asideRef = useRef(null)
  const sbw = useSidebarWidth(224, asideRef)
  const all = (nav || []).flatMap(s => s.items.filter(i => !i.hidden))
  // An item is exact-match when another item lives below it (the Overview at /w/<ws> must not light up everywhere).
  const end = to => rowIsExact(all, to)
  return (
    <div className="flex flex-col md:flex-row h-screen">
      <NavFrame brand={area === 'account' ? 'Admin console' : undefined}>
      <aside ref={asideRef} className="cc-sb-w relative bg-[#0a0e17] border-r border-white/5 flex flex-col" data-testid={`shell-${area}`}>
        <div className="px-5 py-5 border-b border-white/5">
          <div className="flex items-center gap-2">
            <div className="w-7 h-7 rounded-lg bg-gradient-to-br from-cyan-500 to-blue-600 flex items-center justify-center text-[10px] font-black text-white">AQ</div>
            <div>
              <h1 className="text-sm font-bold text-white tracking-tight">AgentQila</h1>
              <p className="text-[10px] text-gray-600 font-mono">{area === 'account' ? 'Admin console' : 'Enterprise Platform'}</p>
            </div>
          </div>
        </div>
        {areas && areas.length > 1 && (
          <div className="flex border-b border-white/5" role="tablist" aria-label="Areas">
            {areas.map(a => (
              <NavLink key={a.id} to={a.to} role="tab" aria-selected={area === a.id} data-testid={`area-${a.id}`}
                className={`flex-1 text-center py-2 text-[11px] font-mono ${
                  area === a.id ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}>
                {a.label}
              </NavLink>
            ))}
          </div>
        )}
        <nav className="flex-1 py-2 overflow-y-auto" aria-label="Main">
          {/* the scope tree when the organization has one (departments or several workspaces); otherwise, and while it loads, the flat menu exactly as before */}
          <ClassicScopeSidebar area={area} areas={areas} nav={nav} workspace={topBar && topBar.props ? topBar.props.workspace : null}
            fallback={(nav || []).map(section => <NavSection key={section.section || 'main'} section={section} end={end} />)} />
        </nav>
        <div className="px-5 py-3 border-t border-white/5 space-y-2">
          <div className="flex items-center justify-between">
            <LiveUpdates />
            <span className="text-[10px] text-gray-700 font-mono tabular-nums">{eventCount} events</span>
          </div>
          <VersionFooter />
        </div>
        <SidebarResizer {...sbw} edgeRef={asideRef} />
      </aside>
      </NavFrame>
      <div className="flex-1 flex flex-col overflow-hidden">
        {topBar}
        <DebugBanner />
        <main id={MAIN_ID} tabIndex={-1} className="flex-1 overflow-y-auto p-6 bg-cc-bg">
          {children}
        </main>
      </div>
    </div>
  )
}
