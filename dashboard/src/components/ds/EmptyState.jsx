import { Link } from 'react-router-dom'

// A friendly "nothing here" with an optional next step ({label, to} or {label, onClick}).
export default function EmptyState({ title, body, action, testid = 'empty-state' }) {
  const cls = 'inline-block mt-3 px-3 py-1.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-300 text-xs font-mono hover:bg-cyan-500/25'
  return (
    <div className="rounded-lg border border-dashed border-white/10 px-6 py-10 text-center" data-testid={testid}>
      <div className="text-sm font-semibold text-gray-300">{title}</div>
      {body && <div className="mt-1 text-xs text-gray-500">{body}</div>}
      {action && (action.to
        ? <Link to={action.to} className={cls}>{action.label}</Link>
        : <button type="button" onClick={action.onClick} className={cls}>{action.label}</button>)}
    </div>
  )
}
