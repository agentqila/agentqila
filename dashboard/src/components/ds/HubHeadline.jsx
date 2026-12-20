import React from 'react'
import { Link } from 'react-router-dom'
import { tabHref } from '../../ds/pageTabs'
import { useWsTo } from './useHubBase'

const TONE = { ok: 'border-green-400/30', warn: 'border-amber-400/40', bad: 'border-red-400/40', info: 'border-cyan-400/30', plain: 'border-white/25' }

/* The story + action line above a merged page's tabs. `actions`: [{label, tab}] open a tab of this page; `links`: [{label, to}] go to a
   page already prefixed for the workspace (an item of the answer, such as the worst run); `seeAlso`:
   [{label, to}] link to another page (a /w/<workspace> prefix is added in a workspace). Added on top; never replaces a body. */
export default function HubHeadline({ testid, text, tone = 'plain', base, defaultTab, actions = [], links = [], seeAlso = [] }) {
  // Static text, so no live region: it would announce on every load. Only actions whose tab is shown are passed in.
  const ws = useWsTo()
  return (
    <div className={`rounded border ${TONE[tone] || TONE.plain} px-3 py-2 space-y-1`} data-testid={testid}>
      <div className="text-sm text-gray-100" data-testid={`${testid}-text`}>{text}</div>
      {(actions.length || links.length || seeAlso.length) ? (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono">
          {actions.map((a) => <Link key={a.tab} to={tabHref({ mode: 'path', base, id: a.tab, defaultId: defaultTab })} className="text-cyan-300 hover:underline" data-testid={`${testid}-action-${a.tab}`}>{a.label} →</Link>)}
          {links.map((a) => <Link key={a.to} to={a.to} className="text-cyan-300 hover:underline">{a.label} →</Link>)}
          {seeAlso.map((a) => <Link key={a.to} to={ws(a.to)} className="text-gray-400 hover:text-white hover:underline">See also: {a.label}</Link>)}
        </div>
      ) : null}
    </div>
  )
}
