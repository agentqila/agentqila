import { useEffect, useMemo, useState } from 'react'
import PageFrame from '../components/ds/PageFrame'
import InfoTip from '../components/ds/InfoTip'
import { Link, useSearchParams } from 'react-router-dom'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer,
} from 'recharts'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch } from '../api'
import LoadingSkeleton from '../components/LoadingSkeleton'
import ScopeBar from '../components/ds/ScopeBar'
import NoData from '../components/ds/NoData'
import ShowMore from '../components/ds/ShowMore'
import useLoad from '../components/ds/useLoad'
import { usePolling } from '../components/ds/usePolling'
import UpdatedAgo from '../components/ds/UpdatedAgo'
import { fetchJson } from '../runsShared'
import useTableFilter from '../components/ds/TableFilter'
import { withScope } from '../ds/scope'
import LoadNotes, { useFailNotes } from '../components/ds/LoadNotes'
import { SecretsGraph, GraphsHiddenNote } from '../components/guard/GuardCharts'
import { pageScope, isScoped, scopeQuery, scopeWhat, scopedMissText, securityScoped, SCOPE_VIEWS } from '../ds/pageScope'

const SEVERITY_COLORS = {
  block:  'bg-red-500/10 text-red-400 border-red-500/30',
  warn:   'bg-yellow-500/10 text-yellow-400 border-yellow-500/30',
  allow:  'bg-green-500/10 text-green-400 border-green-500/30',
  info:   'bg-blue-500/10 text-blue-400 border-blue-500/30',
}

function severityBadge(level) {
  const cls = SEVERITY_COLORS[level?.toLowerCase()] || 'bg-gray-500/10 text-gray-400 border-gray-500/30'
  return (
    <span className={`px-2 py-0.5 text-xs rounded-full border ${cls}`}>
      {level || 'info'}
    </span>
  )
}

function PiiTypeBar({ type, count, total }) {
  const pct = total > 0 ? (count / total) * 100 : 0
  return (
    <div className="flex items-center gap-3 py-1.5">
      <div className="w-28 text-xs text-gray-400 truncate capitalize">{type.replace(/_/g, ' ')}</div>
      <div className="flex-1 bg-cc-surface-2 rounded h-2 overflow-hidden">
        <div
          className="h-full rounded bg-red-500"
          style={{ width: `${pct}%`, opacity: 0.75 }}
        />
      </div>
      <div className="w-8 text-xs text-gray-400 text-right">{count}</div>
    </div>
  )
}

/* Security & Safety. The scope bar picks overall (as before), one run, a few runs or one session. A scope reads the lifetime
   of those runs from the safety rows that carry their run ids; the audit log and the score trend are not recorded per
   run, so they stay overall and say so. */
export default function Security() {
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params), [params])
  const setScope = sc => setParams(withScope(params, sc))
  if (isScoped(scope)) return <SecurityScoped scope={scope} setScope={setScope} />
  return <SecurityOverall scope={scope} setScope={setScope} />
}

function SecurityScoped({ scope, setScope }) {
  const qs = scopeQuery(scope)
  const [sf] = useLoad(() => fetchJson(`/api/safety?${qs}`), [qs], { swr: `/api/safety?${qs}` })
  const [mod] = useLoad(() => fetchJson(`/api/moderation?${qs}`), [qs], { soft: null, swr: `/api/moderation?${qs}` })
  const v = useMemo(() => (sf.data ? securityScoped(sf.data, mod.data) : null), [sf.data, mod.data])
  const what = scopeWhat(scope)
  const fRuns = useTableFilter(v ? v.runs : [], ['id'], { noun: 'run' })
  const fEv = useTableFilter(v ? v.events : [], [e => (e.timestamp ? new Date(e.timestamp).toLocaleString() : ''), 'rule_name', 'action', 'source_name', 'source_type', 'run_id'], { noun: 'event' })
  return (
    <div className="space-y-6" data-testid="security-scoped">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Security &amp; Safety</h1>} />
      <UpdatedAgo loads={[sf, mod]} />
      <LoadNotes loads={[['moderation', mod]]} />
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.security} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined} />
      <GraphsHiddenNote />
      {sf.error ? <div className="text-xs text-red-400 font-mono" data-testid="security-scope-error">{scopedMissText(scope.kind, sf.error, 'security data')}</div> : null}
      {sf.loading && !v && !sf.error ? <LoadingSkeleton rows={4} /> : null}
      {v ? (
        <>
          <div className="text-[11px] font-mono text-gray-400" data-testid="security-scope-what">
            The rows recorded for {what}, over their whole life. {v.coverage}
          </div>
          <div className="grid grid-cols-2 lg:grid-cols-5 gap-4" data-testid="security-scope-tiles">
            {[
              { label: 'PII detected', value: v.pii, color: 'border-red-500/50 text-red-400' },
              { label: 'Secrets detected', value: v.secrets, color: 'border-orange-500/50 text-orange-400' },
              { label: 'Blocked requests', value: v.blocked, color: 'border-orange-500/50 text-orange-400' },
              { label: 'Guardrail triggered', value: v.guardrails, color: 'border-yellow-500/50 text-yellow-400' },
              { label: 'Content safety', value: v.moderation && v.moderation.score != null && v.withRows ? `${(v.moderation.score * 100).toFixed(0)}%` : '—', color: 'border-cyan-500/50 text-cyan-400' },
            ].map(card => (
              <div key={card.label} className={`bg-cc-surface rounded-xl border-t-2 ${card.color} p-4`}>
                <div className="text-xs font-medium text-gray-500 uppercase tracking-wide">{card.label}</div>
                <div className={`text-2xl font-bold mt-1 ${card.color.split(' ')[1]}`}>{card.value}</div>
              </div>
            ))}
          </div>
          {!v.withRows ? <NoData reason="No safety rows carry the id of these runs. Safety rows are recorded per request; a run whose requests recorded none (or recorded them without a run id) shows nothing here, and that is not a clean bill of health." /> : null}
          <div className="bg-cc-surface rounded-xl border border-cc-border p-4" data-testid="security-runs-behind">
            <h3 className="text-sm font-semibold text-gray-400 mb-2">Runs behind these figures</h3>
            {!v.runs.length ? <div className="text-xs text-gray-500">No run has safety rows.</div> : (
              <div className="space-y-2">
              {fRuns.bar}
              <table className="w-full text-xs font-mono">
                <thead><tr className="text-left text-gray-500 uppercase"><th className="py-1 pr-3">Run</th><th className="pr-3">PII</th><th className="pr-3">Secrets</th><th className="pr-3">Blocked</th><th>Guardrail</th></tr></thead>
                <tbody className="text-gray-300">{fRuns.shown.map(r => (
                  <tr key={r.id} className="border-t border-white/5">
                    <td className="py-1 pr-3"><Link to={r.to} className="text-cyan-300 hover:underline" title={r.id}>{r.id.slice(0, 8)}</Link></td>
                    <td className="pr-3">{r.pii}</td><td className="pr-3">{r.secrets}</td><td className="pr-3">{r.blocks}</td><td>{r.guardrails}</td>
                  </tr>))}</tbody>
              </table>
              </div>
            )}
            <div className="text-[11px] font-mono text-gray-500 mt-2" data-testid="security-runs-note">{v.list.note}</div>
          </div>
          <div className="bg-cc-surface rounded-xl border border-cc-border" data-testid="security-scope-events">
            <div className="px-4 py-3 border-b border-cc-border"><h3 className="text-sm font-semibold text-gray-400">Guardrail events of {what}</h3></div>
            {fEv.bar ? <div className="px-4 py-2">{fEv.bar}</div> : null}
            <div className="overflow-x-auto"><table className="w-full text-sm">
              <thead><tr className="text-left text-xs text-gray-500 uppercase"><th className="px-4 py-2">Time</th><th className="px-4 py-2">Rule</th><th className="px-4 py-2">Action</th><th className="px-4 py-2">Source</th><th className="px-4 py-2">Run</th></tr></thead>
              <tbody className="text-gray-300 divide-y divide-cc-border">
                {!v.events.length ? <tr><td colSpan={5} className="px-4 py-6 text-center text-gray-600">No guardrail events recorded for these runs. <InfoTip label="Why this list is usually empty">The proxy does not write guardrail events with a run id yet, so this list is usually empty.</InfoTip></td></tr>
                  : fEv.shown.map((e, i) => (
                    <tr key={i}><td className="px-4 py-2 text-gray-500 text-xs whitespace-nowrap">{e.timestamp ? new Date(e.timestamp).toLocaleString() : '—'}</td>
                      <td className="px-4 py-2 font-mono text-xs">{e.rule_name || '—'}</td><td className="px-4 py-2">{severityBadge(e.action)}</td>
                      <td className="px-4 py-2 text-xs text-gray-500">{e.source_name || e.source_type || '—'}</td>
                      <td className="px-4 py-2 text-xs">{e.run_id ? <Link to={`/runs/${e.run_id}`} className="text-cyan-300 hover:underline">{e.run_id.slice(0, 8)}</Link> : '—'}</td></tr>))}
              </tbody></table></div>
          </div>
          <div className="bg-cc-surface rounded-xl border border-cc-border p-4 space-y-1" data-testid="security-scope-overall-parts">
            <h3 className="text-sm font-semibold text-gray-400">Not available for a scope</h3>
            <div className="text-xs font-mono text-gray-400">Safety score over time: <NoData reason="The score trend is not stored per run; it exists only as an overall series." compact /></div>
            <div className="text-xs font-mono text-gray-400">Audit log: <NoData reason="The audit log records who did what in the dashboard, not which run it concerned, so it cannot be narrowed to runs. It is an overall list; switch to Overall to read it." compact /></div>
          </div>
        </>
      ) : null}
    </div>
  )
}

function SecurityOverall({ scope, setScope }) {
  const { safetyData, setSafetyData, auditLog, setAuditLog } = useStore(useShallow(s => ({ safetyData: s.safetyData, setSafetyData: s.setSafetyData, auditLog: s.auditLog, setAuditLog: s.setAuditLog })))
  const [loading, setLoading] = useState(true)
  const [safetyTrend, setSafetyTrend] = useState([])
  const [moderationData, setModerationData] = useState(null)
  const [readNotes, fail] = useFailNotes()

  // Paused while the tab is hidden, refreshed when shown, jittered, backing off while the read fails.
  usePolling(() => {
    async function load() {
      setLoading(true)
      const [safetyRes, auditRes] = await Promise.all([
        apiFetch('/api/safety'),
        apiFetch('/api/audit?limit=50'),
      ])
      if (safetyRes.ok) {
        const d = await safetyRes.json()
        setSafetyData(d)
        if (d.score_history) setSafetyTrend(d.score_history)
      }
      if (auditRes.ok) setAuditLog(await auditRes.json())
      apiFetch('/api/moderation').then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json() }).then(setModerationData).catch(fail('moderation'))
      setLoading(false)
    }
    return load()
  }, 30000, [])

  const piiByType = safetyData?.pii_by_type || {}
  const totalPii = Object.values(piiByType).reduce((s, v) => s + v, 0)
  const guardrailEvents = safetyData?.guardrail_events || []
  const blocked = guardrailEvents.filter(e => e.action === 'block' || e.level === 'block').length
  const warned = guardrailEvents.filter(e => e.action === 'warn' || e.level === 'warn').length
  const safetyScore = safetyData?.safety_score ?? safetyData?.score
  const fGuard = useTableFilter(guardrailEvents, [e => (e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : ''), 'rule', 'rule_name', 'type', 'action', 'level', 'agent_id', 'message', 'reason'], { noun: 'event' })
  const fAudit = useTableFilter(auditLog, [e => (e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : ''), 'event_type', 'type', 'agent_id', 'span_id', 'details', 'message', e => (e.data ? JSON.stringify(e.data) : '')], { noun: 'event' })

  if (loading && !safetyData) return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Security</h1>}>
      <LoadingSkeleton rows={6} />
    </PageFrame>
  )

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Security &amp; Safety</h1>}>
      <LoadNotes notes={readNotes} />
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.security} rangeNote="The last 24 hours, as before." note="These are overall totals. Pick a run or Session ID to see where the figures come from." />

      {/* Summary cards */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-4">
        {[
          { label: 'PII Detected', value: totalPii, color: 'border-red-500/50 text-red-400' },
          { label: 'Blocked', value: blocked, color: 'border-orange-500/50 text-orange-400' },
          { label: 'Warned', value: warned, color: 'border-yellow-500/50 text-yellow-400' },
          { label: 'Safety Score', value: safetyScore != null ? `${(safetyScore * 100).toFixed(1)}%` : '—', color: 'border-green-500/50 text-green-400' },
          { label: 'Content Safety', value: moderationData ? `${((moderationData.avg_safety_score || 1) * 100).toFixed(0)}%` : '—', color: 'border-cyan-500/50 text-cyan-400' },
        ].map(card => (
          <div key={card.label} className={`bg-cc-surface rounded-xl border-t-2 ${card.color} p-4`}>
            <div className="text-xs font-medium text-gray-500 uppercase tracking-wide">{card.label}</div>
            <div className={`text-2xl font-bold mt-1 ${card.color.split(' ')[1]}`}>{card.value}</div>
          </div>
        ))}
      </div>

      <SecretsGraph />

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* PII by type */}
        <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
          <h3 className="text-sm font-semibold text-gray-400 mb-3">PII Detection by Type</h3>
          {Object.keys(piiByType).length === 0 ? (
            <div className="text-center py-8 text-gray-600">No PII detected</div>
          ) : (
            <div>
              <ShowMore as="div" items={Object.entries(piiByType).sort((a, b) => b[1] - a[1])} limit={5} noun="type"
                render={([type, count]) => <PiiTypeBar key={type} type={type} count={count} total={totalPii} />} />
              <div className="mt-2 pt-2 border-t border-cc-border flex justify-between text-xs text-gray-500">
                <span>Total PII entities</span>
                <span className="text-red-400 font-semibold">{totalPii}</span>
              </div>
            </div>
          )}
        </div>

        {/* Safety score trend */}
        <div className="bg-cc-surface rounded-xl border border-cc-border p-4">
          <h3 className="text-sm font-semibold text-gray-400 mb-3">Safety Score Over Time</h3>
          {safetyTrend.length < 2 ? (
            <div className="text-center py-8 text-gray-600">Not enough trend data</div>
          ) : (
            <ResponsiveContainer width="100%" height={200}>
              <LineChart data={safetyTrend}>
                <CartesianGrid strokeDasharray="3 3" stroke="#243044" />
                <XAxis dataKey="time" tick={{ fill: '#6b7280', fontSize: 11 }} />
                <YAxis domain={[0, 1]} tick={{ fill: '#6b7280', fontSize: 11 }} />
                <Tooltip
                  contentStyle={{ backgroundColor: '#131a2b', border: '1px solid #243044', borderRadius: 8 }}
                  labelStyle={{ color: '#9ca3af' }}
                  itemStyle={{ color: '#e5e7eb' }}
                />
                <Line type="monotone" dataKey="score" stroke="#22c55e" dot={false} strokeWidth={2} />
              </LineChart>
            </ResponsiveContainer>
          )}
        </div>
      </div>

      {/* Content Moderation */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        <h3 className="text-gray-200 font-semibold mb-3">Content Moderation</h3>
        <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
          <div className="text-center p-3 bg-black/20 rounded">
            <div className={`text-2xl font-bold ${(moderationData?.avg_safety_score || 1) > 0.8 ? 'text-green-400' : (moderationData?.avg_safety_score || 1) > 0.5 ? 'text-yellow-400' : 'text-red-400'}`}>
              {((moderationData?.avg_safety_score || 1) * 100).toFixed(0)}%
            </div>
            <div className="text-xs text-gray-500">Safety Score</div>
          </div>
          <div className="text-center p-3 bg-black/20 rounded">
            <div className="text-2xl font-bold text-blue-400">{moderationData?.total_scanned || 0}</div>
            <div className="text-xs text-gray-500">Scanned</div>
          </div>
          <div className="text-center p-3 bg-black/20 rounded">
            <div className="text-2xl font-bold text-red-400">{moderationData?.total_blocked || 0}</div>
            <div className="text-xs text-gray-500">Blocked</div>
          </div>
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          {(moderationData?.categories || []).map(cat => (
            <span key={cat} className="px-2 py-1 bg-gray-700 text-gray-300 rounded text-xs">{cat}</span>
          ))}
        </div>
      </div>

      {/* Guardrail event log */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border">
          <h3 className="text-sm font-semibold text-gray-400">Guardrail Events</h3>
        </div>
        {fGuard.bar ? <div className="px-4 py-2">{fGuard.bar}</div> : null}
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-gray-500 uppercase">
                <th className="px-4 py-2">Time</th>
                <th className="px-4 py-2">Rule</th>
                <th className="px-4 py-2">Action</th>
                <th className="px-4 py-2">Agent</th>
                <th className="px-4 py-2">Message</th>
              </tr>
            </thead>
            <tbody className="text-gray-300 divide-y divide-cc-border">
              {guardrailEvents.length === 0 ? (
                <tr><td colSpan={5} className="px-4 py-8 text-center text-gray-600">No guardrail events</td></tr>
              ) : fGuard.shown.map((e, i) => (
                <tr key={i} className="hover:bg-white/5">
                  <td className="px-4 py-2 text-gray-500 text-xs whitespace-nowrap">
                    {e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : '—'}
                  </td>
                  <td className="px-4 py-2 font-mono text-xs">{e.rule || e.rule_name || e.type || '—'}</td>
                  <td className="px-4 py-2">{severityBadge(e.action || e.level)}</td>
                  <td className="px-4 py-2 text-xs text-gray-500">{e.agent_id || '—'}</td>
                  <td className="px-4 py-2 text-xs text-gray-400 max-w-xs truncate">{e.message || e.reason || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {/* Audit log */}
      <div className="bg-cc-surface rounded-xl border border-cc-border">
        <div className="px-4 py-3 border-b border-cc-border">
          <h3 className="text-sm font-semibold text-gray-400">Audit Log</h3>
        </div>
        {fAudit.bar ? <div className="px-4 py-2">{fAudit.bar}</div> : null}
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-left text-xs text-gray-500 uppercase">
                <th className="px-4 py-2">Time</th>
                <th className="px-4 py-2">Event</th>
                <th className="px-4 py-2">Agent</th>
                <th className="px-4 py-2">Span</th>
                <th className="px-4 py-2">Details</th>
              </tr>
            </thead>
            <tbody className="text-gray-300 divide-y divide-cc-border">
              {auditLog.length === 0 ? (
                <tr><td colSpan={5} className="px-4 py-8 text-center text-gray-600">No audit events</td></tr>
              ) : fAudit.shown.map((e, i) => (
                <tr key={i} className="hover:bg-white/5">
                  <td className="px-4 py-2 text-gray-500 text-xs whitespace-nowrap">
                    {e.timestamp ? new Date(e.timestamp).toLocaleTimeString() : '—'}
                  </td>
                  <td className="px-4 py-2">
                    <span className="px-2 py-0.5 text-xs rounded-full bg-white/10">{e.event_type || e.type || '—'}</span>
                  </td>
                  <td className="px-4 py-2 text-xs text-gray-500">{e.agent_id || '—'}</td>
                  <td className="px-4 py-2 text-xs font-mono text-gray-500 truncate max-w-[120px]">{e.span_id || '—'}</td>
                  <td className="px-4 py-2 text-xs text-gray-400 max-w-xs truncate">
                    {e.details || e.message || JSON.stringify(e.data) || '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </PageFrame>
  )
}
