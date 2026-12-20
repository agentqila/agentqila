import React from 'react'
import { Link } from 'react-router-dom'
import Guide from './Guide'
import { Sparkline } from './Sparkline'

/* The one figure tile of the dashboard. Every tile renders the same slots in the same order, so tiles side by side line up:
   label (small caps, with an optional badge) / value (tabular figures) / sub (wraps inside the tile; takes the spare height so
   the rows below sit at the bottom of every tile of a row) / trend (its own row) / breakdown / extra / footer (link, guide).
   Empty slots are rendered empty (data-slot marks each), so the child structure never differs from tile to tile.
   Props: label (text or node); value; sub (small line); tone (text colour class for the value); badge (node, e.g. a text pill);
   trend ({values:number[], higherIsBetter?}: sparkline + a reading whose arrow is the DIRECTION of the numbers and whose colour
   and 'better'/'worse' word are the sentiment, or 'needs data'); guide (props of <Guide>); view ({to, label?}: a "View data"
   link to the page that holds the figures behind the tile); breakdown ([{label, value, to?, node?, note?}]: rows under the
   figure in one two-column grid: label left, figure right-aligned; `node` replaces the value, e.g. a No data marker, and `note`
   is a visible line under the row, e.g. its reason); testid; attrs, or any other prop (extra attributes of the tile: data-*, role,
   aria-label, title); children (extra content). The tile never uses colour alone: states are words. */
/* Only data-* and aria-* props reach the DOM; any other prop is ignored. */
const pickAttrs = (o) => Object.fromEntries(Object.entries(o).filter(([k]) => k.startsWith('data-') || k.startsWith('aria-')))

export default function StatTile({ label, value, sub, tone = 'text-white', badge, trend, guide, view, breakdown, testid, attrs, children, role, title, ...rest }) {
  const rows = Array.isArray(breakdown) ? breakdown : []
  return (
    <div className="glass-card p-4 flex flex-col min-w-0 h-full" data-testid={testid} {...(attrs || {})} {...pickAttrs(rest)} role={role} title={title}>
      <div className="flex items-center justify-between gap-2 min-h-[1.25rem]" data-slot="label">
        <div className="cc-text-meta uppercase tracking-wider text-gray-400 font-mono min-w-0 break-words">{label}</div>
        {badge || null}
      </div>
      <div className={`text-xl font-bold mt-1 font-mono tabular-nums break-words ${tone}`} data-slot="value">{value}</div>
      <div className="cc-text-meta text-gray-400 mt-1 font-mono break-words flex-1" data-slot="sub">{sub || null}</div>
      <div data-slot="trend">{trend !== undefined ? <Sparkline values={trend && trend.values} higherIsBetter={trend ? trend.higherIsBetter : true} /> : null}</div>
      <div data-slot="breakdown">
        {rows.length ? (
          <dl className="mt-2 grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-0.5 cc-text-meta font-mono text-gray-400" data-testid="tile-breakdown">
            {rows.map((r) => (
              <div key={r.label} className="contents">
                <dt className="text-gray-400 break-words min-w-0">{r.label}</dt>
                <dd className="text-gray-300 text-right tabular-nums whitespace-nowrap">{r.node ? r.node : r.to ? <Link to={r.to} className="hover:text-cyan-300 hover:underline">{r.value}</Link> : r.value}</dd>
                {r.note ? <dd className="col-span-2 text-gray-400 break-words">{r.note}</dd> : null}
              </div>
            ))}
          </dl>
        ) : null}
      </div>
      <div data-slot="extra">{children}</div>
      <div data-slot="footer">
        {view && view.to ? <Link to={view.to} className="mt-2 inline-block cc-text-meta font-mono text-cyan-300 hover:underline" data-testid="tile-view-data">{view.label || 'View data'} →</Link> : null}
        {guide ? <Guide {...guide} /> : null}
      </div>
    </div>
  )
}
