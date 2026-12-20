import React from 'react'
import StatTile from '../StatTile'
import { compareLine, formatValue, statView, subRow } from '../../../ds/widgets'

/* A stat widget from the backend's answer: the first row's value, the previous window's (compare), the trend series and the
   `subs` (extra metrics under the number; `null` = nothing recorded, shown as "no data", never 0). Zero is a value; "no data" is
   decided by Widget before this is rendered. Props: spec, result (normalized answer), schema. */
export default function StatWidget({ spec, result, schema }) {
  const v = statView(spec, result, schema)
  const metric = schema && Array.isArray(schema.metrics) ? schema.metrics.find(m => m.key === spec.metric) : null
  const label = spec.title || (metric && metric.label) || v.label || spec.metric || ''
  const cmp = spec.compare === 'previous_window' ? compareLine({ value: v.value, previous: v.previous }, v.kind) : ''
  const ignored = result && result.ignoredFilters && result.ignoredFilters.length ? `${result.ignoredFilters.join(', ')} filter not applied` : ''
  const sub = [spec.subtitle, cmp, ignored].filter(Boolean).join(' · ')
  const breakdown = v.subs.length ? v.subs.map(s => subRow(s, result && result.window, v.unit)) : undefined
  return (
    <StatTile label={label} value={formatValue(v.value, v.kind)} sub={sub || undefined} breakdown={breakdown}
      title={spec.hint || v.tooltip || undefined}
      trend={v.trend && v.trend.length ? { values: v.trend } : undefined}
      view={spec.link && !String(spec.link).startsWith('#') ? { to: spec.link } : undefined} />
  )
}
