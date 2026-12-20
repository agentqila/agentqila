import React, { useState } from 'react'
import InfoTip from './InfoTip'
import { LineChart, Line, XAxis, YAxis, Tooltip, ResponsiveContainer, ReferenceArea, ReferenceLine } from 'recharts'
import Guide from './Guide'
import StatTile from './StatTile'
import NoData from './NoData'
import ShowMore from './ShowMore'
import { RANGES, PERCENTILES, direction, directionText, trendArrow, compare, compareText, enoughData, markerIndexes, splitPeriods, needDaysNote, trendReadout, trendPill } from '../../ds/trend'

const AXIS = { fontSize: 10, fill: '#6b7280' }
const PCT_COLOR = { p50: '#22D3EE', p95: '#FBBF24', p99: '#F87171' }
const PCT_DASH = { p50: undefined, p95: '6 3', p99: '2 3' }   // dash differs too, so lines are told apart without colour

export { Sparkline } from './Sparkline'

/* Full trend chart.
   Props: points ([{t: ms, p50?, p95?, p99?, value?}], ascending); series ('value' or percentile keys, default 'value');
   range ('24h'|'7d'|'30d', controlled with onRange; else internal); compare ('none'|'previous'|'baseline'|'before-after',
   default 'none'); baseline (number, for compare 'baseline'); markers ([{t, label}] change markers); band ({low?, high?}
   threshold band); higherIsBetter (bool); unit (string); spanHours (history covered; < 7 days -> 'needs 7 days of data');
   height (px, default 180). P50/P95/P99 toggles show when points carry percentiles. */
export function TrendChart({ points, series = 'value', range, onRange, compare: cmp = 'none', baseline, markers, band, higherIsBetter = true, unit = '', spanHours, height = 180 }) {
  const [localRange, setLocalRange] = useState('24h')
  const [chosen, setChosen] = useState(['p50', 'p95'])
  const [mode, setMode] = useState(cmp)
  const r = range || localRange
  const pts = Array.isArray(points) ? points : []
  const hasPct = series !== 'value' || pts.some(p => p && p.p50 !== undefined)
  const keys = hasPct ? PERCENTILES.filter(p => chosen.includes(p)) : ['value']
  const primary = keys[0] || 'value'
  const vals = pts.map(p => p && p[primary]).filter(Number.isFinite)
  const dir = direction(vals, { higherIsBetter })
  const need = spanHours !== undefined && !enoughData(spanHours)
  const { previous, current } = splitPeriods(pts)
  const last = vals.length ? vals[vals.length - 1] : null
  const ref = mode === 'baseline' ? baseline : mode === 'previous' && previous.length ? previous.map(p => p[primary]).filter(Number.isFinite).reduce((a, b, _, arr) => a + b / arr.length, 0) : null
  const marks = markerIndexes(pts, markers)
  const data = pts.map(p => ({ ...p, __prev: undefined }))
  const pill = 'px-2 py-0.5 rounded text-[11px] font-mono'
  return (
    <div data-testid="trend-chart" data-direction={dir}>
      <div className="flex flex-wrap items-center gap-2 mb-2 text-[11px] font-mono">
        <div className="flex gap-1" role="group" aria-label="Time range">
          {RANGES.map(x => (
            <button key={x.id} aria-pressed={r === x.id} onClick={() => (onRange ? onRange(x.id) : setLocalRange(x.id))}
              className={`${pill} ${r === x.id ? 'bg-cyan-500/20 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{x.label}</button>
          ))}
        </div>
        {hasPct ? (
          <div className="flex gap-1" role="group" aria-label="Percentiles">
            {PERCENTILES.map(p => (
              <button key={p} aria-pressed={chosen.includes(p)} onClick={() => setChosen(c => (c.includes(p) ? c.filter(x => x !== p) : [...c, p]))}
                className={`${pill} ${chosen.includes(p) ? 'bg-white/10 text-white' : 'text-gray-500 hover:text-gray-300'}`}>{p.toUpperCase()}</button>
            ))}
          </div>
        ) : null}
        <select aria-label="Compare with" value={mode} onChange={e => setMode(e.target.value)} className="bg-[#10151D] border border-white/10 rounded px-1.5 py-0.5 text-gray-300">
          <option value="none">Off</option><option value="previous">Previous period</option>
          {baseline !== undefined ? <option value="baseline">Baseline</option> : null}<option value="before-after">Before / after change</option>
        </select>
        <span className="text-gray-400" data-testid="trend-direction">{trendArrow(vals)} {directionText(dir)}</span>
        {mode !== 'none' && last !== null && ref !== null && ref !== undefined ? <span className="text-gray-500">vs {mode}: {compareText(compare(last, ref), unit)}</span> : null}
      </div>
      {need ? <div className="text-[11px] font-mono text-gray-500 mb-1">Needs 7 days of data for a reliable trend; showing what exists.</div> : null}
      {pts.length < 2 ? <div className="text-xs font-mono text-gray-500 py-6 text-center">Needs data</div> : (
        <div style={{ height }} role="img" aria-label={`Trend, ${directionText(dir)}`}>
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={data}>
              <XAxis dataKey="t" type="number" domain={['dataMin', 'dataMax']} scale="time" tick={AXIS} tickFormatter={t => new Date(t).toLocaleString([], { month: 'short', day: 'numeric', hour: r === '24h' ? '2-digit' : undefined })} />
              <YAxis tick={AXIS} width={44} />
              <Tooltip contentStyle={{ background: '#10151D', border: '1px solid #1C242F', fontSize: 11 }} labelFormatter={t => new Date(t).toLocaleString()} />
              {band && Number.isFinite(band.low) && Number.isFinite(band.high) ? <ReferenceArea y1={band.low} y2={band.high} fill="rgba(34,211,238,0.08)" label={{ value: 'threshold band', fontSize: 9, fill: '#6b7280' }} /> : null}
              {band && !(Number.isFinite(band.low) && Number.isFinite(band.high)) && Number.isFinite(band.high) ? <ReferenceLine y={band.high} stroke="#FBBF24" strokeDasharray="3 3" label={{ value: band.text || 'threshold', fontSize: 9, fill: '#FBBF24' }} /> : null}
              {mode === 'baseline' && Number.isFinite(baseline) ? <ReferenceLine y={baseline} stroke="#6b7280" strokeDasharray="4 4" label={{ value: 'baseline', fontSize: 9, fill: '#9ca3af' }} /> : null}
              {mode === 'before-after' && current.length ? <ReferenceLine x={current[0].t} stroke="#9ca3af" strokeDasharray="2 2" label={{ value: 'after', fontSize: 9, fill: '#9ca3af' }} /> : null}
              {marks.map(m => <ReferenceLine key={`${m.t}-${m.label}`} x={pts[m.index].t} stroke="#A78BFA" label={{ value: m.label, fontSize: 9, fill: '#A78BFA', position: 'top' }} />)}
              {keys.map(k => <Line key={k} type="monotone" dataKey={k} name={k === 'value' ? 'value' : k.toUpperCase()} stroke={PCT_COLOR[k] || '#22D3EE'} strokeDasharray={PCT_DASH[k]} strokeWidth={1.75} dot={false} isAnimationActive={false} />)}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
    </div>
  )
}

const PILL_TONE = { improving: 'border-emerald-400/40 text-emerald-300', worsening: 'border-red-400/40 text-red-300', flat: 'border-white/15 text-gray-300', 'needs data': 'border-white/15 text-gray-400' }

/* A trend tile: title, the latest value, a sparkline with its direction word, and a reading guide. Without data it keeps
   its place and says why (noData: a key of ds/noData CAPTURE). Props: title; value (string, latest figure); values
   (number[]); higherIsBetter; guide (props of <Guide>); noData (CAPTURE key, shown when there are no values and this is a capture gap);
   needsNote (string, shown when values are too few). */
export function TrendTile({ title, value, values, higherIsBetter = false, guide, noData, testid }) {
  const v = Array.isArray(values) ? values.filter(Number.isFinite) : []
  const gap = !!noData && !v.length   // a capture gap: the tile keeps its structure and says No data where the figure would be
  return (
    <StatTile testid={testid || 'trend-tile'} label={title} value={gap ? <NoData id={noData} compact label="Not recorded yet" /> : (value || '—')}
      trend={gap ? undefined : { values: v, higherIsBetter }} guide={guide} />
  )
}

/* The full trend panel of the wireframe: title, direction pill, Guide, the chart (range, percentile lines, compare), the
   reading sentence, the change-marker list and the legend note. Props: title; points; series; higherIsBetter; unit; fmt
   (number -> string for the sentence); rangeLabel; spanHours; baseline; band; markers ([{t,label}]; absent shows the
   register note); guide (props of <Guide>); threshold ({v, text}); noData (CAPTURE key: the whole chart has no data to
   draw); baselineName (default 'Own baseline'); onRange/range. */
export function TrendCard({ title, points, series = 'value', higherIsBetter = false, unit = '', fmt = String, rangeLabel, spanHours, baseline, band, markers, guide, threshold, noData, baselineName = 'Own baseline', range, onRange, height = 200 }) {
  const pts = Array.isArray(points) ? points : []
  const key = series === 'value' ? 'value' : 'p95'
  const vals = pts.map(p => p && p[key]).filter(Number.isFinite)
  const pill = trendPill(vals, { higherIsBetter })
  const sentence = trendReadout(vals, { fmt, higherIsBetter, rangeLabel: rangeLabel || 'the window' })
  const need = spanHours !== undefined && !enoughData(spanHours) ? needDaysNote(spanHours) : null
  const marks = Array.isArray(markers) ? markerIndexes(pts, markers) : null
  const thr = threshold && Number.isFinite(threshold.v) ? { high: threshold.v, text: threshold.text } : band
  return (
    <section className="glass-card p-4" data-testid="trend-card" aria-label={title}>
      <div className="flex flex-wrap items-center gap-2 mb-1">
        <h3 className="text-sm font-bold text-white">{title}</h3>
        {!noData ? <span className={`px-1.5 py-0.5 rounded border text-[10px] font-mono ${PILL_TONE[pill.dir]}`} data-testid="trend-pill">{trendArrow(vals, { tol: 0.02 })} {pill.text}</span> : null}
        {threshold && Number.isFinite(threshold.v) ? <span className="text-[10px] font-mono text-gray-500">{threshold.text}</span> : null}
      </div>
      {guide ? <Guide {...guide} healthy={guide.healthy ?? pill.dir !== 'worsening'} /> : null}
      {noData ? <div className="py-6"><NoData id={noData} label="Not recorded yet" /></div> : (
        <>
          {need ? (
            <div className="my-2" data-testid="trend-need">
              <div className="text-[11px] font-mono text-gray-400">{need.text}</div>
              <div className="h-1 rounded bg-white/10 mt-1 max-w-xs" role="progressbar" aria-valuenow={need.pct} aria-valuemin={0} aria-valuemax={100}><div className="h-1 rounded bg-cyan-400/60" style={{ width: `${need.pct}%` }} /></div>
              <div className="text-[10px] font-mono text-gray-600 mt-1">Latest value shown <InfoTip label="About the missing trend line">The latest value is still shown; a trend line would be a guess with less data than this.</InfoTip></div>
            </div>
          ) : null}
          <TrendChart points={pts} series={series} higherIsBetter={higherIsBetter} unit={unit} baseline={baseline} band={thr} markers={marks || undefined} range={range} onRange={onRange} height={height} />
          <div className="mt-2 text-[11px] font-mono text-gray-300" data-testid="trend-readout">{sentence || 'Not enough points for a reading yet.'}</div>
          <div className="mt-1 text-[10px] font-mono text-gray-500" data-testid="trend-legend">
            {baseline !== undefined ? `Dashed line: ${baselineName.toLowerCase()}. ` : <NoData id="trend.baseline" compact reason="no baseline band yet" />}
          </div>
          <div className="mt-1 text-[10px] font-mono text-gray-500" data-testid="trend-markers">
            {marks === null ? <NoData id="trend.markers" compact reason="change markers are not joined to the chart yet" /> : marks.length ? (
              <ShowMore as="ol" items={marks} limit={5} noun="marker" className="space-y-0.5" render={(m, i) => <li key={`${m.t}-${i}`}>{i + 1}. {m.label} ({new Date(m.t).toLocaleDateString()})</li>} />
            ) : 'No change markers in this range.'}
          </div>
        </>
      )}
    </section>
  )
}
