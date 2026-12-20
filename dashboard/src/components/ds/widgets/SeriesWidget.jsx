import React from 'react'
import { Area, AreaChart, CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { SERIES, formatValue, pivotRows, valueKind } from '../../../ds/widgets'

const AXIS = { fontSize: 10, fill: '#6b7280' }
const tick = (t) => {
  if (typeof t === 'number' && t > 1e11) return new Date(t).toISOString().slice(5, 16).replace('T', ' ')
  return String(t ?? '')
}

/* A time series (spec.chart_type 'line' or 'area'): rows [{t, value, series?}] in ascending time; one line per `series`
   name, colours from the shared SERIES palette. Props: spec, rows, schema. */
export default function SeriesWidget({ spec, rows, schema }) {
  const { data, names } = pivotRows(rows)
  const kind = valueKind(spec, schema, rows[0])
  const area = spec.chart_type === 'area'
  const Chart = area ? AreaChart : LineChart
  const height = Math.max(120, ((spec.size && spec.size.h) || 2) * 70)
  return (
    <div style={{ width: '100%', height }} data-testid={spec.testid ? `${spec.testid}-chart` : undefined}>
      <ResponsiveContainer width="100%" height="100%">
        <Chart data={data} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="rgba(255,255,255,0.06)" vertical={false} />
          <XAxis dataKey="x" tick={AXIS} tickFormatter={tick} minTickGap={24} />
          <YAxis tick={AXIS} width={48} tickFormatter={(v) => formatValue(v, kind)} />
          <Tooltip formatter={(v) => formatValue(v, kind)} labelFormatter={tick} contentStyle={{ background: '#111827', border: '1px solid #374151', fontSize: 11 }} />
          {names.length > 1 ? <Legend wrapperStyle={{ fontSize: 11 }} /> : null}
          {names.map((n, i) => area
            ? <Area key={n} type="monotone" dataKey={n} name={n === 'value' ? (spec.title || spec.metric) : n} stroke={SERIES[i % SERIES.length]} fill={SERIES[i % SERIES.length]} fillOpacity={0.15} isAnimationActive={false} />
            : <Line key={n} type="monotone" dataKey={n} name={n === 'value' ? (spec.title || spec.metric) : n} stroke={SERIES[i % SERIES.length]} dot={false} isAnimationActive={false} />)}
        </Chart>
      </ResponsiveContainer>
    </div>
  )
}
