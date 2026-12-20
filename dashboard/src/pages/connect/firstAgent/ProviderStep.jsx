import React from 'react'
import Alert from '../../../components/ds/Alert'
import { checkMessage, inUseWords, modeNote, proxyLines } from '../../../ds/firstAgent'
import { BTN, BTN2, CARD, INPUT } from './ui'

const when = t => (t ? new Date(Number(t) * 1000).toLocaleString() : '')

/** Step 1, controlled: family dropdown (from the server's list), a password key box, Check key (advisory) and Save. */
export default function ProviderStep({ keys, family, onFamily, keyText, onKeyText, check, checking, saving, onCheck, onSave, onRemove, error }) {
  const fams = (keys && keys.families) || []
  const cur = fams.find(f => f.family === family) || fams[0] || null
  const busy = checking || saving
  const cannot = keys && keys.can_store === false
  const msg = check ? checkMessage(check) : null
  const proxies = (keys && keys.proxies) || []
  const fallback = proxies.length === 1 && proxies[0].fallback
  const lines = proxies.length > 1 || fallback ? proxyLines(proxies, cur && cur.family) : []
  const note = cur && cur.set ? modeNote(proxies, cur.family) : null
  return (
    <section className={CARD} data-testid="first-agent-provider">
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-white">Add your provider key</h2>
        <p className="text-sm text-gray-400">Your agent will talk to the proxy, and the proxy talks to the AI provider with this key. It is stored sealed and never shown again; only its last few characters are.</p>
      </div>

      <label className="flex flex-wrap items-center gap-3 text-sm text-gray-300" htmlFor="first-agent-family">Provider
        <select id="first-agent-family" className={INPUT} value={cur ? cur.family : ''} onChange={e => onFamily(e.target.value)} data-testid="first-agent-family">
          {fams.map(f => <option key={f.family} value={f.family}>{f.label}</option>)}
        </select>
      </label>

      {cur ? (
        <p className="text-sm text-gray-300" data-testid="first-agent-in-use">
          In use: <span className="text-white">{inUseWords(cur, proxies)}</span>
          {cur.set && cur.hint ? <> (<span className="font-mono">{cur.hint}</span>{cur.updated_at ? `, saved ${when(cur.updated_at)}` : ''})</> : null}
        </p>
      ) : null}

      {note ? (
        <div className="text-sm text-gray-400" data-testid="first-agent-mode-note">
          <p>{note.text}</p>
          {note.tech ? <TechDetails><p>{note.tech}</p></TechDetails> : null}
        </div>
      ) : null}

      {lines.length ? (
        <div className="space-y-1" data-testid="first-agent-proxies">
          <p className="text-sm text-gray-300">{fallback ? 'Only the proxy this dashboard reads is shown: the other proxies are not reporting.' : 'Your proxies and the pasted keys:'}</p>
          <ul className="space-y-0.5">
            {lines.map(l => (
              <li key={l.id} data-tone={l.tone} className="text-sm text-gray-300">
                <span className="font-mono text-white">{l.id}</span>: <span className={l.tone === 'warn' ? 'text-amber-200' : l.tone === 'ok' ? 'text-emerald-200' : 'text-gray-400'}>{l.text}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {cur && cur.set && keys.proxy_can_read === false ? (
        <Alert tone="warn" title={proxies.length > 1 ? 'The key is saved, but one of your proxies cannot use it yet' : 'The key is saved, but the proxy cannot use it yet'} testid="first-agent-proxy-cannot-read">
          <p>{proxies.length > 1 ? 'That proxy' : 'The proxy'} is not connected to the same database, or does not have the same unlock key as this dashboard, so it cannot open the saved key. Until that is fixed, requests use the proxy's own key if it has one.</p>
          <TechDetails>
            <p>Set <code>CC_PROXY_DSN</code> (the same database as the dashboard) and <code>CC_ENCRYPTION_KEY</code> (the same 64 hex characters) in the proxy's environment, then restart the proxy. The dashboard and the proxy must use the same unlock key.</p>
          </TechDetails>
        </Alert>
      ) : null}

      {cannot ? (
        <Alert tone="warn" title="This install cannot save a key yet" testid="first-agent-cannot-store">
          <p>An administrator needs to finish the install's setup first. You can still check a key here.</p>
          {keys.why_not ? <TechDetails><p>{keys.why_not}</p></TechDetails> : null}
        </Alert>
      ) : null}

      <div className="space-y-2">
        <label className="block text-sm text-gray-300" htmlFor="first-agent-key">{cur && cur.set ? 'Replace it with a new key' : 'Paste your key'}</label>
        <input id="first-agent-key" type="password" autoComplete="off" spellCheck={false} className={`${INPUT} w-full max-w-xl font-mono`}
          value={keyText} onChange={e => onKeyText(e.target.value)} placeholder={cur && cur.family === 'openai' ? 'sk-…' : 'sk-ant-…'} data-testid="first-agent-key" />
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={BTN2} disabled={busy || (!keyText && !(cur && cur.set))} onClick={onCheck} data-testid="first-agent-check">{checking ? 'Checking…' : 'Check key'}</button>
          <button type="button" className={BTN} disabled={busy || !keyText || cannot} onClick={onSave} data-testid="first-agent-save">{saving ? 'Saving…' : 'Save'}</button>
          {cur && cur.set ? <button type="button" className="text-sm text-gray-400 hover:text-red-300 disabled:opacity-50" disabled={busy} onClick={onRemove} data-testid="first-agent-remove">Remove saved key</button> : null}
        </div>
        <p className="cc-text-meta text-gray-500">Checking is optional and only asks the provider whether it knows the key. You can save even when the check fails.</p>
      </div>

      {msg ? <div role="status" data-tone={msg.tone} data-testid="first-agent-check-result"
        className={`text-sm rounded border px-3 py-2 ${msg.tone === 'ok' ? 'border-emerald-500/30 text-emerald-200' : msg.tone === 'warn' ? 'border-amber-500/30 text-amber-200' : 'border-white/10 text-gray-300'}`}>{msg.text}</div> : null}
      {error ? <Alert testid="first-agent-provider-error"><p>{typeof error === 'string' ? error : error.text}</p>{error.tech ? <TechDetails><p>{error.tech}</p></TechDetails> : null}</Alert> : null}
    </section>
  )
}

export function TechDetails({ children }) {
  return (
    <details className="mt-2">
      <summary className="cursor-pointer select-none cc-text-meta text-gray-400 hover:text-gray-200">Technical details</summary>
      <div className="mt-1 cc-text-meta text-gray-300">{children}</div>
    </details>
  )
}
