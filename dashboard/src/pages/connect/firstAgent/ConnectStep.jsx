import React, { useMemo } from 'react'
import CopyField, { maskSecret } from '../../../components/ds/CopyField'
import { fill, fillValues } from '../../../ds/connect'
import { CARD, INPUT } from './ui'

/** The tools a first agent can use: the catalogue's base-URL snippets (the same list as the Connect page). */
export function toolOptions(cat) {
  return ((cat && cat.snippets) || []).filter(s => s.path === 'base_url')
}

/** Step 3, controlled: pick a tool, copy one snippet with the address and (while it is on screen) the new token filled in. */
export default function ConnectStep({ cat, proxyUrl, token, tool, onTool }) {
  const opts = toolOptions(cat)
  const cur = opts.find(s => s.id === tool) || opts[0] || null
  const { values, proxyIsExample } = useMemo(() => fillValues(cat, proxyUrl, ''), [cat, proxyUrl])
  const withToken = token ? { ...values, WORKSPACE_TOKEN: token } : values
  const text = cur ? fill(cur.template, withToken) : ''
  const shown = token ? text.split(token).join(maskSecret(token)) : text
  return (
    <section className={CARD} data-testid="first-agent-connect">
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-white">Point your agent at the proxy</h2>
        <p className="text-sm text-gray-400">Pick the tool your agent is built with, then copy these lines into its settings.</p>
      </div>
      <label className="flex flex-wrap items-center gap-3 text-sm text-gray-300" htmlFor="first-agent-tool">Your tool
        <select id="first-agent-tool" className={INPUT} value={cur ? cur.id : ''} onChange={e => onTool(e.target.value)} data-testid="first-agent-tool">
          {opts.map(s => <option key={s.id} value={s.id}>{s.title}</option>)}
        </select>
      </label>
      {cur ? <CopyField value={text} display={shown} multiline label={cur.title} hideLabel testid="first-agent-snippet" /> : null}
      <p className="cc-text-meta text-gray-400" data-testid="first-agent-snippet-note">
        {token ? 'Your new token is filled in (hidden on screen; Copy includes it).' : `The token spot shows ${values.WORKSPACE_TOKEN}: replace it with your workspace token.`}
        {proxyIsExample ? ' The address is the usual local one; change it if your agent reaches the proxy another way.' : ''}
      </p>
    </section>
  )
}
