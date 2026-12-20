import React, { useState } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import { NoData, NoCell, Pill, Section, DisabledAction, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import KeyManagement from './KeyManagement'
import { MODE_DETAILS, MODE_METADATA, allowedModes, changeKind, keyStatus } from '../../ds/settingsView'

// The three content privacy modes (decision D9). The org holds the key and sets the FLOOR; a workspace may choose a
// stricter mode, never a looser one; a run has no switch. The server (Rust core) decides every change: this page only
// greys out the choices it would refuse and shows its reason when it refuses one. A stricter mode applies to new
// content only. Local mode has one implicit org and workspace, so both settings live here.
function Picker({ label, tip, scope, floor, current, isAdmin, onDone, testid }) {
  const options = allowedModes(scope, floor)
  const [pick, setPick] = useState(current)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const kind = changeKind(current, pick)
  async function apply() {
    setBusy(true); setMsg(null)
    try {
      const r = await apiFetch('/api/privacy-mode', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ scope, mode: pick }) })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) setMsg({ bad: true, text: j.reason || j.error || `Refused (HTTP ${r.status})` })
      else { setMsg({ bad: false, text: j.change === 'same' ? 'No change.' : `Now ${j.to}. New content only.` }); onDone && onDone() }
    } catch (e) { setMsg({ bad: true, text: 'Could not reach the server.' }) } finally { setBusy(false) }
  }
  return (
    <div className="space-y-1" data-testid={testid}>
      <div className="text-xs font-bold text-gray-200">{label} <InfoTip label={`About ${label}`}>{tip}</InfoTip></div>
      <div className="flex items-center gap-2 flex-wrap">
        <select value={pick} onChange={e => setPick(e.target.value)} disabled={!isAdmin || busy} aria-label={label}
          className="bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200">
          {['standard', 'encrypted', 'sealed'].map(m => <option key={m} value={m} disabled={!options.includes(m)} className="bg-[#10151D]">{MODE_DETAILS[m].title}{options.includes(m) ? '' : ' (below the floor)'}</option>)}
        </select>
        {isAdmin
          ? <button type="button" onClick={apply} disabled={busy || kind === 'same'} className="px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50">{kind === 'weaken' ? 'Weaken (logged)' : 'Apply'}</button>
          : <DisabledAction label="Apply" reason={MANAGE_REASON} />}
        {msg ? <span role="status" className={`text-[11px] font-mono ${msg.bad ? 'text-red-300' : 'text-green-300'}`}>{msg.text}</span> : null}
      </div>
    </div>
  )
}

export default function PrivacyModes({ privacy, onChanged }) {
  const isAdmin = useIsAdmin()
  const current = privacy.mode
  const [view, setView] = useState(current)
  const d = MODE_DETAILS[view]
  const key = keyStatus(view, privacy.keySet)
  const why = isAdmin ? 'Set the key where the proxy runs' : MANAGE_REASON
  return (
    <div className="space-y-4" data-testid="privacy-modes">
      <div className="text-xs text-gray-400 font-mono">Content privacy <InfoTip label="What privacy modes do">Choose what is kept of prompts, replies and tool arguments. The organization sets a floor and holds the key. A workspace may choose a stricter mode, never a looser one. A run has no switch: it shows the mode it ran under. A stricter mode applies to new content only; stored content stays as it was. Local mode has one implicit organization and workspace.</InfoTip></div>
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3" role="group" aria-label="Content privacy mode">
        {Object.entries(MODE_DETAILS).map(([id, m]) => (
          <button key={id} type="button" aria-pressed={view === id} onClick={() => setView(id)}
            className={`text-left rounded-lg p-3 space-y-1 ${view === id ? 'border-2 border-cyan-400 bg-cyan-500/5' : 'border border-white/10'}`}>
            <div className="flex items-center gap-2 text-sm font-bold text-white">{m.title} <Pill tone={id === current ? 'ok' : 'plain'}>{m.pill}</Pill>{id === current ? <Pill tone="info">Current</Pill> : null}</div>
            <div className="text-xs text-gray-300">{m.text}</div><div className="text-[11px] text-gray-500 font-mono">{m.sub}</div>
          </button>))}
      </div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 rounded-lg border border-white/10 p-3">
        <Picker key={`org-${privacy.floor}`} label="Organization floor" scope="org" floor={privacy.floor} current={privacy.floor} isAdmin={isAdmin} onDone={onChanged} testid="privacy-floor"
          tip="The least strict mode any workspace may run. Lowering it needs the manage privilege and is written to the audit log." />
        <Picker key={`ws-${privacy.mode}-${privacy.floor}`} label="This workspace" scope={privacy.wsId} floor={privacy.floor} current={privacy.mode} isAdmin={isAdmin} onDone={onChanged} testid="privacy-workspace"
          tip="Stricter than the floor or equal to it, never looser. Weakening an earlier stricter choice needs the manage privilege and is written to the audit log." />
      </div>
      <div className="text-[11px] text-gray-400 font-mono rounded-lg border border-white/10 p-3" data-testid="privacy-honest-limit"><b className="text-gray-200">Honest limit.</b> The proxy sees plaintext in memory while it forwards a request. These modes govern what is stored, not what a hostile host can read. <InfoTip label="Honest limits">Whatever the mode, the proxy sees plaintext in memory while it compresses and guards a request. The privacy modes control what is stored and shown, not what the proxy can read in flight, and they do not protect against a hostile host or memory inspection. The embedded placement runs the proxy inside your own process, so data never leaves it. Detection is by pattern rules, not a legal classification.</InfoTip></div>

      <Section title={`What the dashboard shows in ${d.title} mode`} testid="privacy-shows" hint={view === current ? 'This is the current mode' : `Preview of ${d.title}: not applied`}
        guide={{ answers: 'What can a reader of this console see?', watch: 'Standard mode on regulated data', healthy: view !== 'standard', action: { label: 'Open Compliance', to: '/settings/audit/compliance' } }}>
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div>
            <div className="text-xs font-bold text-gray-200 mb-1">Prompt and reply content</div>
            {d.sealed
              ? <div className="rounded border border-dashed border-white/15 p-2 text-xs font-mono text-gray-300"><b>Content is not shown: metadata only.</b> {d.sealedWhy}</div>
              : <div className="rounded border border-white/10 p-2 text-xs font-mono text-gray-300">Redacted text only, and only when "store redacted text" is on. Raw content is never stored.</div>}
          </div>
          <div>
            <div className="text-xs font-bold text-gray-200 mb-1">Who can read content</div>
            {d.readers.map(([who, can]) => <div key={who} className="flex justify-between gap-3 border-t border-white/5 py-1 text-xs font-mono text-gray-300"><span>{who}</span><span className="text-white">{can}</span></div>)}
          </div>
        </div>
        <div className="text-xs font-bold text-gray-200 pt-2">Metadata (shown in every mode) <span className="font-normal text-gray-500">projected without text</span></div>
        {MODE_METADATA.map(([k, v]) => <div key={k} className="flex gap-3 border-t border-white/5 py-1 text-xs font-mono text-gray-300"><span className="w-20 text-gray-400">{k}</span><span>{v}</span></div>)}
      </Section>

      <Section title="Key status" testid="privacy-key" right={<Pill tone={key.tone}>{key.label}</Pill>}
        guide={{ answers: 'Can content still be restored?', watch: 'key missing or rotated', healthy: !key.act, allowed: false, denyReason: why, action: key.act ? { label: key.act, to: '/settings/privacy' } : null }}>
        <div className="text-xs text-gray-300 font-mono">{key.text}</div>
        <div className="text-xs text-gray-300 font-mono">Restore tokenized values: <b>{key.restore}</b></div>
        <div className="text-[10px] font-mono text-gray-600">Key rotation (a previous key still needed for old content) is not reported: <NoCell id="priv.key" label="not captured" /></div>
        <NoData id="priv.key" compact />
        <div className="text-[10px] font-mono text-gray-600">Key is set on the proxy host <InfoTip label="Where the key is set">The key is CC_ENCRYPTION_KEY (64 hex characters) on the proxy and the dashboard host. The dashboard never shows it, and Encrypted cannot be chosen until it is set.</InfoTip></div>
      </Section>

      <KeyManagement />
    </div>
  )
}
