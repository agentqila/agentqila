import React, { useEffect, useMemo, useState } from 'react'
import { apiFetch } from '../../api'
import { featuresApi } from '../../workspaceApi'
import InfoTip from '../ds/InfoTip'
import {
  RANGES, RANGE_WORDS, chunkIds, rangeSeries, bars, scaleBars, totals, peak, blockRate, altText, summary, pct, deltaWords, bucketLabel,
} from '../../ds/ruleActivity'

// The rules statistics of the Guard rules page: a rectangular chart per rule (GET /api/rules/activity; the server buckets, this draws), the
// expanded panel with a range switch, a page-level summary, and the admin's On/Off switch (the `rule_statistics` feature).
// Colour is never the only cue: fired = filled blue bar, blocked = the orange part at the foot of it, would fire = a dashed outline beside it; the numbers sit in the text alternative and the panel.

const ID = 'rule-stats'

/** The 30-day daily answer for the listed rules (in calls of 24), or why there is none: 'off' (the switch), 'error'. */
export function useRuleStats(ids, enabled, tick = 0) {
  const key = ids.join(',')
  const [state, setState] = useState({ status: 'loading', rules: {}, starts: [], unit: 'day' })
  useEffect(() => {
    if (!enabled || !ids.length) return undefined
    let dead = false
    ;(async () => {
      const rules = {}
      let starts = []
      for (const part of chunkIds(ids)) {
        const r = await apiFetch(`/api/rules/activity?range=30d&ids=${encodeURIComponent(part.join(','))}`)
        if (r.status === 403) { if (!dead) setState({ status: 'off', rules: {}, starts: [], unit: 'day' }); return }
        const d = await r.json().catch(() => null)
        if (!r.ok || !d || d.available === false || !d.rules) { if (!dead) setState({ status: 'error', rules: {}, starts: [], unit: 'day', why: (d && (d.reason || d.error)) || `HTTP ${r.status}` }); return }
        Object.assign(rules, d.rules)
        starts = d.starts || starts
      }
      if (!dead) setState({ status: 'ready', rules, starts, unit: 'day' })
    })().catch((e) => { if (!dead) setState({ status: 'error', rules: {}, starts: [], unit: 'day', why: String(e && e.message ? e.message : e) }) })
    return () => { dead = true }
  }, [key, enabled, tick]) // eslint-disable-line react-hooks/exhaustive-deps
  return enabled ? state : { status: 'off', rules: {}, starts: [], unit: 'day' }
}

/** A flat muted baseline for a rule with nothing in range (never an empty gap). */
function Baseline({ w, h }) { return <line x1="4" x2={w - 4} y1={h - 5} y2={h - 5} className="rs-base" strokeWidth="2" strokeLinecap="round" /> }

/** The bars of one series in a w x h box. `gap` between buckets; blocked is the bottom part of a fired bar, would fire sits beside it. */
function BarSet({ series, starts, unit, w, h, pad = 4, labelled = false }) {
  const list = scaleBars(bars(series), h - pad * 2 - (labelled ? 16 : 0))
  const n = list.length || 1
  const slot = (w - pad * 2) / n
  const bw = Math.max(2, Math.min(slot / 2 - 1, 22))
  const base = h - pad - (labelled ? 16 : 0)
  return (
    <g>
      <line x1={pad} x2={w - pad} y1={base} y2={base} className="rs-base" strokeWidth="1" />
      {list.map((b, i) => {
        const x = pad + i * slot + (slot - bw * 2 - 2) / 2
        const when = starts && starts[starts.length - n + i] != null ? bucketLabel(starts[starts.length - n + i], unit) : `bucket ${i + 1}`
        return (
          <g key={i}>
            <title>{`${when}: ${b.fired} fired (${b.blocked} blocked), ${b.would} would fire`}</title>
            {b.hOther > 0 ? <rect x={x} y={base - b.hFired} width={bw} height={b.hOther} className="rs-fired" /> : null}
            {b.hBlocked > 0 ? <rect x={x} y={base - b.hBlocked} width={bw} height={b.hBlocked} className="rs-blocked" /> : null}
            {b.hWould > 0 ? <rect x={x + bw + 2} y={base - b.hWould} width={bw} height={b.hWould} className="rs-would" /> : null}
          </g>
        )
      })}
    </g>
  )
}

/** The rectangular chart in a table row: about 160x48, bordered, the last seven days. */
export function MiniChart({ ruleId, name, rule, starts, unit = 'day', onOpen, open = false }) {
  const w = 160
  const h = 48
  const series = rangeSeries(rule, '7d')
  const t = totals(series)
  const quiet = !t.fired && !t.would
  const alt = altText(name, '7d', series, unit)
  return (
    <button type="button" className="rs-mini" onClick={onOpen} aria-expanded={open} aria-controls={`${ID}-panel-${ruleId}`} data-testid={`rule-chart-${ruleId}`}
      aria-label={`${alt} ${open ? 'Hide' : 'Show'} the statistics panel.`} title={alt}>
      <svg viewBox={`0 0 ${w} ${h}`} width={w} height={h} role="img" aria-hidden="true" focusable="false">
        {quiet ? <Baseline w={w} h={h} /> : <BarSet series={series} starts={starts} unit={unit} w={w} h={h} />}
      </svg>
      <span className="rs-mini-n" data-testid={`rule-chart-total-${ruleId}`}>{t.fired}</span>
    </button>
  )
}

function Legend() {
  return (
    <ul className="rs-legend" aria-label="Legend">
      <li><svg width="12" height="12" aria-hidden="true"><rect width="12" height="12" className="rs-fired" /></svg>Fired (warn and other actions)</li>
      <li><svg width="12" height="12" aria-hidden="true"><rect width="12" height="12" className="rs-blocked" /></svg>Blocked</li>
      <li><svg width="12" height="12" aria-hidden="true"><rect x="1" y="1" width="10" height="10" className="rs-would" /></svg>Would fire (shadow)</li>
    </ul>
  )
}

/** The expanded panel: title, 24 h / 7 d / 30 d, the chart (about 3:1), the numbers. 24 h asks the server for hourly buckets of this rule. */
export function StatsPanel({ ruleId, name, rule, starts, unit = 'day' }) {
  const [range, setRange] = useState('7d')
  const [hourly, setHourly] = useState(null)
  useEffect(() => {
    if (range !== '24h') return undefined
    let dead = false
    apiFetch(`/api/rules/activity?range=24h&ids=${encodeURIComponent(ruleId)}`).then((r) => r.json()).then((d) => { if (!dead) setHourly(d && d.rules ? d : { rules: {} }) }).catch(() => { if (!dead) setHourly({ rules: {} }) })
    return () => { dead = true }
  }, [range, ruleId])
  const src = range === '24h' ? (hourly && hourly.rules && hourly.rules[ruleId]) : rule
  const series = rangeSeries(src, range)
  const u = range === '24h' ? 'hour' : 'day'
  const st = range === '24h' ? (hourly && hourly.starts) : starts
  const t = totals(series)
  const p = peak(series)
  const rate = blockRate(t)
  const w = 540
  const h = 180
  const alt = altText(name, range, series, u)
  const loading = range === '24h' && !hourly
  return (
    <section className="rs-panel" id={`${ID}-panel-${ruleId}`} aria-label={`Statistics of ${name}`} data-testid={`rule-stats-${ruleId}`}>
      <header className="rs-head">
        <h4>Firings of {name}</h4>
        <div className="rs-range" role="group" aria-label="Range">
          {RANGES.map(([id, label]) => <button key={id} type="button" aria-pressed={range === id} className={range === id ? 'on' : ''} onClick={() => setRange(id)} data-testid={`rule-range-${id}`}>{label}</button>)}
        </div>
      </header>
      <div className="rs-body">
        <svg viewBox={`0 0 ${w} ${h}`} className="rs-big" role="img" aria-label={alt} focusable="false">
          {loading ? null : (t.fired || t.would) ? <BarSet series={series} starts={st} unit={u} w={w} h={h} pad={8} /> : <Baseline w={w} h={h} />}
        </svg>
        <dl className="rs-nums">
          <div><dt>Fired</dt><dd data-testid={`rule-stat-fired-${ruleId}`}>{t.fired}</dd></div>
          <div><dt>Blocked</dt><dd>{t.blocked}{rate != null ? ` (${pct(rate)})` : ''}</dd></div>
          <div><dt>Would fire</dt><dd>{t.would}</dd></div>
          <div><dt>Busiest {u}</dt><dd>{p ? `${p.fired} (${bucketLabel(st && st[st.length - series.fired.length + p.index], u) || ''})` : 'none'}</dd></div>
        </dl>
      </div>
      <Legend />
      <p className="rs-note">The {RANGE_WORDS[range]}, counted per {u} (UTC). A blocked firing is also counted as fired.</p>
    </section>
  )
}

/** The page-level summary above the table: totals, block rate and its change, rules that never fired, newly noisy rules, the five busiest. */
export function StatsSummary({ stats, names }) {
  const s = useMemo(() => summary(stats.rules, names), [stats.rules, names])
  const max = Math.max(1, ...s.top.map((r) => r.fired))
  return (
    <section className="rs-summary" aria-label="Rules at a glance" data-testid="rules-summary">
      <dl className="rs-kpis">
        <div><dt>Firings, last 7 days</dt><dd data-testid="sum-fired">{s.fired}</dd></div>
        <div><dt>Blocked share <InfoTip label="About the blocked share">Blocked firings divided by all firings in the last 7 days.</InfoTip></dt>
          <dd data-testid="sum-rate">{pct(s.rate)}<small>{deltaWords(s.rateDelta)}</small></dd></div>
        <div><dt>Rules that never fired</dt><dd data-testid="sum-never">{s.never}<small>in the last 30 days</small></dd></div>
        <div><dt>Newly noisy <InfoTip label="About newly noisy rules">Rules that fired at least 5 times in the last 7 days, at least twice as often as in the 7 days before.</InfoTip></dt>
          <dd data-testid="sum-noisy">{s.noisy.length}<small>{s.noisy.length ? s.noisy.map((id) => names[id] || id).slice(0, 2).join(', ') : 'none'}</small></dd></div>
      </dl>
      <div className="rs-top" role="group" aria-label="Busiest rules, last 7 days">
        <h4>Busiest rules <small>last 7 days</small></h4>
        {s.top.length ? (
          <ol>
            {s.top.map((r) => (
              <li key={r.id}>
                <span className="rs-top-name" title={r.name}>{r.name}</span>
                <svg viewBox="0 0 100 10" preserveAspectRatio="none" className="rs-top-bar" aria-hidden="true" focusable="false"><rect width={Math.max(2, (r.fired / max) * 100)} height="10" className="rs-fired" /></svg>
                <span className="rs-top-n">{r.fired}</span>
              </li>
            ))}
          </ol>
        ) : <p className="rs-note">No rule fired in the last 7 days.</p>}
      </div>
    </section>
  )
}

/** The admin's On/Off switch for the statistics (shown only to a person who may change it: the Features read is admin-only). */
export function StatsSwitch({ onChanged }) {
  const [row, setRow] = useState(undefined)   // undefined = unknown, null = not allowed
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const load = () => apiFetch('/api/features/control', { keepSession: true }).then((r) => (r.ok ? r.json() : null)).then((b) => {
    const f = b && (b.rows || b.features) ? (b.rows || b.features).find((x) => x.id === 'rule_statistics') : null
    setRow(f || null)
  }).catch(() => setRow(null))
  useEffect(() => { load() }, []) // eslint-disable-line react-hooks/exhaustive-deps
  if (!row) return null
  const on = !!(row.state && row.state.enabled)
  const flip = async () => {
    setBusy(true); setErr('')
    try { await featuresApi.switch({ id: 'rule_statistics', scope: 'instance', desired: on ? 'off' : 'on', kill: false }); await load(); if (onChanged) onChanged() } catch (e) { setErr(String(e && e.message ? e.message : e)) }
    setBusy(false)
  }
  return (
    <span className="rs-switch" data-testid="stats-switch">
      <button type="button" role="switch" aria-checked={on} disabled={busy} onClick={flip}>Statistics: {on ? 'On' : 'Off'}</button>
      <InfoTip label="About the statistics switch" align="right">Turns the rule graphs on or off for everyone on this install (it is the Rule statistics graphs feature). Off: the table keeps its numbers and nothing is computed.</InfoTip>
      {err ? <span role="alert" className="rs-err">{err}</span> : null}
    </span>
  )
}
