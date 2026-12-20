import { NavLink } from 'react-router-dom'
import InfoTip from '../../components/ds/InfoTip'
import useLoad from '../../components/ds/useLoad'
import StatTile from '../../components/ds/StatTile'
import { apiFetch } from '../../api'
import { useStore } from '../../store'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { tabCapability } from '../../ds/hubTabs'
import PrivacyModes from './PrivacyModes'
import PageViewsSetting from './PageViewsSetting'
import LoadNotes from '../../components/ds/LoadNotes'
import { trapRead } from '../../ds/loadNotes'
import ConfigByLevel from './ConfigByLevel'
import EvaluationSettings from '../../components/ds/EvaluationSettings'
import TelemetryPanels from './TelemetryPanels'
import { adminPath, adminModeOf } from '../../ds/navLayout'
import { EDIT_DISABLED, catalogueGroups, otelModel, privacyModel, setCount } from '../../ds/settingsView'

const NEEDS_ADMIN = 'Needs the config privilege (admin role)'
const TAB = ({ isActive }) => `px-3 py-1 text-xs font-mono rounded ${isActive ? 'bg-cyan-500/10 text-cyan-300' : 'text-gray-500 hover:text-gray-300'}`

// The Settings sections (plan cluster C8). General, Configuration, Telemetry export and Content privacy are the pages they were; Audit
// (the Change log, Compliance and Admin audit group) and Dictionary joined them. Dictionary is hidden while `ui:dictionary` is excluded.
export function SettingsTabs() {
  const excluded = useExcludedMap()
  const mode = adminModeOf(useStore(s => s.catalogContext))
  const dictionaryOn = !tabCapability('settings', 'dictionary').some(id => isExcluded(excluded, id))
  // The Instance settings tabs (ds/adminLayout.js ADMIN_TAB_SETS) are the ONE way between these pages (their sidebar rows are folded into one
  // row): each opens at the URL of this install's mode, so the open tab is the one lit, in the console too.
  const at = (k) => adminPath(k, mode)
  return (
    <nav className="flex gap-1 flex-wrap" aria-label="Settings sections" data-testid="settings-tabs">
      <NavLink end to="/settings" className={TAB}>General</NavLink>
      <NavLink end to={at('configuration')} className={TAB}>Configuration</NavLink>
      <NavLink end to={at('telemetry')} className={TAB}>Telemetry export</NavLink>
      <NavLink end to={at('telemetry-schema')} className={TAB}>Telemetry schema</NavLink>
      <NavLink end to={at('telemetry-me')} className={TAB}>My telemetry</NavLink>
      <NavLink end to={at('privacy')} className={TAB}>Content privacy</NavLink>
      <NavLink end to={at('evaluation-settings')} className={TAB}>Evaluation</NavLink>
      <NavLink end to={at('custody')} className={TAB}>Re-identification</NavLink>
      <NavLink to="/settings/audit" className={TAB}>Audit</NavLink>
      {dictionaryOn ? <NavLink to="/settings/dictionary" className={TAB}>Dictionary</NavLink> : null}
    </nav>
  )
}

async function getJson(path, needsAdmin = false) {
  const r = await apiFetch(path)
  if (r.status === 403) throw new Error(needsAdmin ? NEEDS_ADMIN : 'Not permitted for your role')
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  return r.json()
}

function useAdminRead(fn, deps = []) {
  const isAdmin = useStore(s => s.user?.role === 'admin')
  return useLoad(() => (isAdmin ? fn() : Promise.reject(new Error(NEEDS_ADMIN))), [isAdmin, ...deps])
}

function Shell({ title, children }) {
  return (
    <div className="space-y-4" data-testid="settings-page">
      <h2 className="text-lg font-bold text-white">{title}</h2>
      <SettingsTabs />
      {children}
    </div>
  )
}

const Card = ({ title, children, testid }) => (
  <section className="glass-card p-4 space-y-2" data-testid={testid}>
    <h3 className="text-sm font-bold text-gray-200">{title}</h3>
    {children}
  </section>
)

const Row = ({ label, value, mono = true }) => (
  <div className="flex justify-between gap-4 py-1 border-b border-white/5 last:border-0 text-xs">
    <span className="text-gray-500">{label}</span><span className={`text-gray-300 text-right ${mono ? 'font-mono' : ''}`}>{value ?? '—'}</span>
  </div>
)

const Unavailable = ({ error }) => <p className="text-xs text-gray-500 font-mono" role="status">Unavailable: {error}</p>

export function EvaluationSettingsPage() {
  return (
    <Shell title="Settings: evaluation">
      <EvaluationSettings />
    </Shell>
  )
}

export function ConfigurationPage() {
  const [{ data, loading, error }] = useAdminRead(() => getJson('/api/config/overview', true))
  return (
    <Shell title="Settings: configuration">
      <p className="text-xs text-gray-500">Configuration <InfoTip label="About this page">Where each setting is set, its current value and the level it applies at. Admins can change the safe instance settings here; secrets show only whether they are set and are never editable.</InfoTip></p>
      {error ? <Unavailable error={error} /> : loading ? <div className="skeleton h-20" /> : (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
            <StatTile label="Changed from default" value={setCount(data.items)} sub={`of ${data.items.length} settings listed`}
              guide={{ answers: 'How many settings differ from the built-in default.', watch: 'A secret or key that should be set but is not.' }} />
            <StatTile label="Install mode" value={data.install_mode} sub="local: one person on loopback; shared: multi-user" />
            <StatTile label="cc.config.json" value={data.config_file} sub="rules, channels and telemetry live here" />
          </div>
          <ConfigByLevel data={data} />
          <p className="text-[10px] font-mono text-gray-500">Admins can change the safe instance settings above. Other rows: {EDIT_DISABLED}.</p>
        </>
      )}
    </Shell>
  )
}

export function TelemetryPage() {
  const [{ data, loading, error }] = useAdminRead(() => Promise.all([getJson('/api/config/otel', true), getJson('/api/config/telemetry-catalog', true)]))
  const [otel, cat] = data || [null, null]
  const m = otelModel(otel)
  const num = n => (n == null ? 'needs data' : n.toLocaleString())
  return (
    <Shell title="Settings: telemetry export">
      {error ? <Unavailable error={error} /> : loading ? <div className="skeleton h-20" /> : (
        <>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatTile label="Export" value={m.exportOff ? 'Off' : m.state === 'on' ? 'On' : 'Check'} sub={m.status}
              guide={{ answers: 'Whether anything is sent outside this install.', watch: 'On while you did not intend to export.', healthy: m.exportOff || m.state === 'on' }} />
            <StatTile label="Level" value={m.level || '—'} sub="error, warn, info, debug (more detail at lower levels)" />
            <StatTile label="Dropped fields" value={num(m.droppedFields)} sub="removed by the export guard"
              guide={{ answers: 'Fields blocked because the catalogue does not list them.', watch: 'A rising count after an upgrade.', healthy: m.droppedFields === 0 || m.droppedFields == null }} />
            <StatTile label="Record failures" value={num(m.recordFailed)} sub="proxy report" />
          </div>
          <TelemetryPanels m={m} otel={otel} cat={cat} />
          <Card title="Destination and signals" testid="otel-destination">
            <Row label="Endpoint (no credentials)" value={m.endpoint || 'not set'} />
            <Row label="Protocol" value={m.protocol || '—'} />
            <Row label="Headers" value={m.headersSet ? 'set (hidden)' : 'not set'} />
            {m.signals.map(s => <Row key={s.name} label={`${s.name}: exported / failed / queue drops`} value={s.exported == null ? 'needs data (proxy not reporting)' : `${s.exported} / ${s.failed ?? 'unknown'} / ${s.dropped ?? 'not reported'}`} />)}
            {m.warnings.map((w, i) => <p key={i} className="text-[11px] text-yellow-300">Warning: {w}</p>)}
            <p className="text-[10px] font-mono text-gray-500 cursor-not-allowed" aria-disabled="true" title={EDIT_DISABLED}>Edit controls disabled: {EDIT_DISABLED}.</p>
          </Card>
          <Card title={`Governed fields (catalogue v${cat.catalog_version})`} testid="otel-catalogue">
            <p className="text-xs text-gray-500">Allow-list <InfoTip label="About governed fields">Only listed fields can ever leave. Everything else is dropped before export.</InfoTip></p>
            {catalogueGroups(cat).map(g => (
              <details key={g.key} className="text-xs">
                <summary className="cursor-pointer text-gray-300">{g.label} ({g.fields.length})</summary>
                <ul className="mt-1 space-y-0.5">
                  {g.fields.map(f => <li key={`${f.signal}.${f.name}`} className="text-gray-500"><span className="font-mono text-gray-300">{f.name}</span> ({f.signal}, from {f.level}) {f.description}</li>)}
                </ul>
              </details>
            ))}
            <details className="text-xs">
              <summary className="cursor-pointer text-gray-300">Never leaves ({cat.never_leaves.length})</summary>
              <ul className="mt-1 list-disc pl-4 text-gray-500">{cat.never_leaves.map((t, i) => <li key={i}>{t}</li>)}</ul>
            </details>
          </Card>
        </>
      )}
    </Shell>
  )
}

export function PrivacyPage() {
  const [{ data, loading, error }, reload] = useLoad(async () => {
    const failed = []
    const [st, comp, pm] = await Promise.all([getJson('/api/content-storage'), getJson('/api/compliance').catch(trapRead(failed, 'compliance')),
      getJson('/api/privacy-mode').catch(trapRead(failed, 'privacy mode'))])
    return { ...privacyModel(st, comp, pm), failed }
  })
  const p = data
  const word = v => (v === 'on' ? 'On' : v === 'off' ? 'Off' : 'Unknown')
  return (
    <Shell title="Settings: content privacy">
      {error ? <Unavailable error={error} /> : loading || !p ? <div className="skeleton h-20" /> : (
        <>
          <LoadNotes notes={p.failed} />
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatTile label="Content storage" value={word(p.storage)} sub={p.protection ? `stored ${p.protection}, never raw` : 'set on the proxy: CC_PROXY_STORE_CONTENT'}
              guide={{ answers: 'Whether prompts and responses are kept at all.', watch: 'On when you expect metrics only.', healthy: p.storage === 'off' }} />
            <StatTile label="Encryption key" value={p.keySet == null ? 'Unknown' : p.keySet ? 'Set' : 'Not set'} sub="CC_ENCRYPTION_KEY, value never shown"
              guide={{ answers: 'Whether vaulted PII can be restored.', watch: 'Not set while content is stored.', healthy: p.keySet === true || p.storage === 'off' }} />
            <StatTile label="PII vault" value={p.vault} sub="rows stored with vault tokens" />
            <StatTile label="Stored rows" value={p.rows == null ? (p.rowsNote || 'needs data') : `${p.rowsApprox ? '~' : ''}${p.rows.toLocaleString()}`} sub={p.rowsApprox ? `estimate; ${p.rowsNote}` : p.rowsNote || undefined} />
          </div>
          <PrivacyModes privacy={p} onChanged={reload} />
          <PageViewsSetting />
        </>
      )}
    </Shell>
  )
}
