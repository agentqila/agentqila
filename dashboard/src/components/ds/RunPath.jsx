import React from 'react'
import { Link, useLocation } from 'react-router-dom'
import { buildTrail } from '../../ds/runPath'
import { parseWsPath } from '../../shell'
import { useExcludedMap } from '../../ds/capability'

/* Where this comes from: Workspace > Session > Root run > Sub-agent > this, root first (ds/runPath.js). Props: hops
   (root-first [{kind, id, ws, label, redacted}], e.g. from ancestryHops). A hop of another workspace shows
   "redacted (other workspace)"; past 8 hops the middle is "... n more". The last hop is this page. */
export default function RunPath({ hops = [] }) {
  const { pathname } = useLocation()
  const inWs = parseWsPath(pathname)
  const t = buildTrail(hops, { currentWs: inWs ? inWs.ws : '', excluded: useExcludedMap() })
  if (!t.items.length) return null
  const parts = []
  t.items.forEach((x, i) => {
    if (i === 1 && t.hidden) parts.push(<li key="more" className="text-gray-500">… {t.hidden} more</li>)
    const label = <><span className="text-gray-600">{x.kind}</span> {x.label}</>
    parts.push(
      <li key={i} data-testid="entity-link" data-kind={x.kind} className="font-mono">
        {x.current ? <span aria-current="page" className="text-gray-200">{label}</span>
          : x.href ? <Link to={x.href} className="text-gray-300 hover:text-cyan-300 hover:underline">{label}</Link>
            : <span className="text-gray-500" title={x.reason}>{label}</span>}
        {i === 0 && x.unknownParent ? <span className="text-gray-600" title="Its parent run was not found"> (parent unknown)</span> : null}
      </li>,
    )
  })
  return (
    <nav aria-label="Run path" data-testid="run-path">
      <ol className="flex flex-wrap items-center gap-x-2 text-[11px] [&>li+li]:before:content-['›'] [&>li+li]:before:mr-2 [&>li+li]:before:text-gray-600">{parts}</ol>
    </nav>
  )
}
