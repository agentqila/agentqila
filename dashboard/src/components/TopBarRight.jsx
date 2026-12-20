import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { clearAuth } from '../api'
import { useStore } from '../store'
import HoverTip from './ds/HoverTip'
import PageSearch, { useSearchHotkey } from './PageSearch'
import SourcesChip from './ds/SourcesChip'
import ModeToggle from '../shell-modern/ModeToggle'
import AlertBell from './ds/AlertBell'
import { clockLabel, eventBadge, eventsLabel, userLabel } from '../ds/topBar'

const FOCUS = 'focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400'

// The user chip with its menu: notices (a dot when there are any, e.g. "1 token expires in 5 days") and sign-out.
// Avatar only below 1600 px (name and role in the tooltip and accessible name); the name from 1600, the role badge from 1800.
export function UserMenu({ user, notices }) {
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', away)
    return () => document.removeEventListener('mousedown', away)
  }, [open])
  const list = notices || []
  const who = userLabel(user)
  const noticeText = list.length > 0 ? `, ${list.length} notice${list.length > 1 ? 's' : ''}` : ''
  return (
    <div className="relative shrink-0" ref={box}>
      <HoverTip tip={`${who}${noticeText}`}>
        <button type="button" data-testid="user-menu" onClick={() => setOpen(o => !o)} aria-haspopup="menu" aria-expanded={open}
          aria-label={`Account menu: ${who}${noticeText}`}
          className={`flex items-center gap-1.5 px-1.5 h-7 rounded-lg bg-white/3 hover:bg-white/5 whitespace-nowrap ${FOCUS}`}>
          <span className="relative w-5 h-5 rounded-full bg-cyan-500/20 flex items-center justify-center cc-text-label font-bold text-cyan-400">
            {(user?.username || 'U')[0].toUpperCase()}
            {list.length > 0 && <span data-testid="notice-dot" aria-hidden="true"
              className="absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full bg-amber-400 ring-2 ring-[#0a0e17]" />}
          </span>
          <span className="hidden min-[1600px]:inline cc-text-meta text-gray-400 font-mono truncate max-w-[9rem]">{user?.username || 'user'}</span>
          <span className="hidden min-[1800px]:inline-flex"><span className="badge badge-info cc-text-label">{user?.role || 'viewer'}</span></span>
          <span className="text-gray-600 cc-text-meta" aria-hidden="true">▾</span>
        </button>
      </HoverTip>
      {open && (
        <div role="menu" className="absolute right-0 mt-1 w-64 rounded-lg border border-white/10 bg-[#0d1117] shadow-2xl z-50 py-1">
          <div className="px-3 py-1.5 cc-text-meta font-mono text-gray-500 border-b border-white/5 mb-1">{who}</div>
          {list.map(n => (
            <Link key={n.id || n.text} to={n.to} role="menuitem" onClick={() => setOpen(false)} data-testid="notice"
              className="block px-3 py-2 text-xs text-amber-300 hover:bg-white/5">{n.text}</Link>
          ))}
          {list.length > 0 && <div className="my-1 border-t border-white/5" />}
          <Link to="/profile" role="menuitem" onClick={() => setOpen(false)} data-testid="menu-profile"
            className="block px-3 py-1.5 text-xs text-gray-300 hover:bg-white/5">Profile</Link>
          <button type="button" role="menuitem" onClick={() => { clearAuth(); window.location.reload() }}
            className="w-full text-left px-3 py-1.5 text-xs text-gray-400 hover:bg-white/5 hover:text-red-400">Sign out</button>
        </div>
      )}
    </div>
  )
}

// The events count as a pulse icon with a numeric badge; the full count is the tooltip and accessible name.
function EventsIcon({ count }) {
  const label = eventsLabel(count)
  const badge = eventBadge(count)
  return (
    <HoverTip tip={`${label} received on this page`}>
      <span role="img" tabIndex={0} aria-label={`${label} received on this page`} data-testid="events-count"
        className={`relative flex items-center justify-center w-7 h-7 rounded-lg text-gray-500 ${FOCUS}`}>
        <svg aria-hidden="true" viewBox="0 0 16 16" className="w-4 h-4" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round">
          <path d="M1 8h3l2-5 4 10 2-5h3" />
        </svg>
        {badge && <span aria-hidden="true" className="absolute -top-1 -right-1.5 min-w-[1rem] h-4 px-1 rounded-full bg-cyan-500/20 text-cyan-300 cc-text-label font-mono leading-4 text-center tabular-nums">{badge}</span>}
      </span>
    </HoverTip>
  )
}

// The clock (local header): the time as text from 1600 px, a clock icon below; the time is always in the tooltip and name.
function Clock() {
  const [time, setTime] = useState(new Date())
  useEffect(() => {
    const interval = setInterval(() => setTime(new Date()), 1000)
    return () => clearInterval(interval)
  }, [])
  const text = clockLabel(time)
  return (
    <HoverTip tip={text}>
      <span role="img" tabIndex={0} aria-label={text} data-testid="header-clock"
        className={`flex items-center justify-center h-7 min-w-[1.75rem] rounded-lg text-gray-500 ${FOCUS}`}>
        <svg aria-hidden="true" viewBox="0 0 16 16" className="w-4 h-4 min-[1600px]:hidden" fill="none" stroke="currentColor" strokeWidth="1.4">
          <circle cx="8" cy="8" r="6" /><path d="M8 4.5V8l2.5 1.5" />
        </svg>
        <span aria-hidden="true" className="hidden min-[1600px]:inline cc-text-meta font-mono tabular-nums text-gray-600">{time.toLocaleTimeString()}</span>
      </span>
    </HoverTip>
  )
}

/* The right-hand cluster shared by the shared-mode TopBar and the local-mode Header: [leading], search (icon below
   1400 px, a field above; Ctrl+K), [clock], events, data sources, user menu, then children (the LiveUpdates indicator,
   which each bar renders itself). One fixed-size, non-wrapping row. */
export default function TopBarRight({ leading = null, clock = false, sourcesTo = '/connect/sources', user, notices, children }) {
  const eventCount = useStore(s => s.eventCount)
  const [searchOpen, setSearchOpen] = useState(false)
  useSearchHotkey(setSearchOpen)
  return (
    <div className="flex flex-nowrap items-center gap-2 shrink-0" data-testid="top-bar-right">
      {leading}
      <HoverTip tip="Search pages (Ctrl+K)">
          <button type="button" onClick={() => setSearchOpen(!searchOpen)} aria-label="Search pages (Ctrl+K)" aria-keyshortcuts="Control+K"
            data-testid="search-button"
            className={`flex items-center gap-2 h-7 px-2 min-[1400px]:px-3 rounded-lg bg-white/3 border border-white/5 hover:border-white/10 transition-colors ${FOCUS}`}>
            <svg aria-hidden="true" viewBox="0 0 16 16" className="w-3.5 h-3.5 text-gray-500" fill="none" stroke="currentColor" strokeWidth="1.5">
              <circle cx="7" cy="7" r="4.5" /><path d="M10.5 10.5L14 14" />
            </svg>
            <span className="hidden min-[1400px]:inline text-gray-600 text-xs">Search...</span>
            <kbd className="hidden min-[1400px]:inline cc-text-label text-gray-600 bg-white/5 px-1.5 py-0.5 rounded font-mono">Ctrl+K</kbd>
          </button>
        </HoverTip>
      {clock && <Clock />}
      <EventsIcon count={eventCount} />
      <SourcesChip compact to={sourcesTo} />
      <ModeToggle />
      <AlertBell />
      <UserMenu user={user} notices={notices} />
      {children}
      {searchOpen && <PageSearch setSearchOpen={setSearchOpen} />}
    </div>
  )
}
