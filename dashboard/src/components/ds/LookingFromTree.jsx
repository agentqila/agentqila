import React from 'react'
import { Link, useLocation } from 'react-router-dom'
import { lookingFromSearch } from '../../ds/orgTree'

// "Looking at: <level>" on a full page (Control tower, Cost) that was opened from a node of the Organization tree (the tab's "Open full page" link
// carries ?looking=<level>). Same chip style as the tree's own "Looking at" chip; nothing is stored.
export default function LookingFromTree() {
  const { search } = useLocation()
  const text = lookingFromSearch(search)
  if (!text) return null
  return (
    <p role="status" className="flex items-center gap-2 text-xs rounded border border-cyan-400/30 bg-cyan-400/10 px-2 py-1 text-cyan-200 w-fit" data-testid="looking-from-tree">
      <span>{text}</span>
      <Link to="/account/organization" className="underline focus:outline-none focus-visible:ring-1 focus-visible:ring-cyan-400 rounded">Back to the Organization tree</Link>
    </p>
  )
}
