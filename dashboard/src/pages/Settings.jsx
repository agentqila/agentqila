import { useEffect, useState } from 'react'
import InfoTip from '../components/ds/InfoTip'
import { Link } from 'react-router-dom'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import { apiFetch, setApiKey } from '../api'
import LoadingSkeleton from '../components/LoadingSkeleton'
import { SettingsTabs } from './settings/SettingsPages'
import { ReadinessSettings } from '../components/ds/Readiness'
import CopyField from '../components/ds/CopyField'
import { sourceRows } from '../ds/sources'
import { BUNDLE_VERSION, footerLine } from '../versionInfo'
import { useExcludedMap, isExcluded } from '../ds/capability'

const CHIP = 'px-2.5 py-1 rounded-full border cc-text-label font-mono'
const TONES = {
  ok: 'border-emerald-400/40 bg-emerald-500/10 text-emerald-200',
  bad: 'border-red-400/40 bg-red-500/10 text-red-200',
  warn: 'border-amber-400/40 bg-amber-500/10 text-amber-200',
  info: 'border-cyan-400/40 bg-cyan-500/10 text-cyan-200',
  plain: 'border-white/15 bg-white/5 text-gray-200',
}
const DOTS = { ok: 'bg-emerald-400', bad: 'bg-red-400', warn: 'bg-amber-400', info: 'bg-cyan-400', plain: 'bg-gray-400' }

function Chip({ children, tone = 'plain', dot = false, testid }) {
  return (
    <span className={`inline-flex items-center gap-1.5 ${CHIP} ${TONES[tone]}`} data-testid={testid}>
      {dot ? <span aria-hidden="true" className={`h-2 w-2 rounded-full ${DOTS[tone]}`} /> : null}
      {children}
    </span>
  )
}

function ConfigBlock({ title, data }) {
  const [open, setOpen] = useState(false)
  if (!data) return null
  return (
    <div className="bg-black/20 rounded-xl border border-white/10">
      <button
        className="w-full flex items-center justify-between px-4 py-3 text-left"
        onClick={() => setOpen(o => !o)}
      >
        <span className="text-sm font-semibold text-gray-200">{title}</span>
        <span className="text-gray-400 text-xs">{open ? '▲ collapse' : '▼ expand'}</span>
      </button>
      {open && (
        <div className="px-4 pb-4">
          <pre className="text-xs text-gray-300 whitespace-pre-wrap break-all bg-cc-surface rounded p-3 max-h-64 overflow-y-auto">
            {JSON.stringify(data, null, 2)}
          </pre>
        </div>
      )}
    </div>
  )
}

// A read-only setting as a card: the name, the value in effect, and a chip for where it comes from.
function InfoRow({ label, value, mono, from }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 rounded-xl border border-white/10 bg-gradient-to-br from-white/[0.04] to-transparent px-3 py-2.5">
      <span className="text-xs text-gray-300 cc-text-label">{label}</span>
      <span className="flex items-center gap-2 min-w-0">
        <span className={`text-xs text-white break-all ${mono ? 'font-mono' : ''}`}>{value ?? '—'}</span>
        {from ? <Chip>{from}</Chip> : null}
      </span>
    </div>
  )
}

function Section({ id, heading, chip, children }) {
  return (
    <section id={`settings-${id}`} data-testid={`settings-section-${id}`} className="scroll-mt-16 rounded-2xl border border-white/10 bg-white/[0.02] p-4 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {heading}
        {chip ? <span className="ml-auto">{chip}</span> : null}
      </div>
      {children}
    </section>
  )
}

// The data sources panel moved to Connect > Sources (page consolidation); the chip in the header still shows the state and opens it.
function SourcesMoved() {
  const excluded = useExcludedMap()
  if (isExcluded(excluded, 'ui:sources')) return null
  return (
    <div className="text-[11px] font-mono text-gray-300" data-testid="sources-moved">
      The data sources panel moved: <Link to="/connect/sources" className="text-cyan-300 hover:underline" data-testid="sources-moved-link">open Connect &gt; Sources</Link>. <InfoTip label="About the Sources chip">The Sources chip in the header still shows their state.</InfoTip>
    </div>
  )
}

const SECTIONS = [['connection', 'Connection'], ['api-key', 'API key'], ['readiness', 'Readiness'], ['guardrails', 'Guardrails'], ['monitor', 'Monitor'], ['features', 'Features'], ['levels', 'Levels']]

function HeaderCard({ mode, version, proxy, health }) {
  return (
    <section className="rounded-2xl border border-white/10 bg-gradient-to-br from-cyan-500/10 via-white/[0.03] to-transparent p-5 space-y-3" data-testid="settings-header">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-lg font-bold text-white mr-1">Settings</h2>
        <Chip tone="info" testid="settings-mode">{mode === 'shared' ? 'Shared install' : 'Local install'}</Chip>
        <Chip testid="settings-version">{version}</Chip>
        <span className="ml-auto"><Chip tone={health.tone} dot testid="settings-health">{health.text}</Chip></span>
      </div>
      <div className="max-w-xl">
        <div className="cc-text-label text-gray-300 mb-1">Proxy URL</div>
        {proxy ? <CopyField value={proxy} testid="settings-proxy-url" label="Proxy URL" /> : <span className="cc-text-meta text-gray-300" data-testid="settings-proxy-unset">Not set</span>}
      </div>
    </section>
  )
}

function SectionNav() {
  // only sections that are on the page get a pill (Account Settings has no Readiness, Monitor and Features load later)
  const [here, setHere] = useState(null)
  useEffect(() => {
    const t = setTimeout(() => setHere(SECTIONS.filter(([id]) => document.getElementById(`settings-${id}`)).map(([id]) => id)), 1500)
    return () => clearTimeout(t)
  }, [])
  const go = (id) => { const el = document.getElementById(`settings-${id}`); if (el && el.scrollIntoView) el.scrollIntoView({ behavior: 'smooth', block: 'start' }) }
  return (
    <nav aria-label="Page sections" data-testid="settings-sections" className="sticky top-0 z-10 -mx-1 px-1 py-1.5 backdrop-blur bg-black/30 flex gap-1.5 overflow-x-auto">
      {SECTIONS.filter(([id]) => !here || here.includes(id)).map(([id, label]) => (
        <button key={id} type="button" onClick={() => go(id)} data-testid={`settings-nav-${id}`}
          className="shrink-0 px-3 py-1 rounded-full border border-white/15 bg-white/5 hover:bg-white/10 cc-text-label font-mono text-gray-200">{label}</button>
      ))}
    </nav>
  )
}

function ConfigCards({ data, from }) {
  return (
    <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
      {typeof data === 'object' && Object.entries(data).map(([key, val]) => {
        if (typeof val === 'object') return null
        return <InfoRow key={key} label={key.replace(/_/g, ' ')} value={String(val)} from={from} />
      })}
    </div>
  )
}

export default function Settings({ readiness = true }) {
  const { guardrailsConfig, setGuardrailsConfig, connected, stats, mode, sources } = useStore(useShallow(s => ({ guardrailsConfig: s.guardrailsConfig, setGuardrailsConfig: s.setGuardrailsConfig, connected: s.connected, stats: s.stats, mode: s.catalogContext && s.catalogContext.mode, sources: s.sources })))
  const [monitorConfig, setMonitorConfig] = useState(null)
  const [featureFlags, setFeatureFlags] = useState([])
  const [loading, setLoading] = useState(true)
  const [saved, setSaved] = useState(localStorage.getItem('cc_api_key') || '')
  const [apiKeyInput, setApiKeyInput] = useState(saved)
  const [apiKeySaved, setApiKeySaved] = useState(false)
  const [apiVersion, setApiVersion] = useState(null)
  const [proxy, setProxy] = useState('')
  const dirty = apiKeyInput !== saved

  useEffect(() => {
    async function load() {
      setLoading(true)
      const results = await Promise.allSettled([
        apiFetch('/api/guardrails/config'),
        apiFetch('/api/config'),
        apiFetch('/api/features'),
        apiFetch('/api/version'),
        apiFetch('/api/connect'),
      ])

      if (results[0].status === 'fulfilled' && results[0].value.ok) {
        setGuardrailsConfig(await results[0].value.json())
      }
      if (results[1].status === 'fulfilled' && results[1].value.ok) {
        setMonitorConfig(await results[1].value.json())
      }
      if (results[2]?.status === 'fulfilled' && results[2].value.ok) {
        const fData = await results[2].value.json()
        setFeatureFlags(fData.flags || [])
      }
      if (results[3]?.status === 'fulfilled' && results[3].value.ok) setApiVersion(await results[3].value.json().catch(() => null))
      if (results[4]?.status === 'fulfilled' && results[4].value.ok) {
        const c = await results[4].value.json().catch(() => null)
        setProxy((c && c.proxy_url && c.proxy_url.url) || '')
      }
      setLoading(false)
    }
    load()
  }, [])

  function handleSaveApiKey() {
    setApiKey(apiKeyInput)
    setSaved(apiKeyInput)
    setApiKeySaved(true)
    setTimeout(() => setApiKeySaved(false), 2000)
  }

  const rows = sourceRows(sources)
  const srcBad = rows.some(r => r.state === 'down' || r.state === 'silent')
  const health = !connected ? { tone: 'bad', text: 'Live updates off' }
    : srcBad ? { tone: 'warn', text: 'Sources need attention' }
    : { tone: 'ok', text: 'Healthy' }

  return (
    <div className="space-y-4 max-w-6xl" data-testid="settings-general">
      <HeaderCard mode={mode} version={footerLine(BUNDLE_VERSION, apiVersion)} proxy={proxy} health={health} />
      <div className="text-[11px] font-mono text-gray-300">Debug mode (holding live requests at breakpoints) is a proxy start-up setting, not a console setting: <Link to="/debug/setup" className="text-cyan-300 hover:underline" data-testid="settings-debug-setup-link">Debug setup</Link></div>
      <SettingsTabs />
      <SourcesMoved />
      <SectionNav />

      <Section id="connection" heading={<h3 className="text-sm font-bold text-white">Dashboard Connection</h3>} chip={<Chip tone={connected ? 'ok' : 'bad'} dot>{connected ? 'connected' : 'disconnected'}</Chip>}>
        <div className="grid gap-2 sm:grid-cols-2">
          <InfoRow label="Status" from="live" value={
            <span className={`flex items-center gap-1.5 ${connected ? 'text-green-400' : 'text-red-400'}`}>
              <span className={`inline-block w-2 h-2 rounded-full ${connected ? 'bg-green-400 animate-pulse' : 'bg-red-400'}`} />
              {connected ? 'Live updates: connected' : 'Live updates: disconnected'}
            </span>
          } />
          <InfoRow label="API Base" value={window.location.origin} mono from="browser" />
          <InfoRow label="WebSocket" value={`${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/api/events`} mono from="browser" />
          <InfoRow label="Total Calls" value={stats?.total_calls?.toLocaleString()} from="stats" />
          <InfoRow label="Tokens Saved" value={stats?.tokens_saved?.toLocaleString()} from="stats" />
        </div>
      </Section>

      <Section id="api-key" heading={<h3 className="text-sm font-bold text-white">API Key</h3>} chip={<Chip tone={saved ? 'ok' : 'plain'} dot>{saved ? 'set in this browser' : 'not set'}</Chip>}>
        <div className="rounded-xl border border-white/10 bg-gradient-to-br from-white/[0.04] to-transparent p-3 space-y-2">
          <div className="flex flex-col sm:flex-row gap-2">
            <input
              type="password"
              value={apiKeyInput}
              onChange={e => setApiKeyInput(e.target.value)}
              placeholder="Enter API key (optional)"
              aria-label="API key"
              className="flex-1 min-w-0 bg-cc-surface-2 border border-cc-border text-gray-200 text-sm rounded-lg px-3 py-2 focus:outline-none focus:border-cc-accent placeholder-gray-500"
            />
            <div className="flex gap-2">
              <button
                onClick={handleSaveApiKey}
                className="px-4 py-2 bg-cc-accent hover:bg-blue-600 text-white text-sm rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {apiKeySaved ? 'Saved!' : 'Save'}
              </button>
              {apiKeyInput && (
                <button
                  onClick={() => { setApiKeyInput(''); setApiKey(''); setSaved('') }}
                  className="px-4 py-2 bg-red-500/20 hover:bg-red-500/30 text-red-300 text-sm rounded-lg transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Clear
                </button>
              )}
            </div>
          </div>
          <p className="text-xs text-gray-300">Stored in localStorage. Required if the API server has auth enabled.</p>
        </div>
      </Section>

      {/* the readiness panel edits ONE workspace: off on the org-level Account Settings page */}
      <section id="settings-readiness" data-testid="settings-section-readiness" className="scroll-mt-16">
        {readiness ? <ReadinessSettings /> : null}
      </section>

      <Section id="guardrails" heading={<h3 className="text-sm font-bold text-white">Guardrail Configuration</h3>} chip={guardrailsConfig ? <Chip tone="ok" dot>loaded</Chip> : loading ? null : <Chip tone="warn" dot>unavailable</Chip>}>
        {loading ? (
          <LoadingSkeleton rows={3} />
        ) : guardrailsConfig ? (
          <>
            <ConfigCards data={guardrailsConfig} from="guardrails" />
            <ConfigBlock title="Full Config (JSON)" data={guardrailsConfig} />
          </>
        ) : (
          <div className="text-center py-6 text-gray-400">No guardrails config endpoint available</div>
        )}
      </Section>

      {!loading && monitorConfig && (
        <Section id="monitor" heading={<h3 className="text-sm font-bold text-white">Monitor Configuration</h3>} chip={<Chip tone="ok" dot>loaded</Chip>}>
          <ConfigCards data={monitorConfig} from="monitor" />
          <ConfigBlock title="Full Config (JSON)" data={monitorConfig} />
        </Section>
      )}

      {featureFlags.length > 0 && (
        <Section id="features" heading={<h3 className="text-sm font-bold text-white">Feature Flags</h3>} chip={<Chip>{featureFlags.length}</Chip>}>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            {featureFlags.map(flag => (
              <div key={flag.name} className="rounded-xl border border-white/10 bg-gradient-to-br from-white/[0.04] to-transparent p-3 flex items-start gap-3">
                <span className="mt-1 inline-block w-2.5 h-2.5 rounded-full bg-blue-400 shrink-0" />
                <div className="min-w-0">
                  <div className="text-xs font-semibold text-white font-mono break-all">{flag.name}</div>
                  <div className="text-xs text-gray-300 mt-0.5">{flag.description}</div>
                </div>
              </div>
            ))}
          </div>
        </Section>
      )}

      <Section id="levels" heading={<h3 className="text-sm font-bold text-white">Optimization Level Reference</h3>}>
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          {[
            { level: 'O0', label: 'None', desc: 'Pass-through; tool output kept whole', color: 'text-gray-300' },
            { level: 'O1', label: 'Light', desc: 'Dedup + whitespace; tool output over 6,000 tokens truncated', color: 'text-blue-300' },
            { level: 'O2', label: 'Standard', desc: 'Light + code/table/record folds + PII', color: 'text-yellow-300' },
            { level: 'O3', label: 'Aggressive', desc: 'Standard with half the tool budget', color: 'text-red-300' },
          ].map(opt => (
            <div key={opt.level} className="rounded-xl border border-white/10 bg-gradient-to-br from-white/[0.04] to-transparent p-3">
              <div className={`text-sm font-bold font-mono ${opt.color}`}>{opt.level}</div>
              <div className="text-xs text-white mt-0.5">{opt.label}</div>
              <div className="text-xs text-gray-300 mt-1">{opt.desc}</div>
            </div>
          ))}
        </div>
      </Section>

      {dirty && (
        <div role="status" data-testid="settings-unsaved" className="sticky bottom-3 z-10 flex flex-wrap items-center gap-2 rounded-xl border border-amber-400/40 bg-black/80 backdrop-blur px-4 py-2.5">
          <span className="cc-text-label font-mono text-amber-200">Unsaved changes: API key</span>
          <span className="ml-auto flex gap-2">
            <button type="button" onClick={() => setApiKeyInput(saved)} data-testid="settings-revert" className="px-3 py-1.5 rounded-lg border border-white/15 bg-white/5 text-xs text-gray-200">Revert</button>
            <button type="button" onClick={handleSaveApiKey} data-testid="settings-save" className="px-3 py-1.5 rounded-lg bg-cc-accent text-xs text-white">Save</button>
          </span>
        </div>
      )}
    </div>
  )
}
