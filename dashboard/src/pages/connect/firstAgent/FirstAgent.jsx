import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import Alert from '../../../components/ds/Alert'
import { usePolling } from '../../../components/ds/usePolling'
import { apiFetch, currentWorkspace } from '../../../api'
import { fetchJson } from '../../../runsShared'
import { forbiddenWords } from '../../../ds/errorWords'
import { parseWsPath, wsPath } from '../../../shell'
import { wsApi } from '../../../workspaceApi'
import { checkState } from '../../../ds/connect'
import { FAMILY_CHANGE_RESET, STEP_IDS, STEP_TITLES, WIZARD_STEP_TITLES, nextStep, saveFailWords, stepStates, wizardIds, wizardStates } from '../../../ds/firstAgent'
import { useStore } from '../../../store'
import { TEST_REQUEST_BLOCKED } from '../../../ds/confirmWords'
import { PageHeader } from '../../account/common'
import ProviderStep from './ProviderStep'
import TokenStep from './TokenStep'
import ConnectStep, { toolOptions } from './ConnectStep'
import TestStep from './TestStep'
import { BTN, BTN2 } from './ui'
import SetupSteps from './SetupSteps'
import { useSetup, useGoverned, GovernedPanel } from '../../Setup'

// "Connect your first agent": four ordered steps (provider key, workspace token, the agent's settings, a test), in the
// Setup story's style. The step views are controlled (firstAgentRender.test.js renders them); this file holds the state
// and the server calls. A pasted key lives only in component state and is cleared right after a successful save.

const MARK = { done: { sym: '✓', cls: 'text-emerald-300', word: 'Done' }, blocked: { sym: '–', cls: 'text-gray-500', word: 'Not available' }, todo: { sym: '○', cls: 'text-gray-500', word: 'To do' } }
export const FORBIDDEN_TEXT = 'Ask an administrator to do these steps, or to give you configuration access.'

function StepBar({ states, view, onOpen }) {
  const tab = active => `inline-flex items-center gap-1.5 rounded px-2 py-1 text-sm whitespace-nowrap ${active ? 'bg-white/10 text-white' : 'text-gray-400 hover:text-gray-200 hover:bg-white/5'}`
  return (
    <nav aria-label="Steps" data-testid="first-agent-stepbar" className="flex flex-wrap items-center gap-1 border-b border-white/10 pb-2">
      {states.map((s, i) => {
        const m = MARK[s.state]
        return (
          <button key={s.id} type="button" data-step={s.id} data-status={s.state} className={tab(view === s.id)} aria-current={view === s.id ? 'step' : undefined}
            onClick={() => onOpen(s.id)} title={s.why}>
            <span className="text-gray-500">{i + 1}</span> {WIZARD_STEP_TITLES[s.id]} <span className={m.cls} aria-label={m.word}>{m.sym}</span>
          </button>
        )
      })}
    </nav>
  )
}

/** The page for a viewer (any 403 from the key routes): the steps by name, a plain sentence, no controls. */
export function FirstAgentForbidden({ code = '' } = {}) {
  return (
    <div className="space-y-5 max-w-3xl" data-testid="first-agent">
      <PageHeader title="Connect your first agent" />
      <Alert tone="info" title="Setting up a connection needs configuration access" testid="first-agent-forbidden"><p>{forbiddenWords(code, FORBIDDEN_TEXT)}</p></Alert>
      <ol className="space-y-2 list-decimal pl-6 text-sm text-gray-300" data-testid="first-agent-steps-readonly">
        {STEP_IDS.map(id => <li key={id}>{STEP_TITLES[id]}</li>)}
      </ol>
    </div>
  )
}

/** The page body: header, step bar, the open step (stepProps[id] are its controlled props) and Back / Next. view null opens the next step to do. */
export function FirstAgentView({ keys, tokens, lastSeen, view, onOpen, stepProps = {}, connectTo = '/connect', setup = null }) {
  // `setup` ({confirmed, steps}) is given to an administrator: two skippable confirm steps (mode, adopters) come first
  const ids = wizardIds(!!setup)
  const states = wizardStates({ keys, tokens, lastSeen }, setup ? setup.confirmed : {}, !!setup)
  const open = view || nextStep(states) || 'provider'
  const i = ids.indexOf(open)
  const sp = stepProps[open] || null
  const Step = { provider: ProviderStep, token: TokenStep, connect: ConnectStep, test: TestStep, mode: SetupSteps.Mode, adopters: SetupSteps.Adopters }[open]
  return (
    <div className="space-y-5 max-w-3xl" data-testid="first-agent">
      <PageHeader title="Connect your first agent">
        <Link to={connectTo} className="text-sm text-cyan-300 hover:underline" data-testid="first-agent-all-ways">All ways to connect ↗</Link>
      </PageHeader>
      <p className="text-sm text-gray-400">{ids.length === STEP_IDS.length ? 'Four' : 'Six'} short steps. You can come back to any of them{setup ? ', and skip the first two' : ''}.</p>
      <StepBar states={states} view={open} onOpen={onOpen} />
      <p className="cc-text-meta text-gray-500" data-testid="first-agent-step-of">{`Step ${i + 1} of ${ids.length}`}</p>
      {sp ? <Step {...sp} /> : null}
      {open === 'test' && setup && setup.governed ? <GovernedPanel {...setup.governed} /> : null}
      <div className="flex justify-between">
        <button type="button" className={BTN2} disabled={i === 0} onClick={() => onOpen(ids[i - 1])} data-testid="first-agent-back">Back</button>
        {i < ids.length - 1
          ? <button type="button" className={BTN} onClick={() => onOpen(ids[i + 1])} data-testid="first-agent-next">Next: {WIZARD_STEP_TITLES[ids[i + 1]]}</button>
          : <Link to={connectTo} className="text-sm text-cyan-300 hover:underline self-center">Done</Link>}
      </div>
    </div>
  )
}

const POLL_MS = 2000

async function send(path, method, body) {
  const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) })
  const d = await r.json().catch(() => ({}))
  return { r, d }
}

/** The page when the key status could not be read: a plain sentence and Retry (never the raw error). */
export function FirstAgentLoadError({ onRetry }) {
  return (
    <Alert title="This page could not be loaded" testid="first-agent-error"
      action={<button type="button" className={BTN2} onClick={onRetry} data-testid="first-agent-retry">Retry</button>}>
      <p>The page could not be loaded. Check your connection and try again.</p>
    </Alert>
  )
}

export default function FirstAgent() {
  const { pathname } = useLocation()
  const inWs = parseWsPath(pathname)
  const ws = (inWs && inWs.ws) || currentWorkspace() || 'ws_default'
  const connectTo = inWs ? wsPath(inWs.ws, '/connect') : '/connect'

  const [keys, setKeys] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [tokens, setTokens] = useState(null)
  const [cat, setCat] = useState(null)
  const [lastSeen, setLastSeen] = useState(null)
  const [view, setView] = useState(null)
  // administrator steps (mode, adopters): only when the setup routes answered (a 403 hides them); both skippable
  const setup = useSetup()
  const governed = useGoverned(!setup.forbidden)
  const [confirmed, setConfirmed] = useState({})
  const withSetup = !!setup.mode && !setup.forbidden

  const loadKeys = useCallback(() => fetchJson('/api/connect/provider-keys').then(d => { setKeys(d); setLoadError('') },
    e => { if (e && e.status === 403) setKeys({ forbidden: true, code: e.code || '' }); else setLoadError((e && e.message) || 'The page could not be loaded.') }), [])
  const loadTokens = useCallback(() => wsApi.myTokens(ws).then(setTokens, () => setTokens([])), [ws])
  useEffect(() => { loadKeys() }, [loadKeys])
  useEffect(() => { loadTokens() }, [loadTokens])
  // open on the first step still to do, once the key and token reads have answered (later reads never move the page)
  useEffect(() => { if (view === null && keys && !keys.forbidden && tokens && (withSetup || setup.forbidden || setup.failed)) setView(withSetup ? 'mode' : (nextStep(stepStates({ keys, tokens, lastSeen })) || 'provider')) }, [view, keys, tokens, lastSeen, withSetup, setup.forbidden, setup.failed])
  useEffect(() => {
    let live = true
    fetchJson('/api/connect').then(d => live && setCat(d), () => {})
    fetchJson('/api/connect/last-seen?since=0').then(d => live && setLastSeen(d), () => {})
    return () => { live = false }
  }, [])

  // step 1
  const [family, setFamily] = useState('anthropic')
  const [keyText, setKeyText] = useState('')
  const [check, setCheck] = useState(null)
  const [checking, setChecking] = useState(false)
  const [saving, setSaving] = useState(false)
  const [keyError, setKeyError] = useState(null)
  useEffect(() => { if (keys && keys.families && keys.families.length && !keys.families.some(f => f.family === family)) setFamily(keys.families[0].family) }, [keys, family])
  const forbid = (r, d) => { if (r.status === 403) { setKeys({ forbidden: true, code: (d && d.error) || '' }); return true } return false }
  const onCheck = async () => {
    if (checking) return
    setChecking(true); setCheck(null); setKeyError(null)
    try {
      const { r, d } = await send('/api/connect/provider-keys/check', 'POST', { family, ...(keyText ? { key: keyText } : {}) })
      if (forbid(r, d)) return
      if (r.ok) setCheck(d); else setKeyError(saveFailWords(r.status, d, 'The key could not be checked. Try again in a moment.'))
    } catch { setKeyError({ text: 'The key could not be checked: the dashboard did not answer. Try again.' }) } finally { setChecking(false) }
  }
  const onSave = async () => {
    if (saving || !keyText) return
    setSaving(true); setKeyError(null)
    try {
      const { r, d } = await send(`/api/connect/provider-keys/${encodeURIComponent(family)}`, 'PUT', { key: keyText })
      if (forbid(r, d)) return
      if (r.ok) { setKeyText(''); setCheck(null); await loadKeys() } else setKeyError(saveFailWords(r.status, d))
    } catch { setKeyError({ text: 'The key was not saved: the dashboard did not answer. Try again.' }) } finally { setSaving(false) }
  }
  const onRemove = async () => {
    if (saving) return
    setSaving(true); setKeyError(null)
    try {
      const { r, d } = await send(`/api/connect/provider-keys/${encodeURIComponent(family)}`, 'DELETE')
      if (forbid(r, d)) return
      if (r.ok) await loadKeys(); else setKeyError(saveFailWords(r.status, d, 'The key was not removed. Try again; if it keeps failing, ask an administrator.'))
    } catch { setKeyError({ text: 'The key was not removed: the dashboard did not answer. Try again.' }) } finally { setSaving(false) }
  }

  // step 2
  const [name, setName] = useState('my-first-agent')
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState(null)
  const [tokenError, setTokenError] = useState('')
  const busyRef = useRef(false)
  const onCreate = async () => {
    if (busyRef.current) return
    busyRef.current = true; setCreating(true); setTokenError('')
    try {
      const d = await wsApi.createToken(ws, { name: String(name).trim() })
      setCreated({ ...d, name: String(name).trim() })
      loadTokens()
    } catch (e) { setTokenError((e && e.status === 403) ? 'You cannot create a token in this workspace. Ask an administrator for access.' : ((e && e.message) || 'The token was not created.')) } finally { busyRef.current = false; setCreating(false) }
  }

  // step 3
  const [tool, setTool] = useState('')
  useEffect(() => { if (!tool && cat) { const o = toolOptions(cat.catalogue); if (o.length) setTool(o[0].id) } }, [cat, tool])

  // step 4: the same passive check as the Connect page (first answer fixes the server clock; seen = a request after it)
  const [started, setStarted] = useState(0)
  const [answer, setAnswer] = useState(null)
  const [pollError, setPollError] = useState('')
  const clock = useRef(0)
  usePolling(async () => {
    try {
      const a = await fetchJson(`/api/connect/last-seen?since=${clock.current}`)
      setPollError('')
      if (clock.current === 0) { clock.current = a.server_time || Date.now() / 1000; setAnswer({ ...a, seen: false }); return }
      setAnswer(a)
      if (a.seen) setLastSeen(a)
    } catch (e) { setPollError(e.message || 'unavailable'); throw e }
  }, POLL_MS, [started], { enabled: !!started && view === 'test' && !(answer && answer.seen) })
  const waitState = pollError && started ? 'unreachable' : checkState(answer, !!started)
  const onWait = () => { clock.current = 0; setAnswer(null); setPollError(''); setStarted(n => n + 1) }
  const role = useStore(s => (s.user ? s.user.role : null))
  const [confirming, setConfirming] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState(null)
  const shared = cat && cat.mode === 'shared'
  const onTest = async () => {
    if (testing) return
    setTesting(true); setTestResult(null)
    try {
      const fam = keys && keys.families && keys.families.some(f => f.family === family && (f.set || f.source_in_use !== 'none')) ? family : 'anthropic'
      const { r, d } = await send('/api/connect/test', 'POST', { confirm: true, family: fam, ...(created ? { token: created.token } : {}) })
      if (r.ok) setTestResult(d)
      else if (d && d.error === 'token_required') setTestResult({ ok: false, status: 401, code: 'token_required' })
      else setTestResult({ ok: false, status: r.status, code: (d && d.error) || '' })
    } catch { setTestResult({ ok: false, status: 0, code: 'unreachable' }) } finally { setTesting(false) }
  }

  if (keys && keys.forbidden) return <FirstAgentForbidden code={keys.code} />
  if (loadError) return <FirstAgentLoadError onRetry={() => { setLoadError(''); loadKeys() }} />
  if (!keys) return <div className="text-sm text-cyan-400 animate-pulse" role="status">Loading…</div>
  const proxyUrl = (cat && cat.proxy_url && cat.proxy_url.url) || ''
  const stepProps = {
    provider: { keys, family, onFamily: f => { setFamily(f); setKeyText(FAMILY_CHANGE_RESET.keyText); setCheck(FAMILY_CHANGE_RESET.check) }, keyText, onKeyText: setKeyText, check, checking, saving, onCheck, onSave, onRemove, error: keyError },
    token: { name, onName: setName, busy: creating, onCreate, created, onDismiss: () => setCreated(null), tokens: tokens || [], error: tokenError },
    connect: { cat: cat && cat.catalogue, proxyUrl, token: created ? created.token : null, tool, onTool: setTool },
    test: { waitState, answer, onWait, testing, testResult, onTest: () => { setTestResult(null); setConfirming(true) }, confirming, onConfirmTest: async () => { await onTest(); setConfirming(false) }, onCancelTest: () => setConfirming(false), blocked: role === 'viewer' ? TEST_REQUEST_BLOCKED : null, onGo: setView, testNeedsToken: !!shared, proxies: (keys && keys.proxies) || [] },
  }
  const go = (from, to) => () => { setConfirmed(c => ({ ...c, [from]: true })); setView(to) }
  const skip = to => () => setView(to)
  if (withSetup) {
    stepProps.mode = { view: setup.mode, draft: setup.draftMode, onDraft: setup.setDraftMode, onSave: setup.saveMode, busy: setup.busy, error: setup.modeError, saved: setup.saved, onConfirm: go('mode', 'adopters'), onSkip: skip('adopters') }
    stepProps.adopters = { data: setup.adopters, mode: setup.adopterMode, onMode: setup.onAdopterMode, onConfirm: go('adopters', 'provider'), onSkip: skip('provider') }
  }
  return <FirstAgentView keys={keys} tokens={tokens || []} lastSeen={lastSeen} view={view} onOpen={setView} stepProps={stepProps} connectTo={connectTo}
    setup={withSetup ? { confirmed, governed } : null} />
}
