import React, { useEffect } from 'react'
import { useStore } from '../../store'
import Collapsible from './Collapsible'
import InfoTip from './InfoTip'
import { refreshSources } from './SourcesChip'
import { sourceRows, chipView } from '../../ds/sources'
import { useCapability } from '../../ds/capability'
import { ExcludedNotice } from './CapabilityGate'
import { Link } from 'react-router-dom'
import { drillTargets } from '../../ds/controlTower'

const NOTES = {
  proxy: 'Whether the proxy answers, its version and whether it matches the dashboard, settings-loader failures, the last request and the request rate.',
  embedded: 'Hosts that use the embedded SDK: seen in the last 24 hours, their languages and SDK versions, the last upload, and this workspace\'s placement setting.',
  mcp: 'Tool calls through the MCP gateway in the last 24 hours.',
  a2a: 'Agent tasks through the A2A gateway in the last 24 hours.',
  otel: 'Whether OpenTelemetry export is set up and able to run.',
  debug: 'Whether debug mode (breakpoints that hold requests) is on in the proxy.',
}

const DOT = { ok: 'bg-emerald-400', idle: 'bg-gray-400', silent: 'bg-amber-400', down: 'bg-red-400', off: 'bg-gray-500', excluded: 'bg-gray-500', not_configured: 'bg-amber-400' }
const CHIP = {
  ok: 'border-emerald-400/40 bg-emerald-500/10 text-emerald-200', down: 'border-red-400/40 bg-red-500/10 text-red-200',
  silent: 'border-amber-400/40 bg-amber-500/10 text-amber-200', not_configured: 'border-amber-400/40 bg-amber-500/10 text-amber-200',
}
const dotFor = (st) => DOT[st] || 'bg-gray-400'
const chipFor = (st) => CHIP[st] || 'border-white/15 bg-white/5 text-gray-200'

/* The data sources panel at the top of Settings: one row per source with its state, why, and the facts behind it. The
   states and warnings are decided by the server; a source never heard from reads "Not set up or never seen", not broken. */
export default function SourcesPanel() {
  const sources = useStore((s) => s.sources)
  const error = useStore((s) => s.sourcesError)
  const cap = useCapability('ui:sources')
  const mode = useStore((s) => (s.catalogContext && s.catalogContext.mode === 'shared' ? 'shared' : 'local'))
  useEffect(() => { if (!cap.excluded && !useStore.getState().sources) refreshSources() }, [cap.excluded])
  if (cap.excluded) return <ExcludedNotice what="Data sources" text={cap.text} />
  const rows = sourceRows(sources)
  const chip = chipView(sources)
  const warns = (sources && sources.warnings) || []
  return (
    <Collapsible title="Data sources" defaultOpen summary={rows.length ? chip.label : 'reading…'} testid="sources-panel"
      actions={<button type="button" onClick={refreshSources} className="px-2 py-0.5 rounded cc-text-label font-mono text-cyan-300 hover:bg-white/5" data-testid="sources-refresh">Refresh</button>}>
      <div className="cc-text-label text-gray-500 font-mono">
        Where this page's data comes from, and whether each place is reporting.
        <InfoTip label="About data sources">Each source is Reporting, Idle (up, quiet), Silent (it reported before and has not for longer than its limit), Down, Off, or Not set up or never seen. A source this install never heard from is never shown as broken. The limits are set with CC_SOURCES_PROXY_SILENT_S, CC_SOURCES_EMBEDDED_SILENT_S and CC_SOURCES_GATEWAY_SILENT_S (seconds).</InfoTip>
      </div>
      <div className="cc-text-label text-gray-500 font-mono" data-testid="sources-control-tower">Overall platform health, with problems to fix, is on the <Link to={drillTargets({ mode }).controlTower} className="text-cyan-300 hover:underline">Actions</Link>.</div>
      {error ? <div role="status" className="text-xs text-amber-300 font-mono" data-testid="sources-error">The sources could not be read: {error}. Showing the last answer.</div> : null}
      {!rows.length && !error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Reading the sources…</div> : null}
      <ul className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3" data-testid="sources-grid">
        {rows.map((r) => (
          <li key={r.id} className="rounded-xl border border-white/10 bg-gradient-to-br from-white/[0.04] to-transparent p-3 flex flex-col gap-2 text-xs" data-testid={`source-${r.id}`} data-state={r.state}>
            <div className="flex items-center gap-2">
              <span aria-hidden="true" className={`h-2.5 w-2.5 rounded-full shrink-0 ${dotFor(r.state)}`} />
              <span className="font-semibold text-white">{r.label}</span>
              <InfoTip label={`About ${r.label}`}>{NOTES[r.id]}</InfoTip>
              <span className={`ml-auto px-2 py-0.5 rounded-full border cc-text-label font-mono ${chipFor(r.state)}`} data-testid={`source-${r.id}-chip`}>{r.stateLabel}</span>
            </div>
            <div className="text-gray-300">{r.text}{r.since ? <span className="text-gray-400"> Since {r.since}.</span> : null}</div>
            {r.lines.length ? (
              <details className="border-t border-white/5 pt-2 group">
                <summary className="cursor-pointer cc-text-label font-mono text-gray-400 hover:text-white">Details ({r.lines.length})</summary>
                <ul className="cc-text-label font-mono text-gray-400 mt-1 space-y-0.5">{r.lines.map((l) => <li key={l}>{l}</li>)}</ul>
              </details>
            ) : null}
          </li>
        ))}
      </ul>
      {warns.length ? (
        <ul className="space-y-1" data-testid="sources-warnings">
          {warns.map((w) => <li key={w.code} className={`text-xs ${w.severity === 'warn' ? 'text-amber-300' : 'text-gray-400'}`} data-code={w.code}>{w.severity === 'warn' ? 'Check: ' : 'Note: '}{w.text}</li>)}
        </ul>
      ) : null}
    </Collapsible>
  )
}
