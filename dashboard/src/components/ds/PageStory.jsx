import React from 'react'
import { storyModel } from '../../ds/pageStory'

const TONE = { ok: 'border-green-400/30', warn: 'border-amber-400/40', bad: 'border-red-400/40', info: 'border-cyan-400/30', plain: 'border-white/10' }

/* What happened here, how much, versus when: one headline from the page's own data (ds/pageStory.storyModel).
   Props: data, story(data) -> {text, tone, basis: measured|estimated, vs}, loading, error, noData (the honest reason when
   there is nothing, e.g. "No runs recorded in this workspace in 24 h"), children (actions under the line), testid.
   Static text, so no live region. HubHeadline stays for the merged hubs (plan ruling: alias until in-flight branches land). */
export default function PageStory({ data = null, story, loading = false, error = '', noData = '', children, testid = 'page-story' }) {
  const m = storyModel({ data, story, loading, error, noData })
  return (
    <div className={`rounded border ${TONE[m.tone] || TONE.plain} px-3 py-2 space-y-1`} data-testid={testid} data-state={m.state}>
      <div className={`text-sm ${m.state === 'story' ? 'text-gray-100' : 'text-gray-400'}`}>
        {m.text}
        {m.vs ? <span className="text-gray-500">{` (vs ${m.vs})`}</span> : null}
        {m.basis ? <span className="ml-2 text-[10px] font-mono uppercase text-gray-500">{m.basis}</span> : null}
      </div>
      {children ? <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono">{children}</div> : null}
    </div>
  )
}
