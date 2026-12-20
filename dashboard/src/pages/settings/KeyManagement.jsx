import React, { useCallback, useEffect, useState } from 'react'
import { askConfirm } from '../../components/ds/askConfirm'
import InfoTip from '../../components/ds/InfoTip'
import { Pill, Section, DisabledAction, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { apiFetch } from '../../api'
import { KEY_PROVIDERS, keyMgmtModel, keyConfirmName } from '../../ds/settingsView'

// Key management (BYOK): which key service key encrypts this organization's stored content. The master key stays in
// the customer's own KMS; this page shows a reference to it (never a secret), its state, and the admin actions. The
// server (Rust core + key_management.py) judges every change; this page only shows its answer.
const BASE = '/api/account/key-management'
const FIELD = 'bg-transparent border border-white/15 rounded px-2 py-1 text-xs font-mono text-gray-200'
const BTN = 'px-2.5 py-1 rounded border border-cyan-400/40 text-xs text-cyan-200 disabled:opacity-50'

export default function KeyManagement() {
  const isAdmin = useIsAdmin()
  const [st, setSt] = useState(null)
  const [msg, setMsg] = useState(null)
  const [busy, setBusy] = useState(false)
  const [rotation, setRotation] = useState({ cursor: '', failed: 0 })
  const [form, setForm] = useState({ provider: 'aws', key_ref: '', region: '' })
  const load = useCallback(async () => {
    try {
      const r = await apiFetch(BASE)
      setSt(r.ok ? await r.json() : null)
    } catch (e) { setSt(null) }
  }, [])
  useEffect(() => { load() }, [load])
  const m = keyMgmtModel(st)

  async function act(path, method, body, done) {
    setBusy(true); setMsg(null)
    try {
      const r = await apiFetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })
      const j = await r.json().catch(() => ({}))
      if (!r.ok) {
        if (j.error === 'rotation_revision_conflict_restart') setRotation({ cursor: '', failed: 0 })
        setMsg({ bad: true, text: j.reason || j.error || `Refused (HTTP ${r.status})` })
      }
      else { setMsg({ bad: false, text: done(j) }); await load() }
    } catch (e) { setMsg({ bad: true, text: 'Could not reach the server.' }) } finally { setBusy(false) }
  }
  const providerName = (KEY_PROVIDERS.find(p => p[0] === m.provider) || [])[1] || m.provider
  const fact = (k, v, title) => (
    <div className="flex justify-between gap-3 border-t border-white/5 py-1"><span className="text-gray-400">{k}</span><span className="text-white truncate" title={title}>{v}</span></div>
  )
  const configureBody = form.provider === 'local'
    ? { provider: 'local' }
    : { provider: form.provider, key_ref: form.key_ref.trim(), region: form.region.trim() || undefined }
  return (
    <Section title="Key management" testid="privacy-kms" right={<Pill tone={m.tone}>{m.label}</Pill>}
      guide={{ answers: 'Whose key encrypts stored content, and is it usable?', watch: 'revoked, disabled or unreachable key', healthy: m.tone === 'ok' || m.tone === 'plain', allowed: isAdmin, denyReason: MANAGE_REASON }}>
      <div className="text-xs text-gray-300 font-mono">{m.text}</div>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-x-6 text-xs font-mono text-gray-300" data-testid="kms-facts">
        {fact('Provider', providerName)}
        {fact('Key id', m.keyId || 'installation key', m.keyId)}
        {fact('Version', m.version ?? 'unknown')}
        {fact('Key-operation audit', st?.audit?.state || 'unknown')}
        {st?.audit?.failed > 0 && fact('Audit deliveries failed (this process)', st.audit.failed)}
        {fact('Last rotated', m.rotatedAt ? new Date(m.rotatedAt).toLocaleString() : 'never')}
        {fact('Content pairs under key service', m.rows ? `${m.rows.envelope}${m.rowsNote ? ` (${m.rowsNote})` : ''}` : (m.rowsNote || 'unknown'))}
        {fact('Content pairs under installation key', m.rows ? `${m.rows.legacy}${m.rowsNote ? ` (${m.rowsNote})` : ''}` : (m.rowsNote || 'unknown'))}
      </div>
      <div className="flex items-center gap-2 flex-wrap pt-2">
        {isAdmin ? (
          <>
            <button type="button" className={BTN} disabled={busy || !m.canRotate}
              onClick={() => act(`${BASE}/rotate`, 'POST', { after: rotation.cursor }, j => {
                const failed = (rotation.cursor ? rotation.failed : 0) + (j.failed || 0)
                setRotation({ cursor: j.more ? j.last : '', failed: j.more ? failed : 0 })
                return `Re-wrapped ${j.rewrapped} retained record(s). ${j.more ? 'More remain; continue the scan.' : 'Supported-store scan finished.'}${failed ? ` ${failed} failed; retain old keys and restart after fixing access.` : ''}${j.safe_to_retire_old_key === false ? ' Keep old keys enabled: rotation coverage is incomplete for ' + (j.unverified_stores || []).join(', ') + '.' : ' Retain old keys until every batch succeeds.'}`
              })}>Rotate (re-wrap data keys)</button>
            {rotation.cursor && <span className="cc-text-body">More records remain. Use Rotate to continue the scan.</span>}
            {m.canEnable
              ? <button type="button" className={BTN} disabled={busy} onClick={() => act(`${BASE}/enable`, 'POST', {}, () => 'Key enabled.')}>Enable key</button>
              : <button type="button" className="px-2.5 py-1 rounded border border-red-400/40 text-xs text-red-200 disabled:opacity-50" disabled={busy || !m.canDisable}
                onClick={async () => { if (await askConfirm({ title: 'Disable the encryption key?', body: 'Encrypted content becomes unreadable and nothing new is written until you enable the key again. This is logged.', confirmLabel: 'Disable key', danger: true, typeToConfirm: keyConfirmName(m.keyId) })) act(`${BASE}/disable`, 'POST', {}, () => 'Key disabled.') }}>Disable key (logged)</button>}
          </>
        ) : <DisabledAction label="Rotate or disable" reason={MANAGE_REASON} />}
        {msg ? <span role="status" className={`text-[11px] font-mono ${msg.bad ? 'text-red-300' : 'text-green-300'}`}>{msg.text}</span> : null}
      </div>
      {isAdmin ? (
        <div className="flex items-center gap-2 flex-wrap pt-2" data-testid="kms-configure">
          <select aria-label="Key provider" value={form.provider} onChange={e => setForm({ ...form, provider: e.target.value })} className={FIELD}>
            {KEY_PROVIDERS.map(([id, name]) => <option key={id} value={id} className="bg-[#10151D]">{name}</option>)}
          </select>
          {form.provider !== 'local' ? <input aria-label="Key reference" placeholder="key ARN, URL or resource name" value={form.key_ref} onChange={e => setForm({ ...form, key_ref: e.target.value })} className={`${FIELD} w-72`} /> : null}
          {form.provider === 'aws' ? <input aria-label="AWS region" placeholder="region (optional)" value={form.region} onChange={e => setForm({ ...form, region: e.target.value })} className={`${FIELD} w-32`} /> : null}
          <button type="button" className={BTN} disabled={busy || (form.provider !== 'local' && !form.key_ref.trim())}
            onClick={() => act(BASE, 'PUT', configureBody, j => { setRotation({ cursor: '', failed: 0 }); return `Now ${j.provider}.` })}>Use this key</button>
        </div>
      ) : null}
      <div className="text-[10px] font-mono text-gray-600">
        The master key stays in your key service; this installation only asks it to wrap and unwrap short-lived data keys, and never sees the key. Credentials come from the host (environment, instance role), not from this page.{' '}
        <InfoTip label="Honest limit of key management">A key service protects stored content at rest and lets you revoke access: disable or destroy the key and the data becomes unreadable once the short in-memory cache of data keys expires. It does not protect against someone who can read the memory of this process: the proxy holds plaintext while it forwards a request.</InfoTip>
      </div>
    </Section>
  )
}
