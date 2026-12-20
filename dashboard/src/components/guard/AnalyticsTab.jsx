import React, { useState } from 'react'
import InfoTip from '../ds/InfoTip'
import { isLong, VISIBLE_HINT_WORDS } from '../../ds/verbosity'
import { Link } from 'react-router-dom'
import { fetchJson } from '../../runsShared'
import useLoad from '../ds/useLoad'
import Guide from '../ds/Guide'
import ShowMore from '../ds/ShowMore'
import NoData from '../ds/NoData'
import RangeSwitch from '../ds/RangeSwitch'
import { analyticsModel, analyticsGuide, ruleStrip } from '../../ds/firingAnalytics'
import { isScoped, scopeQuery, withScopeQuery, scopeWhat, scopedMissText } from '../../ds/pageScope'

const TH = 'pb-1 pr-3 font-normal text-left text-[10px] uppercase text-gray-500'

/* A row's link to its runs, or the words 'overall total'. */
function Trace({ t }) {
  return t.url ? <Link to={t.url} className="text-cyan-300 hover:underline">{t.text}</Link> : <span className="text-gray-500">{t.text}</span>
}

function Card({ title, note, children, testid }) {
  return (
    <div className="glass-card p-3" data-testid={testid}>
      <h3 className="text-sm font-bold text-white mb-1 flex items-center gap-2">{title}{isLong(note, VISIBLE_HINT_WORDS) ? <InfoTip label={`About ${title}`}>{note}</InfoTip> : null}</h3>
      {note && !isLong(note, VISIBLE_HINT_WORDS) ? <div className="text-[10px] font-mono text-gray-500 mb-2">{note}</div> : null}
      {children}
    </div>
  )
}

function RuleTable({ rows, empty, change = true }) {
  if (!rows.length) return <div className="text-[11px] font-mono text-gray-500">{empty}</div>
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[11px] font-mono">
        <thead><tr><th className={TH}>Rule</th><th className={TH}>Firings</th><th className={TH}>Share</th><th className={TH}>Split</th>{change ? <th className={TH}>Against before</th> : null}<th className={TH}>Runs</th></tr></thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.id} className="border-t border-white/5 align-top text-gray-300" data-testid={`fa-rule-${r.id}`}>
              <td className="py-1 pr-3 text-gray-200">{r.label}<div className="text-[10px] text-gray-500">{r.id}</div></td>
              <td className="pr-3">{r.count}</td><td className="pr-3">{r.share}</td><td className="pr-3">{r.split}</td>
              {change ? <td className="pr-3">{r.change}</td> : null}
              <td><Trace t={r.trace} /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function GroupTable({ g }) {
  return (
    <Card title={g.title} testid={`fa-${g.id}`}>
      {!g.rows.length ? <div className="text-[11px] font-mono text-gray-500">No firings in this range.</div> : (
        <table className="w-full text-[11px] font-mono">
          <thead><tr><th className={TH}>{g.title.replace('By ', '')}</th><th className={TH}>Firings</th><th className={TH}>Share</th><th className={TH}>Split</th><th className={TH}>Runs</th></tr></thead>
          <tbody>
            {g.rows.map(r => (
              <tr key={r.key} className="border-t border-white/5 align-top text-gray-300" data-testid={`fa-${g.id}-${r.key}`}>
                <td className="py-1 pr-3 text-gray-200">{r.label}</td><td className="pr-3">{r.count}</td><td className="pr-3">{r.share}</td><td className="pr-3">{r.split}</td>
                <td><Trace t={r.trace} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  )
}

/* Guard > Analytics: how the rules fire, from GET /api/rules/analytics. Every row links to the runs behind it or says it is an overall total. */
export default function AnalyticsTab({ scope }) {
  const [range, setRange] = useState('7d')
  const scoped = isScoped(scope)
  const qs = scopeQuery(scope)
  const [{ loading, data, error }] = useLoad(() => fetchJson(withScopeQuery(`/api/rules/analytics?range=${range}`, scope)), [range, qs])
  const m = analyticsModel(data, range)
  const g = analyticsGuide(m)
  return (
    <div className="space-y-3 text-xs font-mono" data-testid="firing-analytics">
      {scoped ? <div className="text-gray-400" data-testid="fa-scope-what">Firings of {scopeWhat(scope)} and their subagent runs in the last {range}, against the {range} before. The window applies because rule analytics is a time series; every row still names its runs.</div> : null}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-gray-300">{m ? m.total.text : loading ? 'Loading…' : ''}{m ? <> · <Trace t={m.total.trace} /></> : null}</div>
        <RangeSwitch value={range} onChange={setRange} />
      </div>
      <Guide {...g} />
      {error ? <div className="text-red-400">{scoped ? scopedMissText(scope.kind, error, 'rule analytics') : `Could not load: ${error}`}</div> : null}
      {m ? (
        <>
          <Card title="Which rules fire most" note={`Top 10 in the last ${range}, against the window before. Share is of all firings in the range.`} testid="fa-top">
            <RuleTable rows={m.topRules} empty="No rule fired in this range." />
          </Card>
          <Card title="Firings over time" note={`Per ${data.unit}, UTC. Each bar links to the runs behind it.`} testid="fa-series">
            <div className="flex items-end gap-0.5 h-24" role="list">
              {m.series.map(b => (
                <div key={b.key} role="listitem" title={b.title} className="flex-1 min-w-[3px] h-full flex items-end" data-testid="fa-bucket">
                  {b.trace.url
                    ? <Link to={b.trace.url} aria-label={b.title} className="block w-full bg-cyan-500/70 hover:bg-cyan-300" style={{ height: `${Math.max(b.h, 4)}%` }} />
                    : <span aria-label={b.title} className={`block w-full ${b.count ? 'bg-gray-500' : 'bg-white/10'}`} style={{ height: `${b.count ? Math.max(b.h, 4) : 2}%` }} />}
                </div>
              ))}
            </div>
            <div className="flex justify-between text-[10px] text-gray-500 mt-1"><span>{m.series[0] ? m.series[0].label : ''}</span><span>{m.series.length ? m.series[m.series.length - 1].label : ''}</span></div>
            <div className="text-[10px] text-gray-500">Grey bars are firings with no run (overall total).</div>
          </Card>
          <div className="grid gap-3 md:grid-cols-2">{m.groups.slice(0, 3).map(x => <GroupTable key={x.id} g={x} />)}</div>
          <div className="grid gap-3 md:grid-cols-2">{m.groups.slice(3).map(x => <GroupTable key={x.id} g={x} />)}</div>
          <Card title="By tool" testid="fa-tool">{m.tool ? <NoData reason={m.tool} /> : <div className="text-gray-500">Recorded, but not shown here yet.</div>}</Card>
          <Card title="Shadow versus enforce" note="Rules that only fired in shadow in this range are candidates to enforce; rules that did not fire at all are candidates to review." testid="fa-shadow">
            <div className="text-gray-400 mb-1">Only fired in shadow ({m.shadowOnly.length})</div>
            <RuleTable rows={m.shadowOnly} change={false} empty="No rule fired only in shadow." />
            <div className="text-gray-400 mt-2 mb-1">Active rules that did not fire{scoped ? '' : ` (${m.neverFired.length})`}</div>
            {scoped ? <NoData reason="Whether a rule fired is judged across all runs. Inside a few runs most rules simply were not triggered, so the list would say nothing about the rule. Switch to Overall to read it." compact />
              : m.neverFired.length ? (
                <ShowMore items={m.neverFired} limit={5} noun="rule" className="text-[11px] text-gray-300" render={r => <li key={r.id} data-testid={`fa-never-${r.id}`}>{r.id} <span className="text-gray-500">{r.text}</span></li>} />
              ) : <div className="text-[11px] text-gray-500">Every active rule fired in this range.</div>}
          </Card>
          <Card title="False positives" testid="fa-fp">{m.falsePositive ? <NoData reason={m.falsePositive} /> : <div className="text-gray-500">Recorded, but not shown here yet.</div>}</Card>
          <Card title="Runs with the most firings" testid="fa-runs">
            {!m.topRuns.length ? <div className="text-[11px] text-gray-500">No firing carried a run in this range.</div> : (
              <table className="w-full text-[11px] font-mono">
                <thead><tr><th className={TH}>Run</th><th className={TH}>Firings</th><th className={TH}>Split</th><th className={TH}>Client</th></tr></thead>
                <tbody>{m.topRuns.map(r => (
                  <tr key={r.id} className="border-t border-white/5 text-gray-300" data-testid={`fa-run-${r.id}`}>
                    <td className="py-1 pr-3"><Link to={r.url} className="text-cyan-300 hover:underline">{r.id.slice(0, 8)}</Link></td><td className="pr-3">{r.count}</td><td className="pr-3">{r.split}</td><td>{r.client}</td>
                  </tr>))}</tbody>
              </table>
            )}
          </Card>
        </>
      ) : null}
    </div>
  )
}

/* A small strip on a rule's detail: its firings in the last 7 days against the 7 before, linking to the runs. */
export function RuleFiringStrip({ ruleId }) {
  const [{ data, error }] = useLoad(() => fetchJson(`/api/rules/analytics?range=7d&rule=${encodeURIComponent(ruleId)}`), [ruleId])
  const s = ruleStrip(data, '7d')
  if (error || !s) return null
  return <div className="text-[11px] text-gray-400" data-testid="rule-firing-strip">Firings: {s.text} · <Trace t={s.trace} /></div>
}
