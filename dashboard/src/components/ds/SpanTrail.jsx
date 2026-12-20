import { Link } from 'react-router-dom'
import { kindInfo } from '../../ds/spanTree'

/* Where a span sits (conversation › run › agent › tool) and what is below it. Each crumb and child links to its span page.
   Kind is an icon plus its word. Text is 12px or larger. */

export function SpanBreadcrumb({ crumbs, truncated }) {
  if (!crumbs || crumbs.length === 0) return null
  return (
    <nav aria-label="Span path" data-testid="span-breadcrumb" className="flex flex-wrap items-center gap-1 text-xs text-gray-400">
      {truncated && <span title="The path is longer than the ancestors shown">… ›</span>}
      {crumbs.map((c, i) => {
        const k = kindInfo(c.kind)
        const label = <><span aria-hidden="true">{k.icon}</span> <span className="font-semibold">{k.label}</span> {c.name}</>
        return (
          <span key={c.span_id} className="flex items-center gap-1">
            {i > 0 && <span aria-hidden="true">›</span>}
            {c.current
              ? <span aria-current="page" className="text-white" data-testid={`span-crumb-${c.span_id}`}>{label}</span>
              : <Link to={`/span/${c.span_id}`} className="hover:text-white hover:underline" data-testid={`span-crumb-${c.span_id}`}>{label}</Link>}
          </span>
        )
      })}
    </nav>
  )
}

export function SpanChildren({ node }) {
  const kids = (node && node.children) || []
  return (
    <div className="bg-cc-surface rounded-xl border border-cc-border" data-testid="span-children">
      <div className="px-4 py-3 border-b border-cc-border">
        <h3 className="text-sm font-semibold text-gray-400">Children</h3>
      </div>
      <div className="p-3">
        {kids.length === 0 ? (
          <div className="text-xs text-gray-600 py-2">No child spans</div>
        ) : (
          <ul className="space-y-1">
            {kids.map(c => {
              const k = kindInfo(c.kind)
              return (
                <li key={c.span_id}>
                  <Link to={`/span/${c.span_id}`} data-testid={`span-child-${c.span_id}`}
                    className="flex items-center gap-2 px-2 py-1 rounded text-xs text-gray-300 hover:bg-white/5">
                    <span aria-hidden="true" className="text-gray-400">{k.icon}</span>
                    <span className="font-semibold text-gray-400">{k.label}</span>
                    <span className="truncate">{c.name}</span>
                    {c.child_count > 0 && <span className="ml-auto px-1.5 rounded-full bg-cc-surface-2 text-gray-400" title={`${c.child_count} child spans`}>{c.child_count}</span>}
                  </Link>
                </li>
              )
            })}
          </ul>
        )}
        {node && node.has_more && <div className="text-xs text-gray-500 pt-2">{`Showing the first ${kids.length} of ${node.child_count} children.`}</div>}
      </div>
    </div>
  )
}
