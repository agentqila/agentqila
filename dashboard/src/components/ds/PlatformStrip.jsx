import React, { useRef, useState } from 'react'
import { useStore } from '../../store'
import { fetchJson, errText } from '../../runsShared'
import { platformStrip } from '../../ds/platformStrip'
import { usePolling } from './usePolling'
import DataState from './DataState'

const POLL_MS = 30000

/* Compact platform status: Live updates, Proxy, Policy, Recording, each its own state word (GET /api/platform/status for the
   last three; the first is this page's event stream). Polls every 30 s (paused while the tab is hidden, backing off on
   errors). Changes are announced politely. A failed refresh keeps the last answer and marks it Stale. */
export default function PlatformStrip() {
  const connected = useStore((s) => s.connected)
  const ever = useStore((s) => s.everConnected)
  const sources = useStore((s) => s.sources)
  const epoch = useStore((s) => s.scopeEpoch)
  const [platform, setPlatform] = useState(null)
  const [error, setError] = useState('')
  const had = useRef(false)
  usePolling(async () => {
    try {
      const d = await fetchJson('/api/platform/status')
      had.current = true
      setPlatform(d); setError('')
    } catch (e) { setError(errText(e)); throw e }
  }, POLL_MS, [epoch])
  const parts = platformStrip({ connected, everConnected: ever, platform, platformError: error, hadPlatform: had.current, sources })
  return (
    <div role="group" aria-label="Platform status" data-testid="platform-strip" className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono text-gray-400">
      <ul aria-live="polite" className="contents">
        {parts.map((p) => (
          <li key={p.id} data-testid={`platform-${p.id}`} data-state={p.state} title={p.tip} className="flex items-center gap-1.5">
            <span className="text-gray-500">{p.name}</span>
            {p.state === 'loading' ? <span className="text-gray-500">checking</span> : <DataState state={p.state} name={p.name} detail={p.text} />}
          </li>
        ))}
      </ul>
    </div>
  )
}
