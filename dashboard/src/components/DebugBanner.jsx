import { Link } from 'react-router-dom'
import { useStore } from '../store'
import { bannerFor } from '../ds/debugSetup'

/* A banner on every page while the proxy reports debug mode on. It reads the Data sources answer the header chip already
   polls (GET /api/sources, the chip's warning "debug mode on"), so there is no second poller. Quiet when off, when the
   proxy status is unknown, or before the first read. */
export default function DebugBanner() {
  const b = bannerFor(useStore(s => s.sources))
  if (!b) return null
  return (
    <div role="status" data-testid="debug-banner" className="flex flex-wrap items-center gap-x-3 gap-y-1 px-6 py-1.5 bg-red-500/15 border-b border-red-400/40 text-xs font-mono text-red-200">
      <strong className="text-red-100">{b.title}</strong>
      <span>{b.text}</span>
      <Link to={b.to} className="underline hover:text-white">Open Debug</Link>
      <Link to={b.setup} className="underline hover:text-white">How it works and how to switch it off</Link>
    </div>
  )
}
