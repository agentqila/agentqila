import { Link } from 'react-router-dom'
import InfoTip from '../../components/ds/InfoTip'
import { Pill, NoData, NoCell, Section, DisabledAction, Seg, TH, TD, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { EDIT_DISABLED } from '../../ds/settingsView'
import { fieldRows, levelRows } from '../../ds/telemetryView'

// The wireframe's Telemetry export controls that the backend cannot change yet: ceiling, export toggle, destination
// actions, signal toggles, level, field send toggles, preview, sampling and scope rules. Everything that exists is read
// from the otel config and the field catalogue; every control is shown disabled with its reason.
export default function TelemetryPanels({ m, otel, cat }) {
  const isAdmin = useIsAdmin()
  const why = isAdmin ? EDIT_DISABLED : MANAGE_REASON
  const fields = fieldRows(cat)
  const levels = levelRows(cat, m.level)
  return (
    <div className="space-y-4" data-testid="telemetry-panels">
      <Section title="Ceiling" testid="otel-ceiling" hint="Rule: a higher level is the ceiling, lower levels only narrow. A cc.config.json value, if present, wins over the UI and locks it here.">
        <NoData id="tel.ceiling" />
        <div className="text-[11px] text-gray-500 font-mono">Every change would go to the <Link className="text-cyan-300 hover:underline" to="/settings/audit/changes">Change log</Link> and could be rolled back.</div>
      </Section>

      <Section title="Export" testid="otel-export"
        guide={{ answers: 'Is anything leaving, and is it working?', watch: 'dropped fields rising, or a failed export', allowed: false, denyReason: why, action: { label: 'Send a test', to: '/settings/telemetry' } }}>
        <Seg label="Export" value={m.exportOff ? 'off' : 'on'} options={[{ id: 'off', label: 'Off', disabled: true, reason: why }, { id: 'on', label: 'On', disabled: true, reason: why }]} />
        <div className="text-[11px] text-gray-500 font-mono">Export default <InfoTip label="About this export">Default is off. Turning it on needs the manage privilege. Prompt and reply content is never exported.</InfoTip></div>
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-2 text-xs font-mono text-gray-300">
          <div>Last export: <NoCell id="tel.counts" /></div><div>Records sent today: <NoCell id="tel.counts" /></div><div>Fields dropped today: <NoCell id="tel.counts" /></div>
        </div>
        <NoData id="tel.counts" compact />
        <NoCell id="tel.edit" label="Turning export on or off here: not available" />
      </Section>

      <Section title="Destination" testid="otel-dest"
        guide={{ answers: 'Where does the data go, and are the keys safe?', watch: 'a destination that failed its last test', allowed: false, denyReason: why, action: { label: 'Send a test', to: '/settings/telemetry' } }}>
        {m.endpoint ? (
          <div className="text-xs font-mono text-gray-300 space-y-0.5">
            <div><b className="text-white">{m.endpoint}</b> <Pill tone={m.exportOff ? 'plain' : 'info'}>{m.exportOff ? 'Off' : 'Configured'}</Pill></div>
            <div>Protocol: {m.protocol || '-'} · Service name: {otel.service_name || '-'} · Environment: {otel.environment || '-'}</div>
            <div>Headers and API key: {m.headersSet ? 'set (never shown; replace only)' : 'not set'}</div>
          </div>) : <div className="text-xs text-gray-500 font-mono">No destination is configured.</div>}
        <div className="flex gap-2 flex-wrap"><DisabledAction label="Test send" reason={why} /><DisabledAction label="Replace key" reason={why} /></div>
      </Section>

      <Section title="Signals" testid="otel-signals" guide={{ answers: 'Which kinds of data are sent?', watch: 'logs on when policy forbids them', healthy: true }}>
        <div className="flex flex-wrap gap-4 text-xs font-mono text-gray-300">
          {m.signals.map(s => <div key={s.name}><b className="text-white">{s.name}</b> <Pill tone={s.dropped > 0 || s.failed > 0 ? 'warn' : 'plain'}>{s.exported == null ? 'state not reported' : `${s.exported} sent; ${s.failed ?? 'unknown'} failed; ${s.dropped ?? 'not reported'} queue drops`}</Pill></div>)}
        </div>
        <div className="text-[10px] text-gray-600 font-mono">Turning a signal on or off needs the config API: {why}.</div>
      </Section>

      <Section title="Level: what each one sends" testid="otel-levels" guide={{ answers: 'How much detail leaves?', watch: 'debug level (blocked by policy here)', healthy: true }}>
        {levels.map(l => (
          <div key={l.name} className="flex gap-3 border-t border-white/5 py-1 text-xs font-mono text-gray-300">
            <span className="w-16"><b className={l.current ? 'text-cyan-300' : 'text-white'}>{l.name}</b></span>{l.current ? <Pill tone="info">Current</Pill> : <span className="w-16" />}
            <span>{l.fields} sendable field{l.fields === 1 ? '' : 's'} added at this level</span>
          </div>))}
      </Section>

      <Section title="Field catalogue" testid="otel-fields" guide={{ answers: 'Exactly which fields may leave?', watch: 'any local-only field (these can never be enabled)', healthy: true }}>
        {!fields.length ? <div className="text-xs text-gray-500 font-mono">The catalogue is empty.</div> : (
          <div className="overflow-x-auto max-h-96 overflow-y-auto"><table className="w-full text-xs font-mono min-w-[34rem]">
            <thead><tr><th className={TH}>Field</th><th className={TH}>Class</th><th className={TH}>Treatment</th><th className={TH}>Send</th></tr></thead>
            <tbody>{fields.map(f => (
              <tr key={`${f.signal}.${f.name}`} className="border-t border-white/5 text-gray-300">
                <td className={TD}>{f.name} <span className="text-gray-600">({f.signal})</span></td><td className={TD}>{f.cls}</td><td className={TD}>{f.treat}</td>
                <td className={TD}>{f.canSend ? <button type="button" disabled aria-disabled="true" title={why} className="px-2 py-0.5 rounded border border-white/10 text-gray-400 opacity-60 cursor-not-allowed">Controlled by level</button> : <Pill tone="bad">Never</Pill>}</td>
              </tr>))}</tbody>
          </table></div>)}
      </Section>

      <Section title="Live preview of one record" testid="otel-preview" guide={{ answers: 'What would one exported record look like?', watch: 'a field you did not expect to see', healthy: true }}>
        <NoData id="tel.preview" />
      </Section>

      <Section title="Sampling rate" testid="otel-sampling" guide={{ answers: 'How much traffic is exported?', watch: 'rate above 50% on a busy namespace', healthy: true }}>
        <NoData id="tel.sampling" /><div className="text-[11px] text-gray-500 font-mono">Sampling exception <InfoTip label="About sampling">Errors are always sent regardless of the rate.</InfoTip></div>
      </Section>

      <Section title="Scope: who sends what where" testid="otel-scopes"
        guide={{ answers: 'Which namespace goes to which destination?', watch: 'a namespace sending to nothing, or to two places', allowed: false, denyReason: why, action: { label: 'Add a scope rule', to: '/settings/telemetry' } }}>
        <NoData id="tel.scopes" />
      </Section>
    </div>
  )
}
