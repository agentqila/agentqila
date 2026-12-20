import React from 'react'
import { Link } from 'react-router-dom'
import { useExcludedMap } from '../../ds/capability'
import { useWsTo } from '../ds/useHubBase'
import { runViewList, classicLinks, activeViewId } from '../../ds/runViews'

/* (The row of view buttons was removed: the run page's tab bar already holds every view, so it was a second copy of the same
   navigation. What is left is the classic version of the open view.) Formerly the "Views" strip of a run page: the pages that answer a question about THIS run, one click each (they open the run's own tabs, so
   the run is already chosen), and the classic version of the open view. Links, not a second tablist: the tab bar below stays the
   one tablist of the page; the open view is marked with aria-current. Rendered for a valid run id only. */
export default function RunViews({ runId, tab, view = '', classicSpanId = '', requestId = '', keep = {} }) {
  const ws = useWsTo()
  const excluded = useExcludedMap()
  const views = runViewList({ runId, tab, view, excluded, ws, keep })
  if (!views.length) return null
  const open = activeViewId(tab, view)
  const classic = classicLinks(open, { runId, classicSpanId, requestId })
  if (!classic.length) return null
  return (
    <nav aria-label="Views of this run" data-testid="run-views" className="space-y-1">
      {classic.length ? (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] font-mono text-gray-500" data-testid="run-view-classic">
          {classic.map((c) => (
            <span key={c.to}><Link to={ws(c.to)} className="text-cyan-300 hover:underline">{c.label}</Link>{c.note ? <span> {c.note}</span> : null}</span>
          ))}
        </div>
      ) : null}
    </nav>
  )
}
