import React, { useEffect, useMemo, useState } from 'react'
import { askConfirm } from '../components/ds/askConfirm'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import { useStore } from '../store'
import { arr, fetchJson, errText, sendJson, fmtRestart, fmtCheckpoint, fmtWhen, staleNote, SUBAGENT_BLOCK_NOTE } from '../runsShared'
import RulesTab from '../components/guard/RulesTab'
import ChannelsTab from '../components/guard/ChannelsTab'
import FiringsTab from '../components/guard/FiringsTab'
import AnalyticsTab from '../components/guard/AnalyticsTab'
import GuardGraphs from '../components/guard/GuardCharts'
import CacheMissesTab from '../components/guard/CacheMissesTab'
import QualityMonitorTab from '../components/guard/QualityMonitorTab'
import ProxyOpsPanel from '../components/ProxyOpsPanel'
import { DataHandledLive } from '../components/ds/DataHandled'
import ScopeBar from '../components/ds/ScopeBar'
import NoData from '../components/ds/NoData'
import InfoTip from '../components/ds/InfoTip'
import Collapsible from '../components/ds/Collapsible'
import { withScope } from '../ds/scope'
import { pollWhileVisible } from '../ds/polling'
import { pageScope, isScoped, scopeQuery, withScopeQuery, scopeWhat, scopedMissText, SCOPE_VIEWS } from '../ds/pageScope'

const RESTART_POLL_MS = 15000 // the restart probe calls the proxy: poll it on a timer, not on every live event
const TABS = [['rules', 'Rules'], ['channels', 'Channels'], ['firings', 'Firings'], ['analytics', 'Analytics'], ['cache-misses', 'Cache misses'], ['quality-monitor', 'Quality monitor'], ['operations', 'Operations']]
const btn = 'px-2 py-0.5 rounded border border-white/10 hover:text-white disabled:opacity-40'

/* Guard page: the rule builder (built-in limits are rules too), restart safety and stopped runs. */
export default function Guard() {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [stops, setStops] = useState({ data: null, error: null, readOnly: true })
  const [rulesErr, setRulesErr] = useState('')
  const [restart, setRestart] = useState(null)
  const [msg, setMsg] = useState({ text: '', error: false })
  const [tick, setTick] = useState(0)
  const [params, setParams] = useSearchParams()
  // ?tab= opens an inner tab (a chart links to the Rules tab this way); no other change to how the tabs work
  const urlTab = TABS.some(([id]) => id === params.get('tab')) ? params.get('tab') : null
  const [tab, setTab] = useState(urlTab || 'rules')
  useEffect(() => { if (urlTab) setTab(urlTab) }, [urlTab])
  // a tab click writes ?tab= (replace, not push) so the address and a Rules click-through agree; only known tabs are accepted
  const pickTab = (id) => { setTab(id); const p = new URLSearchParams(params); p.set('tab', id); setParams(p, { replace: true }) }
  const scope = useMemo(() => pageScope(params), [params])
  const setScope = (sc) => setParams(withScope(params, sc))
  const scoped = isScoped(scope)
  const qs = scopeQuery(scope)

  useEffect(() => {
    let dead = false
    // read_only comes from a second request that may fail on its own without blanking the stopped runs
    fetchJson('/api/rules').then((r) => { if (!dead) { setStops((c) => ({ ...c, readOnly: !!r.read_only })); setRulesErr('') } }).catch((e) => { if (!dead) setRulesErr(errText(e)) })
    fetchJson(withScopeQuery('/api/guard/stops', scope))
      .then((s) => { if (!dead) setStops((c) => ({ ...c, data: arr(s.stops), error: null })) })
      .catch((e) => { if (!dead) setStops((c) => ({ ...c, error: errText(e) })) })
    return () => { dead = true }
  }, [debounced, tick, qs])

  useEffect(() => {
    let dead = false
    const load = () => fetchJson('/api/guard/restart')
      .then((d) => { if (!dead) setRestart(d) })
      .catch(() => { if (!dead) setRestart({ reachable: false }) })
    const stop = pollWhileVisible(load, RESTART_POLL_MS)  // first read now; paused while hidden; one probe in flight
    return () => { dead = true; stop() }
  }, [tick])

  const resume = async (id) => {
    if (!(await askConfirm({ title: `Resume run ${id.slice(0, 8)}`, body: 'Its requests are forwarded again within about 5 seconds.', confirmLabel: 'Resume run' }))) return
    sendJson(`/api/guard/stops/${id}`, 'DELETE')
      .then(() => { setMsg({ text: 'Resumed. The proxy forwards its requests again within ~5 s.', error: false }); setTick((t) => t + 1) })
      .catch((e) => setMsg({ text: errText(e), error: true }))
  }
  const stopList = stops.data || []

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Guard</h1>} chips={
<InfoTip label="How rules work" testid="guard-howto">
  <div><span className="text-gray-200">Shadow</span>: the rule only records what it would have done — new rules and templates that change, block or slow requests start this way.</div>
  <div className="mt-1"><span className="text-amber-300">Warn</span> forwards the request unchanged; <span className="text-red-300">block</span> returns an error to the client instead of forwarding it. {SUBAGENT_BLOCK_NOTE}</div>
  <div className="mt-1">Changes reach the proxy within ~5 s. Built-in rules can be edited, turned off and reset, not deleted.</div>
</InfoTip>
    }>
      <div>
        <div className="cc-text-label text-gray-500 font-mono">When something happens, do something. <InfoTip label="About Guard rules">Rules the proxy (and apps using the runtime or Node guard) check on every request: when something happens, do something.</InfoTip></div>
        <div className="cc-text-label font-mono"><Link to="/debug/setup" className="text-cyan-300 hover:underline" data-testid="guard-debug-setup-link">Want to hold a request and look at it first? Debug setup →</Link></div>
      </div>
      <div className="glass-card px-3 py-2 text-xs font-mono flex flex-wrap items-center gap-x-3 gap-y-1" data-testid="guard-status">
        <span><span className="text-gray-400">Restart: </span>
          <span className={restart && restart.reachable && !restart.safe_to_restart ? 'text-amber-300' : 'text-gray-200'}>{restart ? fmtRestart(restart) : 'checking…'}</span>
          {restart && fmtCheckpoint(restart) ? <InfoTip className="ml-1" label="Checkpoint detail" testid="restart-checkpoint">{fmtCheckpoint(restart)}</InfoTip> : null}
        </span>
        <span className={stopList.length ? 'text-amber-300' : 'text-gray-400'} data-testid="guard-stopped-count">Stopped runs: {stops.data === null ? '…' : stopList.length}</span>
      </div>
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.guard} rangeNote={tab === 'analytics' ? 'Set on the Analytics tab.' : undefined}
        note={scoped ? 'Firings, analytics and stopped runs below are narrowed to these runs. Rules, channels, restart safety and data handled are not recorded per run: they stay overall.' : 'Overall. Pick a run or Session ID to narrow Firings, Analytics and Stopped runs to it.'} />
      {scoped ? <div className="glass-card p-3 cc-text-label font-mono text-gray-500" data-testid="guard-data-handled-overall">Data handled: <NoData reason="What the pattern rules found in traffic is counted across the organisation; the rows carry no run key, so it cannot be narrowed to runs. Switch to Overall to read it." compact /></div> : <DataHandledLive scoped />}
      <GuardGraphs scoped={scoped} />
      <div role="tablist" className="flex gap-1 text-xs font-mono">
        {TABS.map(([id, label]) => (
          <button key={id} type="button" role="tab" data-testid={`tab-${id}`} aria-selected={tab === id} onClick={() => pickTab(id)}
            className={`px-3 py-1 rounded border ${tab === id ? 'border-cyan-400 text-white' : 'border-white/10 text-gray-400 hover:text-white'}`}>{label}</button>
        ))}
      </div>
      {scoped && (tab === 'rules' || tab === 'channels' || tab === 'cache-misses' || tab === 'quality-monitor') ? <div className="cc-text-label font-mono text-gray-500" data-testid="guard-config-overall">Overall <InfoTip label="Why this tab does not change with the scope">{tab === 'rules' ? 'Rules' : tab === 'channels' ? 'Channels' : tab === 'quality-monitor' ? 'Quality monitor' : 'Cache misses'} {tab === 'cache-misses' || tab === 'quality-monitor' ? 'are shown for the whole workspace' : 'are configuration, not recorded per run'}: this tab is the same for every scope. Firings and Analytics are narrowed to {scopeWhat(scope)}.</InfoTip></div> : null}
      {tab === 'rules' ? <RulesTab /> : tab === 'channels' ? <ChannelsTab /> : tab === 'analytics' ? <AnalyticsTab scope={scope} /> : tab === 'cache-misses' ? <CacheMissesTab /> : tab === 'quality-monitor' ? <QualityMonitorTab /> : tab === 'operations' ? <ProxyOpsPanel refreshKey={tick} /> : <FiringsTab scope={scope} />}
      {msg.text ? <div className={`text-xs font-mono ${msg.error ? 'text-red-400' : 'text-cyan-300'}`}>{msg.text}</div> : null}
      {rulesErr ? <div data-testid="guard-readonly-error" className="text-amber-300 cc-text-label font-mono">Could not check whether this dashboard is read-only ({rulesErr}); Resume stays disabled.</div> : null}
      <Collapsible key={stopList.length ? 'has-stops' : 'no-stops'} testid="guard-stops" defaultOpen
        title={`Stopped runs${scoped ? ` of ${scopeWhat(scope)}` : ''}`} summary={stops.data === null ? '' : stopList.length ? `${stopList.length} stopped` : 'none'} className="!p-3 text-xs font-mono">
        {stops.data === null && !stops.error ? <div className="text-cyan-400 animate-pulse">Loading stopped runs…</div> : null}
        {stops.data === null && stops.error ? <div className="text-red-400">{scoped ? scopedMissText(scope.kind, stops.error, 'stopped runs') : `Could not load: ${stops.error}`}</div> : null}
        {stops.data !== null && stops.error ? <div className="text-gray-500 mb-1">{staleNote(stops.error)}</div> : null}
        {stops.data !== null && !stopList.length ? <div className="text-gray-500">{scoped ? 'None of these runs is stopped.' : 'None. Stop a run or subagent from its run page.'}</div> : null}
        {stopList.map((s) => (
          <div key={s.run_id} className="flex gap-2 items-center">
            <Link to={`/runs/${s.run_id}`} className="text-cyan-300 hover:underline">{s.run_id.slice(0, 8)}</Link>
            <span className="text-gray-500">{fmtWhen(s.stopped_at)} {s.note}</span>
            <button type="button" disabled={stops.readOnly} onClick={() => resume(s.run_id)} className={btn}>Resume</button>
          </div>
        ))}
      </Collapsible>
    </PageFrame>
  )
}
