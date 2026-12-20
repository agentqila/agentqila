import React from 'react'
import Guide from './Guide'
import InfoTip from './InfoTip'
import useLoad from './useLoad'
import { fetchJson, errText } from '../../runsShared'
import NoData from './NoData'
import { useSearchParams } from 'react-router-dom'
import ScopeBar from './ScopeBar'
import { parseScope, withScope, isRunScoped, overallScope, rangeDays } from '../../ds/scope'
import { HANDLING, dataHandledGuide, dataHandledModel, dataHandledRows, tokenizationLine } from '../../ds/dataHandled'

/* Data handled strip. Props: data (GET /api/data-handled answer, or null while loading / unavailable); error (string,
   shown instead of figures); scopeNote (string, e.g. 'Organization-wide, not split by schema.'); guardTo (link for the
   review action, default /guard); scope (string, e.g. 'This run': shown in the header); noDataId (a ds/noData key: the strip keeps its layout and says why it has no figures); className.
   Classes the rules cannot detect read 'not tracked'; states are words, never colour alone. */
export default function DataHandled({ data, error, scope, scopeNote, noDataId, guardTo = '/guard', className = '' }) {
  const m = dataHandledModel(error ? null : data)
  const t = m.tokenization
  return (
    <div className={`glass-card p-3 ${className}`} data-testid="data-handled">
      <div className="flex flex-wrap items-baseline justify-between gap-2 mb-2">
        <h3 className="text-sm font-bold text-white">Data handled <span className="text-[11px] font-mono text-gray-500">{[scope, m.window].filter(Boolean).join(' · ')}</span></h3>
        <span className="text-[10px] font-mono text-gray-500">{m.note}{scopeNote ? ` ${scopeNote}` : ''}</span>
      </div>
      {error ? <div className="text-xs font-mono text-gray-500 mb-2">Could not load: {error}</div> : null}
      {noDataId ? <NoData id={noDataId} className="mb-2" /> : null}
      {!error && !data && !noDataId ? <div className="text-xs font-mono text-cyan-400 animate-pulse mb-2">Loading…</div> : null}
      <div className="overflow-x-auto">
        <table className="w-full text-[11px] font-mono" data-testid="handled-table">
          <thead>
            <tr className="text-left text-gray-500 text-[10px] uppercase">
              <th className="pb-1 pr-3 font-normal">Class (tag)</th><th className="pb-1 pr-3 font-normal">Seen (requests)</th>
              <th className="pb-1 pr-3 font-normal">Trend</th><th className="pb-1 font-normal">How it was handled</th>
            </tr>
          </thead>
          <tbody>
            {dataHandledRows(m).map(r => {
              const total = r.parts.reduce((a, p) => a + (p.count || 0), 0) + r.unseen
              return (
                <tr key={r.id} className="border-t border-white/5 align-top" data-testid={`class-${r.id}`} data-tracked={r.tracked}>
                  <td className="py-1.5 pr-3 text-gray-200">#{r.tag}</td>
                  <td className="pr-3 text-gray-200">{r.tracked ? r.seen : '—'}</td>
                  <td className="pr-3 text-gray-400" data-testid={`trend-${r.id}`}>{r.trend ? r.trend.text : '—'}</td>
                  <td className="py-1.5">
                    {r.tracked ? (
                      <>
                        <div className="flex h-2.5 rounded-full overflow-hidden bg-white/10" role="img" aria-label={`Handled: ${r.text}`}>
                          {total > 0 ? r.parts.filter(p => p.count).map(p => <div key={p.key} style={{ flex: p.count, background: p.color }} />) : null}
                          {r.unseen ? <div style={{ flex: r.unseen, background: '#4B5563' }} /> : null}
                        </div>
                        <div className="text-gray-400 mt-1">{r.text}</div>
                      </>
                    ) : <NoData id="handled.classes" compact reason="this class is not detected yet" />}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-2 text-[10px] font-mono text-gray-400" data-testid="handled-legend">
        <span className="text-gray-500">Handling:</span>
        {HANDLING.map(h => <span key={h.key}><span aria-hidden="true" style={{ display: 'inline-block', width: 8, height: 8, background: h.color, marginRight: 4 }} />{h.label}</span>)}
        <span><span aria-hidden="true" style={{ display: 'inline-block', width: 8, height: 8, background: '#4B5563', marginRight: 4 }} />Handling not recorded</span>
      </div>
      <div className="mt-2 text-[11px] font-mono text-gray-400" data-testid="tokenization">
        <div className="text-gray-300">Tokenization</div>
        {t ? (() => { const k = tokenizationLine(t); return <>Tokenized <b className="text-gray-200">{k.tokenized}</b> values · restored <b className="text-gray-200">{k.restored}</b> · vault <b className="text-gray-200">{k.vault}</b>{k.vault === 'on' ? ` (${t.vault_tokens} tokens held)` : ''}{k.notRestored ? ` · ${k.notRestored} not restored (the agent did not return them)` : ''}{t.stored_redacted ? ` · ${t.stored_redacted} stored redacted` : ''}</> })() : 'Tokenization: not tracked'}
        <div className="text-gray-600 mt-0.5">Tokenized per class: <NoData id="handled.tokenized-per-class" compact reason="counted in total only" /></div>
      </div>
      <div className="mt-2 text-[10px] font-mono text-gray-500">Detected by pattern rules, not a legal classification. <InfoTip label="What a class is">A class is a tag, so later rules can act on it (for example: block #secret to external hosts).</InfoTip> Misses are possible; treat counts as a floor.</div>
      {!error && data ? <Guide {...dataHandledGuide(m, guardTo)} /> : null}
    </div>
  )
}

/* The strip with its own read of GET /api/data-handled (org-wide; a viewer without an org-wide view gets a 403 and sees
   'Could not load' with the reason, never numbers). Props as DataHandled, plus days (default 7). */
export function DataHandledLive({ days = 7, scoped = false, ...rest }) {
  const [params, setParams] = useSearchParams()
  const scope = parseScope(params)
  const d = scoped ? rangeDays(scope.range) : days
  const [{ data, error }] = useLoad(() => fetchJson(`/api/data-handled?days=${d}&compare=true`).catch(e => { throw new Error(errText(e)) }), [d])
  const strip = <DataHandled data={data} error={error} {...rest} />
  if (!scoped) return strip
  return (
    <div className="space-y-3">
      <ScopeBar scope={overallScope(scope.range)} setScope={sc => setParams(withScope(params, overallScope(sc.range)))} view="datahandled"
        note={isRunScoped(scope) ? 'You asked for a run: data handling is not recorded per run (the telemetry rows carry no run key), so the organisation-wide figures are shown.' : 'Organisation-wide: not split by run, agent or namespace.'} />
      {strip}
    </div>
  )
}
