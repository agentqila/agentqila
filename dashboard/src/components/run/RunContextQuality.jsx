import React from 'react'
import InfoTip from '../ds/InfoTip'
import NoData from '../ds/NoData'
import Guide from '../ds/Guide'
import { arr, num, fmtTokens, runTabUrl } from '../../runsShared'
import { sizeSections, removedRows, removedHeadline, BANDS } from '../../ds/contextQuality'

/* 'Context quality' section at the top of the run Context tab. Real: size per section and what compression removed
   (from /api/runs/{id}/context). Not captured (NoData, see ds/capture/context.js): the score, its reasons and where key
   material sits. Sizes are AQ content (AQ's own size estimate), not LLM tokens. */
const th = 'text-left py-1.5 px-2 text-[10px] text-gray-500 uppercase tracking-wider font-mono'
const td = 'py-1.5 px-2 font-mono text-[11px] text-gray-300'

const BAND_STYLE = { start: '#0E3A47', middle: '#3A2F10', end: '#0E3A47' }

export default function RunContextQuality({ d, runId, run }) {
  const prompt = d.prompt || {}
  const a = d.model_input || {}
  const size = sizeSections(prompt.by_source)
  const rem = removedRows(d.strategies, d.strategy_labels)
  const savedTokens = num(run && run.total_compression_tokens_saved) || rem.total
  const windowTokens = a.latest ? num(a.latest.tokens) : 0
  return (
    <section className="glass-card p-4 space-y-4" aria-labelledby="ctx-quality" data-testid="context-quality">
      <div className="flex flex-wrap items-baseline gap-2">
        <h3 id="ctx-quality" className="text-sm font-bold text-white">Context quality</h3>
        <span className="text-[10px] font-mono uppercase tracking-wider text-gray-500">shown request</span>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-[220px_minmax(0,1fr)] gap-4">
        <div className="glass-card p-4" data-testid="quality-score">
          <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">Context quality</div>
          <div className="mt-1"><NoData id="runctx.score" /></div>
          <div className="text-[10px] font-mono text-gray-500 mt-2">Line: 70 (below it reads Fair or Poor).</div>
          <Guide answers="How well the assembled prompt is arranged for the model, 0 to 100."
            watch="A falling score is an input to Anomalies."
            action={{ label: 'Open incidents', to: '/incidents' }} />
        </div>
        <div data-testid="quality-reasons">
          <div className="text-xs font-bold text-white mb-1">Why this score: three reasons</div>
          <NoData id="runctx.reasons" />
        </div>
      </div>

      <div data-testid="material-placement">
        <div className="text-xs font-bold text-white">Where important material sits</div>
        <div className="text-[11px] font-mono text-gray-500 mb-1">
          {windowTokens ? `${fmtTokens(windowTokens)} LLM tokens in the window (latest request), start to end` : 'No LLM call recorded, so the window size is unknown'}
        </div>
        <div className="flex h-8 rounded overflow-hidden gap-[2px]" role="img" aria-label="Window from start to end in three bands: start, middle, end. No key items are recorded, so no markers are drawn.">
          {BANDS.map((b) => (
            <div key={b.id} className="flex-1 flex items-center justify-center text-[10px] font-mono text-gray-300 border border-white/10" style={{ background: BAND_STYLE[b.id] }}>{b.label}</div>
          ))}
        </div>
        <div className="grid grid-cols-3 gap-2 mt-2">
          {BANDS.map((b) => (
            <div key={b.id} className="text-[11px] font-mono">
              <div className="text-gray-300">{b.name}</div>
              <NoData id="runctx.key_items" compact />
            </div>
          ))}
        </div>
        <div className="mt-2 text-[11px] font-mono text-gray-400">Lost-in-the-middle risk: <NoData id="runctx.key_items" compact /></div>
        <div className="text-[10px] font-mono text-gray-500 mt-1">Position matters <InfoTip label="Why position matters">Models attend best to the start and the end of a long window. Key material that sits in the middle is more likely to be missed.</InfoTip></div>
        <NoData id="runctx.key_items" className="mt-1" />
      </div>

      <div data-testid="size-per-section">
        <div className="text-xs font-bold text-white">Size per section</div>
        <div className="text-[10px] font-mono text-gray-500 mb-1">Size basis <InfoTip label="What the sizes mean">AQ content of the shown request (AgentQila's size estimate), not LLM tokens.</InfoTip></div>
        {size.total > 0 ? (
          <div className="flex h-6 rounded overflow-hidden gap-[2px]" role="img" aria-label="Share of the prompt by section">
            {size.rows.filter((r) => r.content > 0).map((r) => <div key={r.id} title={`${r.name}: ${fmtTokens(r.content)} (${r.pct}%)`} style={{ flex: r.content, background: r.color }} />)}
          </div>
        ) : <div className="text-[11px] font-mono text-gray-600">No pieces recorded for the shown request.</div>}
        <table className="w-full mt-2">
          <thead><tr className="border-b border-white/10"><th className={th}>Section</th><th className={`${th} text-right`}>Tokens</th><th className={`${th} text-right`}>Share</th><th className={th}>Note</th></tr></thead>
          <tbody>
            {size.rows.map((r) => (
              <tr key={r.id} className="border-b border-white/5">
                <td className={td}><span className="inline-block w-2.5 h-2.5 rounded-sm mr-1.5 align-middle" style={{ background: r.color }} />{r.name}</td>
                <td className={`${td} text-right`}>{fmtTokens(r.content)}</td><td className={`${td} text-right`}>{r.pct}%</td><td className={td}>{r.note}</td>
              </tr>
            ))}
            <tr className="border-b border-white/5" data-testid="tool-defs-row">
              <td className={td}><span className="inline-block w-2.5 h-2.5 rounded-sm mr-1.5 align-middle border border-gray-600" />Tool definitions</td>
              <td className={`${td} text-right`} colSpan={3}><NoData id="runctx.tool_defs" compact /></td>
            </tr>
          </tbody>
        </table>
        <Guide answers="Which part of the prompt takes the room."
          watch="Tool results or history taking most of it while old."
          action={{ label: 'Open the largest pieces below (section B)', to: runTabUrl(runId, 'context') }} healthy={size.total === 0} />
      </div>

      <div data-testid="compression-removed">
        <div className="text-xs font-bold text-white">What compression removed</div>
        <div className="text-[11px] font-mono text-gray-400 mb-1">{removedHeadline(savedTokens, d.distinct && d.distinct.saved_pct)} (AQ content, this run and its subagents)</div>
        <table className="w-full">
          <thead><tr className="border-b border-white/10"><th className={th}>What was removed</th><th className={th}>Kept</th><th className={`${th} text-right`}>Tokens</th><th className={th}>Risk</th></tr></thead>
          <tbody>
            {rem.rows.map((r) => (
              <tr key={r.key} className="border-b border-white/5">
                <td className={td}>{r.label}{r.truncated ? <span className="text-gray-500" title="A lower bound"> *</span> : null}<div className="text-[10px] text-gray-500">{r.changed.toLocaleString()} piece(s) changed, {r.protectedN.toLocaleString()} protected</div></td>
                <td className={td}><NoData id="runctx.removed_kept" compact /></td>
                <td className={`${td} text-right`}>{fmtTokens(r.saved)} ({r.pct}%)</td>
                <td className={td}><NoData id="runctx.removed_risk" compact /></td>
              </tr>
            ))}
          </tbody>
        </table>
        {!rem.rows.length ? <div className="text-[11px] font-mono text-gray-600 py-1">{arr(d.strategies).length ? 'No strategy removed content.' : 'No compression strategy recorded for this run.'}</div> : null}
        <Guide answers="What AgentQila dropped and how much."
          watch="A removal that later turns still refer to."
          action={{ label: 'See the full list (section C)', to: runTabUrl(runId, 'context') }} healthy={!rem.rows.length} />
      </div>
    </section>
  )
}
