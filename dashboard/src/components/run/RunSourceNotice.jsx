import React from 'react'
import { noticeFor } from '../../ds/runSource'

/* Top of every run tab: where this run came in and what it does not carry, with the cause. The list is the server's
   (run_source.not_carried, only facts absent for this run). When the open tab's data is empty because of the source,
   its entries are the explanation: this is never a blank panel. */
export default function RunSourceNotice({ src, tab }) {
  const n = noticeFor(src, tab)
  if (!n.show) return null
  return (
    <div className="rounded border border-white/10 bg-white/5 px-3 py-2 cc-text-label font-mono text-gray-300 space-y-1" role="note" data-testid="run-source-notice" data-tab={tab}>
      <div>{n.title}</div>
      {n.items.length ? (
        <ul className="space-y-0.5" data-testid="run-source-missing">
          {n.items.map((e, i) => (
            <li key={`${e.surface}-${i}`} data-reason={e.reason}>
              <span className="text-gray-100">{e.what}</span>{tab === 'overview' ? <span className="text-gray-500"> ({e.surface})</span> : null}: {e.why}{' '}
              <span className="text-gray-500">[{e.reasonLabel}]</span>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}
