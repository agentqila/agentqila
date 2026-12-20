import React from 'react'
import Alert from '../../../components/ds/Alert'
import CopyField from '../../../components/ds/CopyField'
import { BTN, BTN2, CARD, INPUT } from './ui'

/** Step 2, controlled: name (default my-first-agent), Create (disabled while busy), the new token shown once with Copy. */
export default function TokenStep({ name, onName, busy, onCreate, created, onDismiss, tokens, error }) {
  const have = (tokens || []).length
  return (
    <section className={CARD} data-testid="first-agent-token">
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-white">Create a workspace token</h2>
        <p className="text-sm text-gray-400">Your agent uses this token instead of the provider key. It tells the proxy which workspace the requests belong to.</p>
      </div>
      {created ? (
        <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-4 space-y-3" data-testid="first-agent-new-token">
          <p className="text-sm text-amber-200">Copy your token “{created.name}” now. It is shown only this once.</p>
          <CopyField value={created.token} label="Token" testid="first-agent-token-value" />
          <p className="cc-text-meta text-gray-400">The next step puts it into your agent's settings for you while this page stays open.</p>
          <button type="button" className={BTN2} onClick={onDismiss} data-testid="first-agent-token-dismiss">I have copied it, hide it</button>
        </div>
      ) : (
        <div className="space-y-2">
          {have ? <p className="text-sm text-gray-400" data-testid="first-agent-token-count">You already have {have} token{have === 1 ? '' : 's'} here. A token is shown only when it is made, so create another for this agent.</p> : null}
          <label className="flex flex-wrap items-center gap-3 text-sm text-gray-300" htmlFor="first-agent-token-name">Token name
            <input id="first-agent-token-name" className={`${INPUT} w-64`} value={name} onChange={e => onName(e.target.value)} maxLength={80} data-testid="first-agent-token-name" />
          </label>
          <button type="button" className={BTN} disabled={busy || !String(name || '').trim()} onClick={onCreate} data-testid="first-agent-create-token">
            {busy ? 'Creating…' : have ? 'Create another' : 'Create token'}
          </button>
        </div>
      )}
      {error ? <Alert testid="first-agent-token-error">{error}</Alert> : null}
    </section>
  )
}
