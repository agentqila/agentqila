import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchJson } from '../../runsShared'
import useLoad from '../ds/useLoad'
import InfoTip from '../ds/InfoTip'
import { isLong, VISIBLE_HINT_WORDS } from '../../ds/verbosity'
import RangeSwitch from '../ds/RangeSwitch'
import { useTableFilter } from '../ds/TableFilter'
import { cacheMissModel, parseLimit, fmtUsd } from '../../ds/cacheMisses'
import { rangesForData } from '../../ds/honestLabels'

const TH = 'pb-1 pr-3 font-normal text-left text-[10px] uppercase text-gray-500'

function Card({ title, note, children, testid }) {
  return (
    <div className="glass-card p-3" data-testid={testid}>
      <h3 className="text-sm font-bold text-white mb-1 flex items-center gap-2">{title}{isLong(note, VISIBLE_HINT_WORDS) ? <InfoTip label={`About ${title}`}>{note}</InfoTip> : null}</h3>
      {note && !isLong(note, VISIBLE_HINT_WORDS) ? <div className="text-[10px] font-mono text-gray-500 mb-2">{note}</div> : null}
      {children}
    </div>
  )
}

function Conversations({ rows }) {
  const f = useTableFilter(rows, ['id', 'cause'], { noun: 'conversation' })
  if (!rows.length) return <div className="text-[11px] font-mono text-gray-500">No conversation had a miss in this range.</div>
  return (
    <div className="space-y-2">
      {f.bar}
      <table className="w-full text-[11px] font-mono">
        <thead><tr><th className={TH}>Conversation</th><th className={TH}>Predicted</th><th className={TH}>Extra cost (predicted)</th><th className={TH}>Observed</th><th className={TH}>Tokens rewritten</th><th className={TH}>Usual cause</th></tr></thead>
        <tbody>
          {f.shown.map((c) => (
            <tr key={c.id} className="border-t border-white/5 text-gray-300" data-testid={`cm-conv-${c.id}`}>
              <td className="py-1 pr-3">{c.runUrl ? <Link to={c.runUrl} className="text-cyan-300 hover:underline">{c.short}</Link> : c.short}</td>
              <td className="pr-3">{c.count}</td><td className="pr-3">{c.extraText}</td><td className="pr-3">{c.tokens}</td><td>{c.cause}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/* Guard > Cache misses: why requests missed the prompt cache and what that cost, from GET /api/cache-misses. A cache read
   costs a tenth of an input token; a miss writes the whole prefix again, so one miss can cost as much as a dozen requests. */
export default function CacheMissesTab() {
  const [range, setRange] = useState('7d')
  const [text, setText] = useState('1')
  const limit = parseLimit(text)
  const [{ loading, data, error }] = useLoad(() => fetchJson(`/api/cache-misses?range=${range}&block_at=${limit}`), [range, limit])
  const m = cacheMissModel(data)
  return (
    <div className="space-y-3 text-xs font-mono" data-testid="cache-misses">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-gray-300" data-testid="cm-total">
          {m ? `${m.count} predicted miss${m.count === 1 ? '' : 'es'} in the last ${range}, extra cost ${m.extraText} (predicted) · ${m.observed} observed, ${m.observedText}` : loading ? 'Loading…' : ''}
          {m && m.dataSince ? <span className="text-gray-500" data-testid="cm-since"> · {m.dataSince}</span> : null}
          <InfoTip className="ml-1" label="What a miss costs" testid="cm-howto">
            A cache read costs 0.1x the input price and a cache write 1.25x (2x for the 1-hour cache). A miss writes the whole prefix again, so its extra cost is the rewritten tokens times (write price minus read price). The cost is an estimate from the price table; a model with no price has no cost and is never blocked.
          </InfoTip>
        </div>
        <RangeSwitch value={range} onChange={setRange} ids={m ? rangesForData(m.firstRowAt) : undefined} />
      </div>
      {error ? <div className="text-red-400" data-testid="cm-error">Could not load: {error}</div> : null}
      {m ? (
        <>
          <Card title="If a limit had been set" testid="cm-block"
            note="Set CC_CACHE_MISS_ACTION=block_above_usd=N on the proxy to stop such requests with a 409; the caller retries with X-CC-Confirm-Cache-Miss: 1. This only counts what such a limit would have caught.">
            <label className="flex items-center gap-2 text-gray-300">Block above $
              <input type="text" inputMode="decimal" value={text} onChange={(e) => setText(e.target.value)} aria-label="Block above this many dollars"
                className="w-20 bg-black/40 border border-white/10 rounded px-2 py-0.5 text-gray-200" data-testid="cm-limit" />
            </label>
            <div className="mt-2 text-gray-200" data-testid="cm-would-block">{m.wouldBlockText}</div>
            <div className="text-[10px] text-gray-500">A first request and a miss caused by our own step are never blocked. {m.blocked ? `${m.blocked} request${m.blocked === 1 ? ' was' : 's were'} actually blocked in this range.` : 'None was actually blocked in this range.'}</div>
            {m.unpricedNote ? <div className="text-[10px] text-amber-300 mt-1" data-testid="cm-unpriced">{m.unpricedNote}</div> : null}
          </Card>
          <div className="text-[11px] text-gray-400" data-testid="cm-predicted-vs-observed">{m.predictedNote}</div>
          <Card title="Misses by cause" note="Sorted by extra cost. Misses and Extra cost are the guard's predictions; Observed counts only those where the response really read nothing from the cache. First requests are listed for completeness: nothing was warm, so they add no cost." testid="cm-causes">
            {!m.rows.length ? <div className="text-gray-500">No miss recorded in this range.</div> : (
              <table className="w-full text-[11px] font-mono">
                <thead><tr><th className={TH}>Cause</th><th className={TH}>Predicted</th><th className={TH}>Extra cost (predicted)</th><th className={TH}>Observed</th><th className={TH}>Share</th><th className={TH}>Tokens rewritten</th><th className={TH}>Would be blocked</th></tr></thead>
                <tbody>
                  {m.rows.map((r) => (
                    <tr key={r.cause} className="border-t border-white/5 text-gray-300" data-testid={`cm-cause-${r.cause}`}>
                      <td className="py-1 pr-3 text-gray-200">{r.label}<InfoTip className="ml-1" label={`About ${r.label}`}>{r.hint}</InfoTip></td>
                      <td className="pr-3">{r.count}</td><td className="pr-3">{r.extraText}</td><td className="pr-3">{r.cause === 'first_request' ? '-' : `${r.observed} (${fmtUsd(r.observedUsd)})`}</td><td className="pr-3">{r.share}</td><td className="pr-3">{r.tokens}</td><td>{r.wouldBlock}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {m.oursNote ? <div className="text-[10px] text-gray-400 mt-2" data-testid="cm-ours">{m.oursNote}</div> : null}
          </Card>
          <Card title="Conversations with the most extra cost" testid="cm-convs"><Conversations rows={m.convs} /></Card>
        </>
      ) : null}
    </div>
  )
}
