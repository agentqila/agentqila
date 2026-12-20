import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useWsTo } from '../components/ds/useHubBase'
import { TEST_REQUEST_BLOCKED } from '../ds/confirmWords'
import { usePolling } from '../components/ds/usePolling'
import useLoad from '../components/ds/useLoad'
import InfoTip from '../components/ds/InfoTip'
import Collapsible from '../components/ds/Collapsible'
import CopyField from '../components/ds/CopyField'
import LoadNotes from '../components/ds/LoadNotes'
import ConfirmDialog from '../components/ds/ConfirmDialog'
import NoData from '../components/ds/NoData'
import { useTableFilter } from '../components/ds/TableFilter'
import { apiFetch } from '../api'
import { useStore } from '../store'
import { viaLine } from '../ds/sources'
import { refreshSources } from '../components/ds/SourcesChip'
import { fetchJson } from '../runsShared'
import {
  checkState, fillValues, groupRows, notCovered, proxyUrlNote, receivedLine, receivedMeaning, snippetRows, statusItems,
} from '../ds/connect'
import Alert from '../components/ds/Alert'

const INPUT = 'bg-white/5 border border-white/10 rounded px-2 py-1.5 text-sm text-gray-200 focus:outline-none focus:border-cyan-500/40'
const BTN = 'px-3 py-1.5 rounded bg-cyan-500/10 text-cyan-300 text-xs font-semibold hover:bg-cyan-500/20 disabled:opacity-50'
const POLL_MS = 2000

// Connect an agent (OC3): how to point an agent at this install, the proxy address to give it, and a passive check that
// flips to "received" when a request from the agent reaches the proxy. The optional test sends one 1-token request.
export default function Connect() {
  const to = useWsTo()
  const [page] = useLoad(() => fetchJson('/api/connect'), [])
  const data = page.data
  const sources = useStore((s) => s.sources)
  useEffect(() => { refreshSources() }, [])
  const [pathId, setPathId] = useState('base_url')
  const [proxyEdit, setProxyEdit] = useState(null) // null: not edited, use the server's value
  const [dashEdit, setDashEdit] = useState(null)
  const proxyUrl = proxyEdit !== null ? proxyEdit : (data && data.proxy_url && data.proxy_url.url) || ''
  const dashUrl = dashEdit !== null ? dashEdit : (data && data.dashboard_url) || ''
  const cat = data && data.catalogue
  const { values, proxyIsExample, dashboardIsExample } = useMemo(() => fillValues(cat, proxyUrl, dashUrl), [cat, proxyUrl, dashUrl])
  const rows = useMemo(() => snippetRows(cat, pathId, values), [cat, pathId, values])
  const f = useTableFilter(rows, ['title', 'group', 'language', 'text'], { noun: 'snippet', min: 6 })
  const groups = useMemo(() => groupRows(f.shown), [f.shown])
  const lines = notCovered(cat, pathId)

  return (
    <div className="space-y-4" data-testid="connect-page">
      <div className="flex justify-end" data-testid="connect-header">
        <Link to={to('/connect/first-agent')} className="text-sm font-semibold text-cyan-300 hover:underline" data-testid="connect-guided-setup">Guided setup →</Link>
      </div>
      <LoadNotes loads={[['connect page', page]]} />
      {page.error && !data ? <Alert  testid="connect-error">Could not load this page: {page.error}</Alert> : null}
      {page.loading && !data ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div> : null}
      {data ? (
        <>
          <StatusStrip page={data} />
          <p className="text-[11px] text-gray-400 font-mono" data-testid="connect-via">{viaLine(sources) || 'Not seen yet through any path.'} <InfoTip label="About last seen via">The newest activity this workspace has had, and the path it came in by: the proxy, the embedded SDK, or a gateway. Read from the data sources panel in Settings.</InfoTip></p>
          <section className="glass-card p-4 space-y-3" data-testid="connect-url">
            <h3 className="text-sm font-bold text-white">Address agents use
              <InfoTip label="About the address">The proxy address a client puts in its base URL setting, as agents (not this dashboard) reach it. It is read from CC_PROXY_URL when that is set. Edit it here to see the snippets for another address; the edit is not saved.</InfoTip>
            </h3>
            <label className="flex flex-wrap items-center gap-2 text-xs text-gray-400" htmlFor="connect-proxy-url">Proxy URL
              <input id="connect-proxy-url" className={`${INPUT} w-96 max-w-full`} value={proxyUrl} placeholder="https://cc.example.com:8760"
                onChange={e => setProxyEdit(e.target.value)} data-testid="connect-proxy-input" />
            </label>
            <p className="text-[11px] text-gray-500" data-testid="connect-url-note">{proxyUrlNote(data.proxy_url)}</p>
            {proxyIsExample ? <p className="text-[11px] text-amber-300/80" role="status" data-testid="connect-url-example">No address is set, so the snippets show the example {values.PROXY_URL}. Set CC_PROXY_URL on this install, or type the address above.</p> : null}
            <p className="text-[11px] text-gray-500">Snippets use the placeholder <code className="font-mono">{values.WORKSPACE_TOKEN}</code>. <InfoTip label="About the token placeholder">Every snippet uses the placeholder {values.WORKSPACE_TOKEN}. Create a token under Settings &gt; Tokens and paste it in; a token is never shown on this page.</InfoTip></p>
          </section>

          <nav className="flex flex-wrap gap-1" aria-label="Ways to connect" data-testid="connect-paths">
            {cat.paths.map(p => (
              <button key={p.id} type="button" onClick={() => setPathId(p.id)} aria-pressed={pathId === p.id} data-testid={`connect-path-${p.id}`}
                className={`px-3 py-1 text-xs font-mono rounded ${pathId === p.id ? 'bg-cyan-500/10 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`}>{p.title}</button>
            ))}
          </nav>
          <p className="text-xs text-gray-400" data-testid="connect-path-line">{cat.paths.find(p => p.id === pathId).line}</p>
          {pathId === 'sdk' && dashboardIsExample ? (
            <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400" data-testid="connect-dashboard-url">
              <label htmlFor="connect-dash-url">Dashboard address for CC_URL (https)</label>
              <input id="connect-dash-url" className={`${INPUT} w-80 max-w-full`} value={dashEdit !== null ? dashEdit : ''} placeholder="https://dashboard.example.com"
                onChange={e => setDashEdit(e.target.value)} />
              <span className="text-[11px] text-gray-500">Not known to this install (set CC_DASHBOARD_PUBLIC_URL). <InfoTip label="About the dashboard URL">Local mode needs no CC_URL.</InfoTip></span>
            </div>
          ) : null}

          {f.bar}
          {groups.map(g => (
            <Collapsible key={g.group} title={g.group} summary={`${g.rows.length} snippet${g.rows.length === 1 ? '' : 's'}`} testid={`connect-group-${g.group}`}>
              {g.rows.map(r => (
                <div key={r.id} className="space-y-1" data-testid={`connect-snippet-${r.id}`}>
                  <div className="text-xs text-gray-300">{r.title} <span className="text-[10px] font-mono text-gray-600">{r.language}</span></div>
                  {r.requires && r.requires.length ? <div className="text-[11px] font-mono text-gray-500">{r.requires.join('; ')}</div> : null}
                  <CopyField value={r.text} multiline testid={`connect-copy-${r.id}`} />
                </div>
              ))}
            </Collapsible>
          ))}

          <section className="glass-card p-4 space-y-2" data-testid="connect-not-covered">
            <h3 className="text-sm font-bold text-white">Not covered by this way in
              <InfoTip label="About this list">What this path does not do. Read from the same catalogue as the snippets.</InfoTip></h3>
            <ul className="list-disc pl-5 text-xs text-gray-400 space-y-1">{lines.map(t => <li key={t}>{t}</li>)}</ul>
          </section>
          <p className="text-[11px] text-gray-600" data-testid="connect-tested">
            Snippets are checked in CI (recorded {cat.tested_with.recorded}): {cat.tested_with.note}
          </p>

          <Check data={data} />
        </>
      ) : null}
    </div>
  )
}

function StatusStrip({ page }) {
  return (
    <div className="flex flex-wrap gap-2" data-testid="connect-status">
      {statusItems(page).map(i => (
        <div key={i.key} className="glass-card px-3 py-2 text-xs font-mono" data-testid={`connect-status-${i.key}`}>
          <span className="text-gray-500">{i.label}: </span>
          <span className={i.ok === true ? 'text-emerald-300' : i.ok === false ? 'text-amber-300' : 'text-gray-200'}>{i.value}</span>
        </div>
      ))}
    </div>
  )
}

// The passive check first: it costs nothing and needs no key. The test request is optional, behind a confirmation.
function Check({ data }) {
  const role = useStore((s) => (s.user ? s.user.role : null))
  const testBlocked = role === 'viewer' ? TEST_REQUEST_BLOCKED : null
  const [started, setStarted] = useState(false)
  const [answer, setAnswer] = useState(null)
  const [error, setError] = useState('')
  const [confirming, setConfirming] = useState(false)
  const [token, setToken] = useState('')
  const [family, setFamily] = useState('anthropic')
  const [testResult, setTestResult] = useState(null)

  const clock = useRef(0) // the first answer only fixes the server's clock; "seen" counts requests after it
  useEffect(() => { clock.current = 0 }, [started])
  // Every 2 s while the page is shown (paused while the tab is hidden, backing off on errors); stops once a request is seen.
  usePolling(async () => {
    try {
      const a = await fetchJson(`/api/connect/last-seen?since=${clock.current}`)
      setError('')
      if (clock.current === 0) { clock.current = a.server_time || Date.now() / 1000; setAnswer({ ...a, seen: false }); return }
      setAnswer(a)
    } catch (e) { setError(e.message || 'unavailable'); throw e }
  }, POLL_MS, [started], { enabled: started && !(answer && answer.seen) })

  const state = error && started ? 'unreachable' : checkState(answer, started)
  const reset = () => { setAnswer(null); setError(''); setStarted(false); setTimeout(() => setStarted(true), 0) }

  const sendTest = async () => {
    const r = await apiFetch('/api/connect/test', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true, family, ...(token ? { token } : {}) }) })
    const d = await r.json().catch(() => ({}))
    setToken('') // used once, never kept
    if (!r.ok) throw new Error(d.error || `request failed (HTTP ${r.status})`)
    setTestResult(d)
    return d
  }
  const needsToken = data.mode === 'shared'

  return (
    <section className="glass-card p-4 space-y-3" data-testid="connect-check">
      <h3 className="text-sm font-bold text-white">Check that a request arrives
        <InfoTip label="About the check">Start waiting, then send one request from your agent. This page asks the proxy for the newest request it served for this workspace (time, route, status, client name and model name; never content) and turns to Received when one arrives. It costs nothing.</InfoTip>
      </h3>
      {state === 'idle' ? <button type="button" className={BTN} onClick={() => setStarted(true)} data-testid="connect-start">Start waiting for a request</button> : null}
      {state === 'waiting' ? <p className="text-xs text-cyan-300 font-mono animate-pulse" role="status" data-testid="connect-waiting">Waiting for a request from your agent… (checks every 2 seconds)</p> : null}
      {state === 'received' ? (
        <div role="status" data-testid="connect-received" className="space-y-1">
          <p className="text-sm text-emerald-300 font-semibold">Received</p>
          <p className="text-xs font-mono text-gray-300">{receivedLine(answer.first_after || answer.latest)}</p>
          <p className="text-xs text-gray-400">{receivedMeaning(answer.first_after || answer.latest)}</p>
          <button type="button" className={BTN} onClick={reset}>Wait for another</button>
        </div>
      ) : null}
      {state === 'unreachable' ? (
        <div role="status" data-testid="connect-unreachable" className="space-y-1">
          <p className="text-xs text-amber-300">This dashboard cannot read the proxy's recent requests{error ? ` (${error})` : ''}, so it cannot tell whether yours arrived. This is not a sign that nothing arrived.</p>
          <NoData id="connect-recent-unreachable" compact />
        </div>
      ) : null}

      <div className="border-t border-white/5 pt-3 space-y-2" data-testid="connect-test">
        <div className="text-xs text-gray-400">Or send a test request from here <InfoTip label="About the test request">Sends one request of one output token through the proxy this dashboard is set up for, and shows the answer. It reaches the provider, so it can cost a fraction of a cent; the check above costs nothing. The token you type is used for this one request and is not stored.</InfoTip></div>
        <button type="button" className={BTN} disabled={!!testBlocked} aria-describedby={testBlocked ? 'connect-test-why' : undefined} title={testBlocked || undefined} onClick={() => { setTestResult(null); setConfirming(true) }} data-testid="connect-test-open">Send a test request…</button>
        {testBlocked ? <p id="connect-test-why" className="text-xs text-gray-400" data-testid="connect-test-why">{testBlocked}</p> : null}
        {testResult ? (
          <p className={`text-xs font-mono ${testResult.ok ? 'text-emerald-300' : 'text-amber-300'}`} role="status" data-testid="connect-test-result">
            {testResult.ok ? `The proxy answered ${testResult.status} in ${testResult.ms} ms.` : `The test did not succeed: ${testResult.code || 'error'} (status ${testResult.status}).`}
          </p>
        ) : null}
      </div>
      {confirming ? (
        <ConfirmDialog title="Send one test request" confirmLabel="Send one request"
          body={(
            <div className="space-y-2 text-xs">
              <p>This sends one request of one output token through the proxy, which calls the provider with the install's key. It can cost a fraction of a cent. Nothing is stored from this form.</p>
              <label className="flex items-center gap-2" htmlFor="connect-test-family">Provider format
                <select id="connect-test-family" className={INPUT} value={family} onChange={e => setFamily(e.target.value)}>
                  <option value="anthropic">Anthropic (/v1/messages)</option>
                  <option value="openai">OpenAI (/v1/chat/completions)</option>
                </select></label>
              <label className="flex items-center gap-2" htmlFor="connect-test-token">Your workspace token {needsToken ? '(required)' : '(optional in local mode)'}
                <input id="connect-test-token" type="password" autoComplete="off" className={`${INPUT} w-64`} value={token} onChange={e => setToken(e.target.value)} data-testid="connect-test-token" />
              </label>
            </div>
          )}
          onConfirm={sendTest} onClose={() => { setConfirming(false); setToken('') }} />
      ) : null}
    </section>
  )
}
