import React, { useEffect, useState } from 'react'
import PageStory from './PageStory'
import Collapsible from './Collapsible'
import ClientsEditor from './ClientsEditor'
import UpstreamsEditor from './UpstreamsEditor'
import RoutingTools from './RoutingTools'
import { fetchJson } from '../../runsShared'
import { routingStatus, clientRows, unknownItemNotices } from '../../ds/routing'
import InfoTip from './InfoTip'
import { providerRows } from '../../ds/upstreamsEditor'

const NO_ROUTING = 'The routing could not be read on this install'
export const INTRO = 'Each AI client gets its own settings. Claude Code and Codex are set up by default.'

/* Connect > Clients & routing (plan 2026-11-12 clients-routing simplification): one sentence and one status line, then
   Clients (the one table; Sends to shows the provider, host and health), Manage providers (a closed panel),
   and Tools (collapsed: the request tester, version history, how the settings are stored).
   `initial`, `editorInitial`, `upstreamsInitial`, `toolsInitial` (tests). */
export default function RoutingPanel({ initial = null, editorInitial = null, upstreamsInitial = null, toolsInitial = null }) {
  const [d, setD] = useState(initial)
  const [error, setError] = useState('')
  const [rev, setRev] = useState(0)
  const [clientsCfg, setClientsCfg] = useState(editorInitial ? editorInitial.config : null)
  const [upstreamsCfg, setUpstreamsCfg] = useState(upstreamsInitial ? upstreamsInitial.config : null)
  const [editingClient, setEditingClient] = useState(false)
  const [editingProvider, setEditingProvider] = useState(false)
  const loadRouting = () => fetchJson('/api/connect/routing').then((x) => { setD(x); setError('') }, (e) => setError(String(e.message || e)))
  useEffect(() => {
    if (initial) return undefined
    let live = true
    fetchJson('/api/connect/routing').then((x) => { if (live) { setD(x); setError('') } }, (e) => { if (live) setError(String(e.message || e)) })
    return () => { live = false }
  }, [initial])
  const changed = () => { setRev((n) => n + 1); if (!initial) loadRouting() }
  const rows = clientRows(d)
  const providers = providerRows({ cfg: upstreamsCfg, routing: d && d.routing, clients: rows })
  const unavailable = d && d.available === false
  return (
    <div className="space-y-4" data-testid="routing-panel">
      <p className="text-sm text-gray-300" data-testid="routing-intro">{INTRO}</p>
      <PageStory data={d && d.available ? d : null} loading={!d && !error} error={error} story={routingStatus}
        noData={unavailable ? `${NO_ROUTING} (${d.reason}).` : NO_ROUTING} testid="routing-story" />
      {unknownItemNotices(d).length ? (
        <div className="text-xs space-y-0.5" data-testid="routing-unknown-items">
          <InfoTip label="About new item types" testid="routing-unknown-items-help">The proxy refuses Responses items it does not know, unless the client profile sets Unknown items to scan_and_forward: then they are scanned and sent on, not governed. Tool-like items are always refused. See docs/client-profiles.md.</InfoTip>
          {unknownItemNotices(d).map((n) => <p key={n.key} className={n.tone === 'warn' ? 'text-amber-300' : 'text-gray-300'}>{n.text}</p>)}
        </div>
      ) : null}
      {d && d.available ? (
        <>
          <ClientsEditor initial={editorInitial} effective={rows} providers={providers} proxyDown={!!(d.proxy && d.proxy.reachable === false)}
            rev={rev} onChange={changed} onConfig={setClientsCfg} onEditing={setEditingClient} />
          <UpstreamsEditor initial={upstreamsInitial} routing={d.routing} clients={rows} rev={rev} onChange={changed} onConfig={setUpstreamsCfg} onEditing={setEditingProvider} />
        </>
      ) : null}
      <Collapsible title="Tools" defaultOpen={false} testid="routing-tools" summary="request tester, version history, how settings are stored">
        <RoutingTools initial={toolsInitial} clientsCfg={clientsCfg} upstreamsCfg={upstreamsCfg} editing={editingClient || editingProvider} rev={rev} onReverted={changed} />
      </Collapsible>
    </div>
  )
}
