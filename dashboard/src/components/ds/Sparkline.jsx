import React from 'react'
import { LineChart, Line, ResponsiveContainer } from 'recharts'
import { trendReading } from '../../ds/trend'

/* Sparkline + direction word. Props: values (number[]); higherIsBetter (bool, default true; false for cost/latency);
   height (px, default 28). Fewer than 4 numbers shows 'needs data'. */
const READ_TONE = { good: 'text-emerald-300', warn: 'text-amber-300', flat: 'text-gray-400', none: 'text-gray-600' }
export function Sparkline({ values, higherIsBetter = true, height = 28 }) {
  const v = Array.isArray(values) ? values.filter(x => Number.isFinite(x)) : []
  const t = trendReading(v, { higherIsBetter })
  // One row of one height whatever the state, so tiles side by side keep their trend lines level. The arrow is the
  // direction of the numbers; the colour and the word 'better' / 'worse' carry whether that is good.
  if (t.moved === null) return <div className="mt-2 min-h-[2rem] flex items-center text-[10px] font-mono text-gray-600" data-testid="spark" data-direction="needs data">Trend: needs data</div>
  return (
    <div className="mt-2 min-h-[2rem] flex items-center gap-2" data-testid="spark" data-direction={t.dir} data-moved={t.moved}>
      <div className="shrink-0" style={{ width: 80, height }} aria-hidden="true">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={v.map((y, i) => ({ i, y }))}><Line type="monotone" dataKey="y" stroke="#22D3EE" strokeWidth={1.5} dot={false} isAnimationActive={false} /></LineChart>
        </ResponsiveContainer>
      </div>
      <span className={`min-w-0 text-[10px] font-mono ${READ_TONE[t.tone]}`} aria-hidden="true" data-testid="spark-reading"><span>{t.arrow}</span> {t.text}{t.verdict ? <> · <span className="font-bold">{t.verdict}</span></> : null}</span>
      <span className="sr-only">{t.sr}</span>
    </div>
  )
}
