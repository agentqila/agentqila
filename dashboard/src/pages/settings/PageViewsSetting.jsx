import React, { useEffect, useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { DisabledAction, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { setPageViewsEnabled } from '../../ds/pageViews'

// The page-view counter switch (plan section 9, org setting usage.page_views, off by default). Counts of page opens per day,
// nothing else: no user, session, address, run id, content or timing is stored.
export default function PageViewsSetting() {
  const isAdmin = useIsAdmin()
  const [on, setOn] = useState(null)
  const [msg, setMsg] = useState('')
  useEffect(() => {
    let live = true
    apiFetch('/api/usage/settings', { keepSession: true }).then(r => (r.ok ? r.json() : null)).then(d => { if (live) setOn(d ? !!d.page_views : false) }).catch(() => { if (live) setOn(false) })
    return () => { live = false }
  }, [])
  async function flip() {
    setMsg('')
    try {
      const r = await apiFetch('/api/usage/settings', { method: 'PUT', keepSession: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ page_views: !on }) })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) setMsg(j.reason || j.error || `Refused (HTTP ${r.status})`)
      else { setOn(!!j.page_views); setPageViewsEnabled(!!j.page_views) }
    } catch (_) { setMsg('Could not reach the server.') }
  }
  return (
    <section className="glass-card p-4 space-y-2" data-testid="page-views-setting">
      <div className="text-xs font-bold text-gray-200">Page-open counts <InfoTip label="About page-open counts">Counts of page opens per day, nothing else. Stored: the page name (a route pattern such as /runs/:runId) and a day. Not stored: who, session, address, run ids, content, timing or referrer. Kept 90 days. Off by default.</InfoTip></div>
      <div className="flex items-center gap-2 flex-wrap text-xs font-mono text-gray-300">
        <span data-testid="page-views-state">{on == null ? 'Checking' : on ? 'On' : 'Off'}</span>
        {isAdmin
          ? <button type="button" onClick={flip} disabled={on == null} className="px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50">{on ? 'Turn off' : 'Turn on'}</button>
          : <DisabledAction label="Turn on" reason={MANAGE_REASON} />}
        {msg ? <span role="status" className="text-red-300">{msg}</span> : null}
      </div>
      <div className="text-[11px] text-gray-500 font-mono">Counts of page opens per day, nothing else.</div>
    </section>
  )
}
