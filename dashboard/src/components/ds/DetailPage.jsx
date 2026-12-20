import { Link } from 'react-router-dom'
import StatusBadge from './StatusBadge'

// One object's page (spec 8): a title with badges, an action bar and tabs. The active tab comes from the URL
// (`tab`, from `/:tab`); tabTo(id) gives each tab's link. badges: [{status, label}] or React nodes.
export default function DetailPage({ title, subtitle, badges, actions, tabs, tab, tabTo, testid, children }) {
  const list = tabs || []
  const active = list.find(t => t.id === tab) || list[0]
  return (
    <div className="space-y-4" data-testid={testid}>
      <div className="flex items-start justify-between gap-4">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-bold text-white">{title}</h1>
            {(badges || []).map((b, i) => (b && b.status !== undefined ? <StatusBadge key={i} {...b} /> : <span key={i}>{b}</span>))}
          </div>
          {subtitle && <div className="text-[11px] text-gray-500 font-mono mt-0.5">{subtitle}</div>}
        </div>
        {actions && actions.length > 0 && (
          <div className="flex gap-2 shrink-0">
            {actions.filter(Boolean).map(a => (
              <button key={a.label} type="button" onClick={a.onClick} disabled={a.disabled}
                className={`px-3 py-1.5 rounded text-xs font-mono disabled:opacity-40 ${a.danger
                  ? 'bg-red-500/10 border border-red-500/20 text-red-300 hover:bg-red-500/20'
                  : 'bg-white/5 border border-white/10 text-gray-300 hover:border-white/20'}`}>
                {a.label}
              </button>
            ))}
          </div>
        )}
      </div>
      {list.length > 1 && (
        <div className="flex gap-1 border-b border-white/5" role="tablist">
          {list.map(t => (
            <Link key={t.id} to={tabTo ? tabTo(t.id) : '#'} role="tab" aria-selected={active && active.id === t.id}
              data-testid={`tab-${t.id}`}
              className={`px-3 py-2 text-xs font-mono -mb-px ${active && active.id === t.id
                ? 'text-cyan-400 border-b-2 border-cyan-400' : 'text-gray-500 hover:text-gray-300'}`}>
              {t.label}
            </Link>
          ))}
        </div>
      )}
      {active && active.render ? active.render() : children}
    </div>
  )
}
