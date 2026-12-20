import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import NavIcon from '../NavIcon'
import { Pill } from './Wf'
import SampleOrgCard from './SampleOrg'
import InfoTip from './InfoTip'
import CopyField from './CopyField'
import { usePolling } from './usePolling'
import { apiFetch } from '../../api'
import { fetchJson } from '../../runsShared'
import { useStore } from '../../store'
import { checkState, fillValues, snippetRows, receivedLine } from '../../ds/connect'
import { GET_STARTED_PATH, nextStep, progressLine, ringDash, showBanner, stateWord, stepActions, stepTo } from '../../ds/onboarding'

const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 rounded'
const BTN = `px-3 py-1.5 rounded bg-cyan-500/10 text-cyan-300 text-xs font-semibold hover:bg-cyan-500/20 disabled:opacity-50 ${FOCUS}`
const BTN2 = `px-2.5 py-1 rounded border border-white/10 text-gray-300 text-xs hover:bg-white/5 disabled:opacity-50 ${FOCUS}`
const TONE = { done: 'ok', skipped: 'plain', todo: 'warn' }

/** The checklist and its actions: GET /api/onboarding, POST /api/onboarding {action, step?}. A failed read leaves `data` null with `error` set. */
export function useOnboarding() {
  const [s, setS] = useState({ loading: true, data: null, error: '' })
  const [busy, setBusy] = useState(false)
  const [actError, setActError] = useState('')
  useEffect(() => {
    let live = true
    fetchJson('/api/onboarding').then(d => live && setS({ loading: false, data: d, error: '' }), e => live && setS({ loading: false, data: null, error: (e && e.message) || 'unavailable' }))
    return () => { live = false }
  }, [])
  const act = useCallback(async (action, step) => {
    setBusy(true); setActError('')
    try {
      const r = await apiFetch('/api/onboarding', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, ...(step ? { step } : {}) }) })
      const d = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error(d.detail || d.error || `request failed (HTTP ${r.status})`)
      setS({ loading: false, data: d, error: '' })
    } catch (e) { setActError((e && e.message) || 'the change was not saved') } finally { setBusy(false) }
  }, [])
  return { ...s, busy, actError, act }
}

/** A ring of `percent` with the count in the middle; the name says the same in words. */
export function ProgressRing({ percent, done, total, size = 48 }) {
  const r = ringDash(percent)
  return (
    <span role="img" aria-label={`${done} of ${total} steps done. ${r.label}`} className="relative inline-flex shrink-0 items-center justify-center" style={{ width: size, height: size }} data-testid="onboarding-ring">
      <svg viewBox="0 0 36 36" width={size} height={size} aria-hidden="true">
        <circle cx="18" cy="18" r="15.9155" fill="none" strokeWidth="3.5" className="stroke-white/15" />
        <circle cx="18" cy="18" r="15.9155" fill="none" strokeWidth="3.5" strokeLinecap="round" strokeDasharray={r.dash} transform="rotate(-90 18 18)" className="stroke-emerald-400" />
      </svg>
      <span aria-hidden="true" className="absolute cc-text-meta font-bold text-white">{done}/{total}</span>
    </span>
  )
}

function StepLink({ step, to, primary }) {
  if (!to) return null
  return <Link to={to} className={primary ? BTN : BTN2} data-testid={`onboarding-go-${step.id}`}>{step.cta}</Link>
}

/** The compact card for Overview and the Admin home: ring, the next step, and the way to the full list or to put it away. */
export function OnboardingCard({ data, busy = false, onAction, rows = null, ctx = null, actError = '' }) {
  const next = nextStep(data)
  return (
    <section className="glass-card p-4 flex flex-wrap items-center gap-4" aria-labelledby="onboarding-card-h" data-testid="onboarding-card">
      <ProgressRing percent={data.percent} done={data.done} total={data.total} />
      <div className="min-w-0 flex-1 space-y-1">
        <h2 id="onboarding-card-h" className="text-sm font-bold text-white">Get started <span className="font-normal text-gray-400">&middot; {progressLine(data)}</span></h2>
        {next ? <p className="cc-text-meta text-gray-400" data-testid="onboarding-next">Next: <span className="text-gray-200">{next.title}</span>. {next.why}</p> : null}
        {actError ? <p role="alert" className="text-xs text-red-300">{actError}</p> : null}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {next ? <StepLink step={next} to={stepTo(next, rows, ctx)} primary /> : null}
        <Link to={GET_STARTED_PATH} className={BTN2} data-testid="onboarding-open">Open the checklist</Link>
        {data.can_save ? <button type="button" className={BTN2} disabled={busy} onClick={() => onAction('dismiss')} data-testid="onboarding-dismiss" aria-label="Dismiss the Get started card. You can bring it back from the checklist.">Dismiss</button> : null}
      </div>
    </section>
  )
}

/** The agent step's help on the checklist page: the proxy address snippet to copy, and a live "waiting for the first request" check (same read as the Connect page). */
export function AgentCheck() {
  const [cat, setCat] = useState(null)
  const [answer, setAnswer] = useState(null)
  const [error, setError] = useState('')
  const [started, setStarted] = useState(false)
  const clock = useRef(0)
  useEffect(() => { let live = true; fetchJson('/api/connect').then(d => live && setCat(d), () => {}); return () => { live = false } }, [])
  usePolling(async () => {
    try {
      const a = await fetchJson(`/api/connect/last-seen?since=${clock.current}`)
      setError('')
      if (clock.current === 0) { clock.current = a.server_time || Date.now() / 1000; setAnswer({ ...a, seen: false }); return }
      setAnswer(a)
    } catch (e) { setError((e && e.message) || 'unavailable'); throw e }
  }, 2000, [started], { enabled: started && !(answer && answer.seen) })
  const st = error && started ? 'unreachable' : checkState(answer, started)
  const proxy = (cat && cat.proxy_url && cat.proxy_url.url) || ''
  const values = cat && cat.catalogue ? fillValues(cat.catalogue, proxy, (cat && cat.dashboard_url) || '').values : null
  const first = values ? snippetRows(cat.catalogue, 'base_url', values)[0] : null
  return (
    <div className="mt-3 space-y-2 rounded border border-white/10 p-3" data-testid="onboarding-agent-check">
      {first ? <div className="space-y-1"><p className="cc-text-meta text-gray-400">{first.title}: copy this into your agent, then send one request. More ways to connect are on the Connect page.</p><CopyField value={first.text} multiline label={first.title} testid="onboarding-snippet" /></div>
        : <p className="cc-text-meta text-gray-400">The snippets could not be loaded here; the Connect page has them.</p>}
      {st === 'idle' ? <button type="button" className={BTN} onClick={() => setStarted(true)} data-testid="onboarding-wait">Wait for the first request</button> : null}
      {st === 'waiting' ? <p className="text-xs text-cyan-300 font-mono animate-pulse" role="status" data-testid="onboarding-waiting">Waiting for a request from your agent&hellip; (checks every 2 seconds)</p> : null}
      {st === 'received' ? <p role="status" className="text-xs text-emerald-300" data-testid="onboarding-received">Received: {receivedLine(answer.first_after || answer.latest)}</p> : null}
      {st === 'unreachable' ? <p role="status" className="text-xs text-amber-300" data-testid="onboarding-unreachable">This dashboard cannot read the proxy&apos;s recent requests, so it cannot tell whether yours arrived. That is not a sign that nothing arrived.</p> : null}
    </div>
  )
}

/** The full checklist: every step with its state, what it is for, the button that does it, and Mark done / Skip / Undo. */
export function OnboardingPageView({ data, loading = false, error = '', busy = false, onAction, rows = null, ctx = null, actError = '', agent = false }) {
  if (loading && !data) return <p className="cc-text-meta text-gray-400" role="status" data-testid="onboarding-loading">Loading the checklist.</p>
  if (!data || data.ok === false) return <p className="cc-text-meta text-amber-300" role="alert" data-testid="onboarding-error">The checklist could not be read{error ? ` (${error})` : ''}. Nothing is lost; try again in a moment.</p>
  return (
    <div className="space-y-4" data-testid="onboarding-page">
      <div className="glass-card p-4 flex flex-wrap items-center gap-4">
        <ProgressRing percent={data.percent} done={data.done} total={data.total} size={56} />
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-bold text-white">{data.complete ? 'You are set up' : 'Set this install up, one step at a time'}</h2>
          <p className="cc-text-meta text-gray-400">{progressLine(data)}. {data.role === 'admin' ? 'Steps are detected where this install can tell; you can mark or skip any of them.' : 'You see the steps that are yours; an administrator sees more.'}</p>
          {!data.can_save ? <p className="cc-text-meta text-amber-300">This credential is not a person&apos;s account, so progress is shown but cannot be saved.</p> : null}
        </div>
        {data.can_save ? (data.dismissed
          ? <button type="button" className={BTN2} disabled={busy} onClick={() => onAction('resume')} data-testid="onboarding-resume">Show the Get started card again</button>
          : <button type="button" className={BTN2} disabled={busy} onClick={() => onAction('dismiss')} data-testid="onboarding-dismiss">Hide the Get started card</button>) : null}
      </div>
      {actError ? <p role="alert" className="text-xs text-red-300" data-testid="onboarding-act-error">{actError}</p> : null}
      <div role="progressbar" aria-label="Setup progress" aria-valuemin={0} aria-valuemax={data.total} aria-valuenow={data.done} className="h-2 rounded-full overflow-hidden" style={{ background: 'var(--cc-border)' }} data-testid="onboarding-bar">
        <div className="h-full rounded-full" style={{ width: `${Math.max(0, Math.min(100, data.percent || 0))}%`, background: 'var(--cc-status-measured)' }} />
      </div>
      <ol className="grid gap-3 grid-cols-[repeat(auto-fill,minmax(260px,1fr))]" aria-label="Get started steps" data-testid="onboarding-grid">
        {data.steps.map(s => (
          <li key={s.id} className="glass-card p-3 flex flex-col gap-3 h-full min-h-[168px]" data-testid={`onboarding-step-${s.id}`}>
            <div className="flex items-center gap-2 min-w-0">
              <span aria-hidden="true" className={`inline-flex w-9 h-9 shrink-0 items-center justify-center rounded-full border-2 ${s.state === 'done' ? 'border-emerald-400 text-emerald-300' : 'border-white/20 text-gray-300'}`}><NavIcon code={s.icon} /></span>
              <h3 className="min-w-0 flex-1 text-sm font-semibold text-white truncate" title={s.title}><span className="text-cyan-300">{s.n}.</span> {s.title}</h3>
              <InfoTip label={`About: ${s.title}`} align="right" testid={`onboarding-info-${s.id}`}>{s.why}</InfoTip>
            </div>
            <div data-testid={`onboarding-chip-${s.id}`}><Pill tone={TONE[s.state] || 'plain'}>{stateWord(s)}</Pill></div>
            <div className="mt-auto flex flex-wrap items-center gap-2" data-testid={`onboarding-actions-${s.id}`}>
              {s.state !== 'done' || s.source === 'marked' ? <StepLink step={s} to={stepTo(s, rows, ctx)} primary={s.state === 'todo' && s.id === data.next} /> : null}
              {s.id === 'agent' && s.state !== 'done' ? <Link to="/connect/first-agent" className={BTN2} data-testid="onboarding-guided-agent">Guided setup</Link> : null}
              {stepActions(s, data.can_save).map(a => <button key={a.action} type="button" className={BTN2} disabled={busy} onClick={() => onAction(a.action, s.id)} aria-label={`${a.label}: ${s.title}`} data-testid={`onboarding-${a.action}-${s.id}`}>{a.label}</button>)}
            </div>
          </li>
        ))}
      </ol>
      {agent && data.steps.some(s => s.id === 'agent' && s.state !== 'done') ? <section aria-label="Connect an agent" className="space-y-1"><h3 className="text-sm font-semibold text-white">Connect an agent</h3><AgentCheck /></section> : null}
      {data.role === 'admin' ? <SampleOrgCard optional /> : null}
    </div>
  )
}

/** The card for Overview and the Admin home: nothing while loading, after a failed read, once everything is done, or after it was dismissed. */
export function OnboardingBanner({ rows = null }) {
  const o = useOnboarding()
  const ctx = useStore((s) => s.catalogContext)
  if (!showBanner(o.data)) return null
  return <OnboardingCard data={o.data} busy={o.busy} onAction={o.act} rows={rows} ctx={ctx} actError={o.actError} />
}

/** The page behind "Get started": /account/get-started. */
export default function OnboardingPage({ sections = null }) {
  const o = useOnboarding()
  const ctx = useStore((s) => s.catalogContext)
  const rows = sections ? new Map(sections.flatMap(s => (s.items || []).map(i => [i.key, i]))) : null
  return (
    <div className="space-y-4" data-testid="onboarding-root">
      <h1 className="text-lg font-bold text-white">Get started</h1>
      <OnboardingPageView data={o.data} loading={o.loading} error={o.error} busy={o.busy} onAction={o.act} rows={rows} ctx={ctx} actError={o.actError} agent />
    </div>
  )
}
