import React, { useMemo, useState } from 'react'
import InfoTip from '../components/ds/InfoTip'
import { Link, useSearchParams } from 'react-router-dom'
import ScopeBar from '../components/ds/ScopeBar'
import { withScope } from '../ds/scope'
import { pageScope, isScoped, scopeQuery, withScopeQuery, scopedMissText, runLinks, firingRunIds, SCOPE_VIEWS } from '../ds/pageScope'
import useLoad from '../components/ds/useLoad'
import { NoData, NoCell, Pill, Section, DisabledAction, TH, TD, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import { fetchJson, postJson } from '../runsShared'
import useTableFilter from '../components/ds/TableFilter'
import { channelRows, deliveryRows, failedTests } from '../ds/alertsView'
import { paramAlert } from '../ds/guardStory'
import StuckAlertsSection from '../components/ds/StuckAlerts'
import PageFrame from '../components/ds/PageFrame'

const ROUTE_COLUMNS = ['Severity', 'Scope', 'Owner', 'Sent to', 'Escalation']
const SEVERITIES = ['Critical', 'Warning', 'Info']

export default function Alerts() {
  const isAdmin = useIsAdmin()
  const [params, setParams] = useSearchParams()
  const scope = useMemo(() => pageScope(params), [params])
  const setScope = sc => setParams(withScope(params, sc))
  const scoped = isScoped(scope)
  const qs = scopeQuery(scope)
  const [ch] = useLoad(() => fetchJson('/api/rules/channels').catch(e => { throw e }), [])
  const [fr] = useLoad(() => fetchJson(withScopeQuery('/api/rules/firings?limit=100', scope)).catch(e => (scoped ? { firings: null, error: e.message } : null)), [qs])
  const behind = useMemo(() => runLinks(firingRunIds(fr.data && fr.data.firings), 0), [fr.data])
  const [results, setResults] = useState({})
  const channels = useMemo(() => channelRows(ch.data), [ch.data])
  const log = useMemo(() => deliveryRows(fr.data && fr.data.firings), [fr.data])
  const f = useTableFilter(log, ['text', 'channel', 'word', 'detail', 'runId', l => (l.when ? new Date(l.when).toLocaleString() : '')], { noun: 'delivery record', label: 'Filter deliveries', initial: paramAlert(params) })
  const readOnly = !!(ch.data && ch.data.read_only)
  // a department or workspace admin may test the channels of their own scope: the server says which (`can_test`)
  const scopedHolder = channels.some(c => c.canTest) && !isAdmin
  const canTest = (isAdmin || scopedHolder) && !readOnly
  const why = !isAdmin && !scopedHolder ? MANAGE_REASON : readOnly ? 'The dashboard is read-only' : ''
  const test = (id) => {
    setResults(r => ({ ...r, [id]: { busy: true } }))
    postJson(`/api/rules/channels/${encodeURIComponent(id)}/test`, {})
      .then(r => setResults(x => ({ ...x, [id]: { ok: r.outcome === 'done', text: r.outcome === 'done' ? 'Test message delivered' : `Test not delivered: ${r.outcome}` } })))
      .catch(e => setResults(x => ({ ...x, [id]: { ok: false, text: `Test failed: ${e.message || 'error'}` } })))
  }
  const failed = failedTests(results)
  return (
    <div className="space-y-4" data-testid="alerts-page">
      <PageFrame title="Alerts and routing" heading={<h1 className="text-lg font-bold text-white">Alerts and routing</h1>} about="Who hears about what, where, and when. Every Needs attention item has a route." />
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.alerts} rangeNote="The delivery log is the newest 100 deliveries." sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        note={scoped ? 'Only the delivery log is narrowed to these runs. Channels, routes and quiet hours are configuration, not recorded per run: they stay overall.' : 'Overall. Pick a run or Session ID to see the deliveries of its rules.'} />

      <StuckAlertsSection />

      <Section title="Channels" testid="alerts-channels"
        guide={{ answers: 'Where can alerts be delivered, and do they work?', watch: 'a channel that failed its last test', healthy: !failed, allowed: canTest, denyReason: why, action: { label: 'Send a test', to: '/guard/alerts' } }}>
        {ch.error ? <div className="text-xs text-red-400 font-mono">Could not load channels: {ch.error}</div> : ch.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading channels…</div>
          : !channels.length ? <div className="text-xs text-gray-500 font-mono">No channels configured. Rule actions that notify need one; add it under Safety, Guard, Channels.</div> : (
            <div>{channels.map(c => {
              const r = results[c.id]
              return (
                <div key={c.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-white/5 py-2 text-xs font-mono" data-testid={`alert-channel-${c.id}`}>
                  <span className="w-28 text-white font-semibold">{c.id}</span>
                  <span className="flex-1 min-w-[12rem] text-gray-400 truncate" title={c.target}>{c.kind}: {c.target}</span>
                  <Pill tone={r ? (r.busy ? 'info' : r.ok ? 'ok' : 'bad') : 'plain'}>{r ? (r.busy ? 'Testing' : r.ok ? 'Last test passed' : 'Last test failed') : 'Not tested in this session'}</Pill>
                  {c.testable
                    ? <button type="button" disabled={!canTest || !c.canTest || (r && r.busy)} title={c.canTest ? why : 'Needs a scope administrator'} onClick={() => test(c.id)}
                      className="px-2.5 py-1 rounded border border-cyan-500/30 text-cyan-200 text-xs disabled:opacity-50 disabled:cursor-not-allowed">Test-send</button>
                    : <span className="text-gray-600" title="The status line has nothing to send to">No test for the status line</span>}
                  <span className="min-w-[8rem] text-gray-400">{r && !r.busy ? r.text : ''}</span>
                  {!canTest ? <span className="text-[10px] text-gray-600">{why}</span> : null}
                </div>)
            })}</div>)}
        <div className="text-[10px] text-gray-600 font-mono">Edit channels under Safety, Guard, Channels. <InfoTip label="About channels">Channels are shared with Guard rule actions; add or edit them under Safety, Guard, Channels.</InfoTip></div>
      </Section>

      <Section title="Routing rules" testid="alerts-routes"
        guide={{ answers: 'Which alerts go to whom?', watch: 'a severity with no route', allowed: false, denyReason: 'Edit via cc.config.json until config API lands', action: { label: 'Add a route', to: '/guard/alerts' } }}>
        <div className="overflow-x-auto"><table className="w-full text-xs font-mono min-w-[40rem]">
          <thead><tr>{ROUTE_COLUMNS.map(c => <th key={c} className={TH}>{c}</th>)}</tr></thead>
          <tbody>{SEVERITIES.map(s => (
            <tr key={s} className="border-t border-white/5 text-gray-300">
              <td className={TD}><Pill tone={s === 'Critical' ? 'bad' : s === 'Warning' ? 'warn' : 'info'}>{s}</Pill></td>
              <td className={TD} colSpan={4}><NoCell id="alerts.routes" label={`No route for ${s}`} /></td>
            </tr>))}</tbody>
        </table></div>
        <NoData id="alerts.routes" />
        <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs font-mono text-gray-400 border-t border-white/5 pt-2">
          <span><b className="text-white">Quiet hours:</b> <NoCell id="alerts.quiet" label="not set" /></span>
          <span><b className="text-white">Escalation:</b> <NoCell id="alerts.quiet" label="not set" /></span>
        </div>
        <DisabledAction label="Add a route" reason="Alert routes are set in the configuration file for now" planned />
      </Section>

      <Section title="Where each Needs attention item would be sent" testid="alerts-items"
        guide={{ answers: 'Would anyone actually be told about each open item?', watch: 'an item routed to nobody, or only to a muted channel', allowed: false, denyReason: 'Needs alert routes first', action: { label: 'Add a route', to: '/guard/alerts' } }}>
        <NoData id="alerts.items" />
      </Section>

      <Section title="Delivery log" testid="alerts-log" hint="Deliveries of Guard rule actions. Needs attention items are not sent anywhere yet."
        guide={{ answers: 'Were alerts delivered and acknowledged?', watch: 'failed deliveries, or no acknowledgement', healthy: !log.some(l => l.tone === 'bad'), action: { label: 'Open the failing channel', to: '/guard' } }}>
        {scoped && fr.data && fr.data.error ? <div className="text-xs text-red-400 font-mono" data-testid="alerts-scope-error">{scopedMissText(scope.kind, fr.data.error, 'deliveries')}</div> : null}
        {fr.loading ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading deliveries…</div> : !log.length ? <div className="text-xs text-gray-500 font-mono">{scoped ? 'No rule deliveries recorded for these runs.' : 'No rule deliveries recorded.'}</div> : (
          <div className="space-y-2">
          {f.bar}
          <table className="w-full text-xs font-mono">
            <thead><tr><th className={TH}>When</th><th className={TH}>What</th><th className={TH}>Channel</th><th className={TH}>State</th><th className={TH}>Run</th></tr></thead>
            <tbody>{f.shown.slice(0, 50).map(l => (
              <tr key={l.key} className="border-t border-white/5 text-gray-300">
                <td className={TD}>{l.when ? new Date(l.when).toLocaleString() : '-'}</td><td className={TD}>{l.text}</td><td className={TD}>{l.channel}</td>
                <td className={TD}><Pill tone={l.tone}>{l.word}</Pill>{l.detail ? <span className="text-gray-500"> {l.detail}</span> : null}</td>
                <td className={TD}>{l.runId ? <Link to={`/runs/${l.runId}`} className="text-cyan-300 hover:underline" title={l.runId}>{l.runId.slice(0, 8)}</Link> : <span className="text-gray-600" title="This firing carries no run: an overall total">overall</span>}</td>
              </tr>))}</tbody>
          </table></div>)}
        {scoped && behind.links.length ? <div className="text-[11px] font-mono text-gray-500" data-testid="alerts-runs-behind">Runs behind the deliveries shown: {behind.links.map(l => <Link key={l.id} to={l.to} className="text-cyan-300 hover:underline mr-2" title={l.id}>{l.short}</Link>)} {behind.note}</div> : null}
        <NoData id="alerts.delivery" />
      </Section>
    </div>
  )
}
