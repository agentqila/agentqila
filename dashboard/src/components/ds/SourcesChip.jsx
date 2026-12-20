import React from 'react'
import { Link } from 'react-router-dom'
import { useStore } from '../../store'
import { fetchJson, errText } from '../../runsShared'
import { chipView } from '../../ds/sources'
import { usePolling } from './usePolling'
import { useCapability } from '../../ds/capability'
import HoverTip from './HoverTip'

const POLL_MS = 30000

/** Read /api/sources into the store. A failed read keeps the last answer and records why, so the chip never turns
 *  into a guess. */
export async function refreshSources() {
  const { setSources, sources } = useStore.getState()
  try {
    setSources(await fetchJson('/api/sources'), '')
  } catch (e) {
    setSources(sources, errText(e))
  }
}

/* The header chip: one colour for the worst state of the data sources, a tooltip that says why and since when, and a
   link to the sources panel in Settings. Polls every 30 seconds and again when the workspace or scope changes. `to`: where
   the panel is (Connect > Sources, or the workspace's). */
export default function SourcesChip({ to = '/connect/sources', compact = false }) {
  const sources = useStore((s) => s.sources)
  const error = useStore((s) => s.sourcesError)
  const epoch = useStore((s) => s.scopeEpoch)
  const ws = useStore((s) => (s.workspaceSummary && s.workspaceSummary.id) || '')
  const cap = useCapability('ui:sources')
  // Paused while the tab is hidden, refreshed when it is shown, backing off while the read keeps failing.
  // An excluded capability does no reads at all.
  usePolling(async () => {
    if (cap.excluded) return
    await refreshSources()
    if (useStore.getState().sourcesError) throw new Error('sources read failed')
  }, POLL_MS, [epoch, ws, cap.excluded])
  if (cap.excluded) {
    return (<span data-testid="sources-chip" data-colour="excluded" title={cap.text}
      className="flex items-center gap-1.5 px-2 py-1 rounded-lg border text-[11px] font-mono border-white/10 text-gray-400">Sources excluded</span>)
  }
  const v = chipView(sources)
  const tip = error ? `${v.tip} The latest read failed (${error}), so this may be out of date.` : v.tip
  if (compact) {
    // Icon only: a stacked-disk icon in the chip's colour, a dot whose state word is in the accessible name and tooltip.
    return (
      <HoverTip tip={<><div className="font-semibold">Data sources: {v.label}</div><div>{tip}</div></>}>
        <Link to={to} data-testid="sources-chip" data-colour={v.colour} aria-label={`Data sources: ${v.label}. ${tip}`}
          className={`relative flex items-center justify-center w-8 h-7 rounded-lg border ${v.cls} focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400`}>
          <svg aria-hidden="true" viewBox="0 0 16 16" className="w-4 h-4" fill="none" stroke="currentColor" strokeWidth="1.4">
            <ellipse cx="8" cy="3.5" rx="5" ry="2" /><path d="M3 3.5v9c0 1.1 2.2 2 5 2s5-.9 5-2v-9" /><path d="M3 8c0 1.1 2.2 2 5 2s5-.9 5-2" />
          </svg>
          <span aria-hidden="true" className={`absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full ring-2 ring-[#0a0e17] ${v.dot}`} />
        </Link>
      </HoverTip>
    )
  }
  return (
    <Link to={to} data-testid="sources-chip" data-colour={v.colour} title={tip} aria-label={`Data sources: ${v.label}. ${tip}`}
      className={`flex items-center gap-1.5 px-2 py-1 rounded-lg border text-[11px] font-mono ${v.cls}`}>
      <span className={`w-1.5 h-1.5 rounded-full ${v.dot}`} aria-hidden="true" />
      {v.label}
    </Link>
  )
}
