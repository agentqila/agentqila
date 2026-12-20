import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { alertsSnapshot, ago, clearAlerts, getAlerts, installAlertLog, markAllRead, subscribeAlerts, unreadCount, worstUnread } from '../../ds/alertLog'

installAlertLog()   // the log starts with the first import, so no toast is missed before the bell mounts

const BELL = 'M12 3a6 6 0 0 0-6 6v3.5L4 16h16l-2-3.5V9a6 6 0 0 0-6-6zM10 19a2 2 0 0 0 4 0'
const MARK = { error: '✕', warning: '⚠', success: '✓', info: 'ℹ' }

/** The alert log at the top right: a bell with the unread count; opened it lists every alert of this session (newest first), with Clear.
 *  `modern`: the modern shell's classes (mx-*), else the classic Tailwind look. */
export default function AlertBell({ modern = false }) {
  useSyncExternalStore(subscribeAlerts, alertsSnapshot, alertsSnapshot)
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  const list = getAlerts()
  const unread = unreadCount()
  const worst = worstUnread()
  useEffect(() => {
    if (!open) return undefined
    const away = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = (e) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away)
    document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])
  const toggle = () => { setOpen(o => { if (!o) markAllRead(); return !o }) }
  const label = unread ? `Alerts, ${unread} new` : 'Alerts'
  return (
    <div className={modern ? 'mx-alerts' : 'relative shrink-0'} ref={box} data-testid="alert-bell">
      <button type="button" onClick={toggle} aria-haspopup="dialog" aria-expanded={open} aria-label={label} title={label} data-testid="alert-bell-button"
        className={modern ? 'mx-iconbtn' : 'relative flex items-center justify-center w-7 h-7 rounded-lg text-gray-400 hover:text-gray-200 hover:bg-white/5 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400'}>
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={BELL} /></svg>
        {unread > 0 && (
          <span data-testid="alert-badge" aria-hidden="true"
            className={modern ? `mx-alert-badge ${worst || 'info'}` : `absolute -top-1 -right-1.5 min-w-[1rem] h-4 px-1 rounded-full cc-text-label font-mono leading-4 text-center tabular-nums ${worst === 'error' ? 'bg-red-500/80 text-white' : worst === 'warning' ? 'bg-amber-400 text-black' : 'bg-cyan-500/30 text-cyan-200'}`}>
            {unread > 9 ? '9+' : unread}
          </span>
        )}
      </button>
      {open && (
        <div role="dialog" aria-label="Alert log" data-testid="alert-panel"
          className={modern ? 'mx-alerts-panel' : 'absolute right-0 mt-1 w-80 max-w-[calc(100vw-2rem)] rounded-lg border border-white/10 bg-[#0d1117] shadow-2xl z-50'}>
          <div className={modern ? 'mx-alerts-head' : 'flex items-center justify-between px-3 py-2 border-b border-white/5'}>
            <b className={modern ? '' : 'text-xs text-gray-200'}>Alerts</b>
            <button type="button" onClick={clearAlerts} disabled={!list.length} data-testid="alert-clear"
              className={modern ? 'mx-alerts-clear' : 'text-xs text-gray-400 hover:text-gray-200 disabled:opacity-40'}>Clear</button>
          </div>
          {list.length === 0 ? (
            <p className={modern ? 'mx-alerts-empty' : 'px-3 py-4 text-xs text-gray-500'} data-testid="alert-empty">No alerts in this session.</p>
          ) : (
            <ul className={modern ? 'mx-alerts-list' : 'max-h-96 overflow-y-auto py-1'} data-testid="alert-list">
              {list.map(a => (
                <li key={a.id} data-testid="alert-item" data-type={a.type}
                  className={modern ? `mx-alert-item ${a.type}` : `px-3 py-2 text-xs border-b border-white/5 last:border-0 flex gap-2 ${a.type === 'error' ? 'text-red-300' : a.type === 'warning' ? 'text-amber-300' : a.type === 'success' ? 'text-green-300' : 'text-cyan-200'}`}>
                  <span aria-hidden="true">{MARK[a.type]}</span>
                  <span className={modern ? 'mx-alert-msg' : 'flex-1 min-w-0 break-words'}>{a.message}<small className={modern ? 'mx-alert-when' : 'block text-gray-600 mt-0.5'}>{ago(a.at)}</small></span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  )
}
