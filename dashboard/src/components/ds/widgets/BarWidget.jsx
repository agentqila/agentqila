import React from 'react'
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { SERIES, formatValue, pivotRows, valueKind } from '../../../ds/widgets'

const AXIS = { fontSize: 10, fill: '#6b7280' }

/* A bar chart by dimension: rows [{label, value, series?}]. `stacked_bar` (or any answer with several series) stacks.
   Props: spec, rows, schema. */
export default function BarWidget({ spec, rows, schema }) {
  const { data, names } = pivotRows(rows)
  const kind = valueKind(spec, schema, rows[0])
  const stacked = spec.chart_type === 'stacked_bar' || names.length > 1
  const height = Math.max(120, ((spec.size && spec.size.h) || 2) * 70)
  return (
    <div style={{ width: '100%', height }} data-testid={spec.testid ? `${spec.testid}-chart` : undefined}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="rgba(255,255,255,0.06)" vertical={false} />
          <XAxis dataKey="x" tick={AXIS} interval="preserveStartEnd" />
          <YAxis tick={AXIS} width={48} tickFormatter={(v) => formatValue(v, kind)} />
          <Tooltip formatter={(v) => formatValue(v, kind)} contentStyle={{ background: '#111827', border: '1px solid #374151', fontSize: 11 }} />
          {names.length > 1 ? <Legend wrapperStyle={{ fontSize: 11 }} /> : null}
          {names.map((n, i) => <Bar key={n} dataKey={n} name={n === 'value' ? (spec.title || spec.metric) : n} stackId={stacked ? 'a' : undefined} fill={SERIES[i % SERIES.length]} isAnimationActive={false} />)}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}
