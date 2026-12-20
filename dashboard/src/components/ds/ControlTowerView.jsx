import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { fmtTime } from '../../ds/format'
import { Link, useSearchParams } from 'react-router-dom'
import { apiFetch } from '../../api'
import { pollWhileVisible } from '../../ds/polling'
import { useNow } from './usePolling'
import StatTile from './StatTile'
import ControlTowerLevels from './ControlTowerLevels'
import { upFirst, defLabel, defTip } from '../../ds/metricDefs'
import InfoTip from './InfoTip'
import { Pill } from './Wf'
import { statusInfo, freshnessBadge, drillPage, filterOptions, viewPath, runsText, burnText, stateLabel, applicationPage, trackedRows,
  ALERT_ACTIONS, alertRows } from '../../ds/monitorView'
import { drillTargets, pickWorkspace, groupSignals, verdictLine, spendText, savingsTile, causeRows, platformRows,
  changeFeed, alertTarget, TONE, rollupReads, isFullLoad } from '../../ds/controlTower'

/* The Control tower of the organization roll-up (local: the one workspace of a single-user install; shared: the org).
   The server decides every status (Rust); this page groups them honestly: Needs attention (red/amber, a plain sentence
   and a button to what explains it), Healthy (green with data, one line), Not set up (green only because nothing is
   configured: muted, never green). Every number, signal, alert and cause is a link to the page that shows it, with the
   filter already applied (ds/controlTower.js, covered by a dead-link test). */

const REFRESH_MS = 60_000
const select = 'rounded border border-white/20 bg-[#0b1220] px-2 py-1 text-xs text-gray-200'
const btn = 'rounded border border-white/20 px-2 py-1 text-xs text-gray-200 hover:bg-white/10'
const link = 'text-cyan-300 hover:underline'

function Go({ to, children, primary = false, testid }) {
  if (!to) return null
  return <Link to={to} data-testid={testid}
    className={primary ? 'inline-flex items-center rounded border border-cyan-400/50 bg-cyan-400/10 px-3 py-1.5 text-xs font-bold text-cyan-200 hover:bg-cyan-400/20' : `text-xs font-mono ${link}`}>{children}{primary ? '' : ' →'}</Link>
}

function useAgo(at) {
  const now = useNow(5000)
  if (!at) return ''
  const s = Math.max(0, Math.round((now - at) / 1000))
  return s < 5 ? 'just now' : s < 90 ? `${s - (s % 5)} s ago` : `${Math.round(s / 60)} min ago`
}

function Verdict({ line, view, asOf, alertsCount, action }) {
  const tone = TONE[line.tone] || TONE.unknown
  return <section className={`glass-card border border-l-4 p-4 flex flex-wrap items-center gap-4 ${tone.cls}`} data-testid="ct-verdict" data-tone={line.tone} aria-label="Verdict">
    <span className={`flex h-12 w-12 shrink-0 items-center justify-center rounded-full border text-2xl leading-none ${tone.badge}`} aria-hidden="true">{tone.shape}</span>
    <div className="min-w-0 flex-1">
      <h2 className="text-lg font-bold text-white" data-testid="ct-verdict-title">{line.title}</h2>
      {line.sub ? <p className="text-sm text-gray-300 mt-0.5">{line.sub}</p> : null}
      <p className="cc-text-meta text-gray-400 font-mono mt-1">
        {asOf ? `As of ${asOf}` : ''}{alertsCount ? <> · <a href="#ct-alerts" className={link}>{alertsCount} {alertsCount === 1 ? 'alert' : 'alerts'}</a></> : ' · no alerts'}
        {view ? <> · <span title={freshnessBadge(view).title}>{freshnessBadge(view).label.toLowerCase()} facts</span></> : null}
      </p>
    </div>
    {action ? <Go to={action.to} primary testid="ct-verdict-action">{action.text}</Go> : null}
  </section>
}

const STATE_MARK = { ok: ['●', 'text-emerald-300', 'OK'], bad: ['■', 'text-red-300', 'Needs attention'], off: ['○', 'text-gray-400', 'Off'], unknown: ['◌', 'text-gray-400', 'Not reported'] }

function PlatformHealth({ p, target }) {
  if (!p.rows.length) return null
  const bad = p.rows.filter((r) => r.state === 'bad')
  const head = p.reachable === false ? 'The proxy is not answering' : bad.length ? `${bad.length} of ${p.rows.length} platform checks need attention` : 'Platform healthy'
  return <section className={`glass-card p-4 space-y-2 ${bad.length ? 'border border-red-400/40' : ''}`} data-testid="ct-platform" aria-label="Platform health">
    <div className="flex flex-wrap items-center gap-2">
      <h3 className="text-sm font-bold text-white">Platform health</h3>
      <InfoTip label="About platform health">Is the proxy up and actually connected to the runtime? Each row is read from the proxy's own status. A row that is switched off is not a problem; one that is not reported is not a pass.</InfoTip>
      <span className={`text-xs ${bad.length ? 'text-red-300' : 'text-emerald-300'}`}>{head}</span>
      <span className="ml-auto"><Go to={target && target.sources} testid="ct-platform-sources">Per-source detail</Go></span>
    </div>
    {bad.length ? <ul className="space-y-2">{bad.map((r) => <li key={r.id} className="rounded border border-red-400/30 bg-red-400/5 p-3 flex flex-wrap items-start gap-3" data-testid={`ct-platform-bad-${r.id}`}>
      <span className="text-red-300" aria-hidden="true">■</span>
      <div className="min-w-0 flex-1"><div className="text-sm font-bold text-white">{r.label}</div><p className="text-sm text-gray-300 break-words">{r.text}</p></div>
      <Go to={r.to} primary>{r.action || 'Open'}</Go></li>)}</ul> : null}
    <ul className="flex flex-wrap gap-1.5" aria-label="Platform checks">{p.rows.filter((r) => r.state !== 'bad').map((r) => {
      const [shape, cls, word] = STATE_MARK[r.state] || STATE_MARK.unknown
      return <li key={r.id} title={r.text} data-testid={`ct-platform-${r.id}`} className="inline-flex items-center gap-1.5 rounded-full border border-white/10 bg-white/5 px-2.5 py-1 text-xs text-gray-200">
        <span className={cls} aria-hidden="true">{shape}</span>{r.label}<span className="text-gray-500">· {r.state === 'ok' ? r.text : word}</span></li>
    })}</ul>
  </section>
}

function TileLink({ to, label, children }) {
  return to ? <Link to={to} className="block rounded-lg focus:outline-none focus:ring-2 focus:ring-cyan-400/50 hover:ring-1 hover:ring-cyan-400/30" aria-label={label}>{children}</Link> : children
}

function Causes({ rows, note }) {
  if (!rows.length) return null
  return <div className="mt-2 space-y-1" data-testid="ct-causes">
    <div className="cc-text-meta uppercase tracking-wider text-gray-500 font-mono">Top {rows.length === 1 ? 'cause' : 'causes'}</div>
    <ul className="space-y-1">{rows.map((c) => <li key={c.key} className="flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
      {c.to ? <Link to={c.to} className={`${link} break-words`}>{c.text}</Link> : <span className="text-gray-200 break-words">{c.text}</span>}
      <span className="text-gray-400 text-xs">{c.count}</span></li>)}</ul>
    {note ? <p className="text-xs text-gray-400">{note}</p> : null}
  </div>
}

function AttentionCard({ a, causes, note }) {
  const tone = a.id === 'red' ? 'red' : a.id === 'amber' ? 'amber' : 'unknown'
  return <article className={`glass-card border p-4 flex flex-col gap-2 ${TONE[tone].cls}`} data-testid={`ct-attention-${a.key}`} data-status={a.id}>
    <div className="flex items-center gap-2"><span aria-hidden="true">{a.shape}</span><h4 className="text-base font-bold text-white">{a.label}</h4>
      <Pill tone={tone === 'red' ? 'bad' : tone === 'amber' ? 'warn' : 'plain'}>{a.statusLabel}</Pill></div>
    <p className="text-sm text-gray-200 break-words">{a.explanation}</p>
    {causes ? <Causes rows={causes} note={note} /> : null}
    <div className="mt-auto pt-1"><Go to={a.to} primary testid={`ct-action-${a.key}`}>{a.action}</Go></div>
  </article>
}

function Cards({ title, rows, label, to, extra }) {
  if (!rows || !rows.length) return null
  return <section className="space-y-2" aria-label={title}>
    <h3 className="text-sm font-bold text-white">{title}</h3>
    <ul className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">{rows.map((r) => {
      const s = statusInfo(r.status, r.reason, r.explanation); const dest = drillPage(r.drill)
      return <li key={r.id} className="glass-card p-3 space-y-1 min-w-0" data-testid={`ct-${label}-${r.id}`}>
        <div className="flex items-center gap-2 min-w-0"><span className={s.cls.split(' ').pop()} aria-hidden="true">{s.shape}</span>
          <h4 className="text-sm font-bold text-white break-words min-w-0">{dest ? <Link to={dest} className={link}>{r.name}</Link> : r.name}</h4>
          <span className="ml-auto text-xs text-gray-400 whitespace-nowrap">{s.label}</span></div>
        <p className="text-xs text-gray-300 break-words">{r.explanation}</p>
        <p className="text-xs text-gray-400 break-words">{runsText(r.figures)} · {burnText(r.figures)}</p>
      </li>
    })}</ul>
  </section>
}

// `initial` seeds the answers for a render test (effects do not run in a server render); the page never passes it.
// `headerExtra` (a node in the page header: the Dashboard | Classic switch) and `tilesSlot` ((win) => node, replaces the four tiles with
// the widget dashboard of the Dashboard view) are passed by ControlTowerPage only; without them this is the Classic page, unchanged.
export default function ControlTowerView({ collapsed = false, initial = {}, headerExtra = null, tilesSlot = null }) {
  const mode = collapsed ? 'local' : 'shared'
  const [params, setParams] = useSearchParams()
  const [options, setOptions] = useState(null)
  const win = ['24h', '7d', '30d'].includes(params.get('window')) ? params.get('window') : '7d'
  const [severity, setSeverity] = useState('')
  const [view, setView] = useState(initial.view || null)
  const [error, setError] = useState(initial.error || '')
  const [insights, setInsights] = useState(initial.insights || null)
  const [platform, setPlatform] = useState(initial.platform || null)
  const [insightsFailed, setInsightsFailed] = useState(!!initial.insightsFailed)
  const busy = useRef(false)  // a load is in flight
  const lastWin = useRef(win)
  const [loadedAt, setLoadedAt] = useState(0)
  const [tick, setTick] = useState({ poll: 0, manual: false })
  const [copied, setCopied] = useState(false)
  const ago = useAgo(loadedAt)
  const refresh = useCallback(() => setTick((t) => ({ poll: t.poll, manual: true })), [])

  useEffect(() => { let live = true
    apiFetch('/api/monitor/options').then((r) => (r.ok ? r.json() : null)).then((o) => { if (live) setOptions(o) }, () => {})
    return () => { live = false } }, [])

  useEffect(() => {  // the roll-up (Rust's statuses) and what explains it; a refresh keeps the old answer on screen
    let live = true
    const ctl = new AbortController()
    const { poll, manual } = tick
    if (poll === 0 && !manual) { setView(null); setInsights(null) }
    setError('')
    busy.current = true
    const json = async (r) => (r.ok ? r.json() : null)
    const winChanged = lastWin.current !== win
    lastWin.current = win
    const reads = rollupReads({ win, full: winChanged || isFullLoad(poll, manual) }).map(({ key, path }) => {
      const get = apiFetch(path, { signal: ctl.signal })
      if (key === 'view') return get.then(async (r) => {
        const body = await r.json().catch(() => ({}))
        if (!live) return
        if (!r.ok) setError(r.status === 403 ? 'This view needs an organization-wide role.' : (body.error || 'Could not load the roll-up.'))
        else { setView(collapsed ? { ...body, name: 'Actions' } : body); setLoadedAt(Date.now()) }
      }, () => { if (live) setError('Could not load the roll-up.') })
      const set = { insights: setInsights, platform: setPlatform }[key]
      return get.then(json).then((b) => { if (live) { set(b); if (key === 'insights') setInsightsFailed(!b) } },
        () => { if (live) { if (key === 'platform') setPlatform(null); if (key === 'insights') setInsightsFailed(true) } })
    })
    Promise.allSettled(reads).then(() => { if (live) busy.current = false })
    return () => { live = false; ctl.abort() }
  }, [win, tick, collapsed])

  // every minute, paused while the tab is hidden; coming back to the tab reloads at once. A tick is skipped while a load is
  // still in flight, so a slow server is not stacked with requests.
  useEffect(() => pollWhileVisible(() => { if (!busy.current) setTick((t) => ({ poll: t.poll + 1, manual: false })) }, REFRESH_MS, { immediate: false }), [])

  const [tracked, setTracked] = useState({ rows: [], tick: 0, note: '' })
  useEffect(() => {
    if (collapsed) return undefined
    let live = true
    apiFetch('/api/monitor/alert-states').then((r) => (r.ok ? r.json() : null)).then((b) => { if (live) setTracked((t) => ({ ...t, rows: (b && b.alerts) || [] })) }, () => {})
    return () => { live = false }
  }, [tracked.tick, collapsed, tick])
  const actOn = (row, action) => apiFetch(`/api/monitor/alert-states/${encodeURIComponent(row.key)}/${action}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_version: row.version }) })
    .then(async (r) => { const b = await r.json().catch(() => ({}))
      setTracked((t) => ({ ...t, tick: t.tick + 1, note: r.ok ? '' : r.status === 403 ? 'Only an org admin or the department admin can change this alert.' : (b.error || 'The change failed.') })) },
    () => setTracked((t) => ({ ...t, note: 'The change failed.' })))

  const ws = mode === 'shared' ? pickWorkspace(view) : null
  const target = useMemo(() => drillTargets({ mode, win, ws }), [mode, win, ws])
  const groups = useMemo(() => (view ? groupSignals(view, target) : null), [view, target])
  const plat = useMemo(() => platformRows(platform, target), [platform, target])
  const line = verdictLine(view, groups, plat.bad)
  const f = (view && view.figures) || {}
  const opts = filterOptions(options)
  const alerts = (view && view.alerts || []).filter((a) => !severity || a.severity === severity)
  const alertList = alertRows(alerts, null, collapsed).map((r, i) => ({ ...r, to: alertTarget(alerts[i], target, mode) }))
  const cause = causeRows(insights, target, mode)
  const sv = savingsTile(insights && insights.savings)
  const feed = changeFeed(insights && insights.changes, target)
  const firstAction = groups && groups.attention[0] ? { text: groups.attention[0].action, to: groups.attention[0].to } : (plat.bad ? plat.rows.find((r) => r.state === 'bad') && { text: plat.rows.find((r) => r.state === 'bad').action, to: plat.rows.find((r) => r.state === 'bad').to } : null)
  const asOf = view && Number.isFinite(view.as_of) ? fmtTime(view.as_of, { year: true }) : ''
  const setWindow = (v) => { const p = new URLSearchParams(params); if (v === '7d') p.delete('window'); else p.set('window', v); setParams(p, { replace: true }) }
  const copy = () => { try { navigator.clipboard.writeText(window.location.href).then(() => { setCopied(true); setTimeout(() => setCopied(false), 2000) }, () => {}) } catch { /* no clipboard */ } }
  const trackedHere = trackedRows(tracked.rows, 'org', null)
  const winWords = { '24h': 'the last 24 hours', '7d': 'the last 7 days', '30d': 'the last 30 days' }[win]
  const causesFor = (key) => (key === 'runs' ? [cause.failed, ''] : key === 'policy' ? [cause.denied, cause.deniedNote] : [null, ''])

  return <div className="space-y-4" data-testid={`monitor-org`}>
    <header className="flex flex-wrap items-end gap-3">
      <div className="min-w-0 mr-auto"><h1 className="text-lg font-bold text-white">{collapsed ? 'Actions' : 'Control tower'}</h1>
        <p className="text-xs text-gray-500 font-mono">{collapsed ? 'Is this install healthy, and if not, where to look.' : 'The organization at a glance, and where to look when something is wrong.'}</p></div>
      <label className="text-xs text-gray-400">Time range <select className={select} value={win} onChange={(e) => setWindow(e.target.value)} data-testid="ct-window">
        {opts.windows.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
      <button type="button" className={btn} onClick={refresh} data-testid="ct-refresh">Refresh</button>
      <button type="button" className={btn} onClick={copy} data-testid="ct-copy">{copied ? 'Link copied' : 'Copy link'}</button>
      <span className="text-xs text-gray-500 font-mono" data-testid="ct-updated" aria-live="polite">{loadedAt ? `Updated ${ago}` : ''}</span>
      {headerExtra}
    </header>
    {!collapsed && !initial.view && !initial.error ? <ControlTowerLevels at={{ level: 'org' }} /> : null}
    {error ? <p role="alert" className="text-sm text-amber-300">{error}</p> : null}
    {!view && !error ? <p className="text-sm text-gray-400">Loading the roll-up…</p> : null}
    {view && groups ? <>
      <Verdict line={line} view={view} asOf={asOf} alertsCount={view.alerts ? view.alerts.length : 0} action={firstAction} />
      <PlatformHealth p={plat} target={target} />
      {tilesSlot ? tilesSlot(win) : <div className="grid gap-3 sm:grid-cols-2" data-testid="ct-tiles">
        <TileLink to={target.cost} label="Spend, open cost"><StatTile testid="ct-tile-spend" label={`${upFirst(defLabel(f, "spend", "Spend"))} · this month`} title={defTip(f, "spend")} value={spendText(f.spent_micros)}
          sub={Number.isFinite(f.limit_micros) && f.limit_micros > 0 ? burnText(f) : 'No budget is set'}><span className="cc-text-meta font-mono text-cyan-300">Open cost →</span></StatTile></TileLink>
        <TileLink to={target.savings} label="Savings, open compression savings"><StatTile testid="ct-tile-savings" label={`Saved by compression`} value={sv.value} tone={sv.none ? 'text-gray-300' : 'text-emerald-300'}
          sub={sv.sub}><span className="cc-text-meta font-mono text-cyan-300">{sv.none ? 'Open compression settings →' : 'See the savings →'}</span></StatTile></TileLink>
      </div>}
      {groups.attention.length ? <section className="space-y-2" aria-label="Needs attention" data-testid="ct-attention">
        <h3 className="text-sm font-bold text-white">Needs attention</h3>
        <div className="grid gap-3 md:grid-cols-2">{groups.attention.map((a) => { const [rows, note] = causesFor(a.key); return <AttentionCard key={a.key} a={a} causes={rows} note={note} /> })}</div>
      </section> : null}
      {groups.healthy.length ? <section className="glass-card p-3 flex flex-wrap items-center gap-2" aria-label="Healthy" data-testid="ct-healthy">
        <h3 className="text-sm font-bold text-white mr-2">Healthy</h3>
        {groups.healthy.map((h) => <Link key={h.key} to={h.to || '#'} title={h.explanation} className="inline-flex items-center gap-1.5 rounded-full border border-emerald-400/30 px-2.5 py-1 text-xs text-emerald-200 hover:bg-emerald-400/10" data-testid={`ct-healthy-${h.key}`}>
          <span aria-hidden="true">●</span>{h.label}</Link>)}
      </section> : null}
      {groups.notSetUp.length ? <section className="space-y-2" aria-label="Not set up" data-testid="ct-notsetup">
        <div className="flex items-center gap-2"><h3 className="text-sm font-bold text-gray-300">Not set up</h3>
          <InfoTip label="About not set up">These show no problem only because nothing is configured, so nothing is being watched. They are not healthy, they are not measured.</InfoTip></div>
        <ul className="grid gap-2 md:grid-cols-2">{groups.notSetUp.map((n) => <li key={n.key} className="rounded-lg border border-dashed border-white/15 bg-white/[0.02] p-3 flex flex-wrap items-center gap-3" data-testid={`ct-notsetup-${n.key}`}>
          <span className="text-gray-500" aria-hidden="true">○</span>
          <div className="min-w-0 flex-1"><div className="text-sm font-bold text-gray-300">{n.label} <span className="font-normal text-gray-500">· not set up</span></div>
            <p className="text-xs text-gray-400 break-words">{n.gain}</p></div>
          <Go to={n.to}>{n.action}</Go></li>)}</ul>
      </section> : null}
      <section className="glass-card p-4 space-y-2" id="ct-alerts" aria-label="Alerts" data-testid="ct-alerts">
        <div className="flex flex-wrap items-center gap-2"><h3 className="text-sm font-bold text-white">Alerts</h3>
          <InfoTip label="About alerts">Raised by the alert rules on the server over these facts: stale applications, budget at 80/100 %, degraded capabilities, repeated would-deny, expiring credentials, failed evaluation gates, privacy-mode and delegated-admin changes.</InfoTip>
          <label className="ml-auto text-xs text-gray-400">Severity <select className={select} value={severity} onChange={(e) => setSeverity(e.target.value)}>
            {opts.severities.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label></div>
        {alertList.length ? <ul className="space-y-1.5" data-testid="monitor-alerts">{alertList.map((a) => <li key={a.key} className="flex flex-wrap items-baseline gap-x-3 text-sm min-w-0">
          <span className={a.cls} aria-label={a.severity} title={a.severity}>{a.shape}</span>
          <span className="text-gray-100 capitalize">{a.rule}</span>
          <span className="text-gray-400 break-words min-w-0 flex-1">{a.explanation}</span>
          {a.to ? <Go to={a.to}>Open</Go> : null}</li>)}</ul> : <p className="text-sm text-gray-400">No alerts in {winWords}.</p>}
        {trackedHere.length ? <div className="space-y-1 border-t border-white/10 pt-2" data-testid="monitor-tracked-alerts">
          <p className="cc-text-meta text-gray-400">Tracked by the scheduled evaluation</p>
          <ul className="space-y-1">{trackedHere.map((r) => <li key={r.key} className="flex flex-wrap items-center gap-2 text-xs min-w-0">
            <span className="text-gray-200">{r.rule}</span><span className="text-gray-400 break-words">{r.subject}</span><span className="text-gray-500">{r.state}</span>
            <span className="ml-auto flex gap-1">{r.actions.map((a) => <button key={a} type="button" onClick={() => actOn(r, a)} className="rounded border border-white/20 px-1.5 text-gray-200 hover:bg-white/10"
              title={ALERT_ACTIONS[a].tip} aria-label={`${ALERT_ACTIONS[a].label} ${r.rule} for ${r.subject}`} data-testid={`alert-${a}`}><span aria-hidden="true">{ALERT_ACTIONS[a].icon}</span></button>)}</span></li>)}</ul>
          {tracked.note ? <p role="alert" className="text-xs text-amber-300">{tracked.note}</p> : null}
        </div> : null}
      </section>
      <div className="grid gap-3">
        <section className="glass-card p-4 space-y-2" aria-label="What changed" data-testid="ct-changes">
          <div className="flex items-center gap-2"><h3 className="text-sm font-bold text-white">What changed</h3><Go to={target.changes}>Change log</Go></div>
          {feed.length ? <ul className="space-y-1.5">{feed.map((c) => <li key={c.key} className="flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
            <Link to={c.to || '#'} className="text-gray-200 hover:text-cyan-300 break-words min-w-0">{c.text}</Link><span className="text-xs text-gray-500 whitespace-nowrap">{c.when}</span></li>)}</ul>
            : <p className="text-sm text-gray-400">{insights ? 'No access or settings changes recorded.' : insightsFailed ? 'Could not load the change log.' : 'Loading…'}</p>}
        </section>
      </div>
      {!collapsed ? <>
        <Cards title="Departments" rows={view.departments} label="department" />
        <Cards title="Workspaces" rows={view.workspaces} label="workspace" />
        {view.onboarding_queue ? <section className="glass-card p-4 space-y-1" aria-label="Onboarding queue"><h3 className="text-sm font-bold text-white">Onboarding queue</h3>
          {view.onboarding_queue.length ? <ul className="text-sm space-y-1">{view.onboarding_queue.map((a) => <li key={a.id} className="flex flex-wrap gap-2"><Link className={link} to={applicationPage(a.id, a.workspace_id) || '#'}>{a.name}</Link><span className="text-gray-400">{stateLabel(a.state)}</span></li>)}</ul> : <p className="text-sm text-gray-400">Nothing waiting.</p>}</section> : null}
        {view.conformance ? <section className="glass-card p-4 space-y-1" aria-label="Department policy conformance"><h3 className="text-sm font-bold text-white">Department policy conformance</h3>
          {view.conformance.length ? <ul className="text-sm space-y-1">{view.conformance.map((a) => <li key={a.id} className="flex flex-wrap gap-2"><Link className={link} to={applicationPage(a.id, a.workspace_id) || '#'}>{a.name}</Link><span className="text-gray-400">{a.config_drift} drifting · {a.would_deny} would deny</span></li>)}</ul> : <p className="text-sm text-gray-400">Every application conforms.</p>}</section> : null}
      </> : null}
    </> : null}
  </div>
}
