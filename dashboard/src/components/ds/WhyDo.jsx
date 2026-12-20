import React from 'react'
import { Link, useLocation } from 'react-router-dom'
import { whyDoModel } from '../../ds/pageStory'
import { useWsTo } from './useHubBase'
import { entityLink } from '../../ds/entityLinks'
import { parseWsPath } from '../../shell'
import InfoTip from './InfoTip'
import { useExcludedMap } from '../../ds/capability'

/* Why this page matters (PAGE_WHY for the route) and the one thing to do now. Props: action ({label, to}: `to` is a page
   path, the /w/<ws> prefix is added), allowed (false -> disabled), perm (the privilege named when disabled), denyReason,
   healthy (-> "No action needed"), why (override the PAGE_WHY sentence), path (override the route), entity ({kind, id, tab,
   sub}: the action opens that entity's page via ds/entityLinks; when it cannot be followed the action is disabled with why). */
export default function WhyDo({ action = null, allowed = true, perm = '', denyReason = '', healthy = false, why = '', path, entity = null }) {
  const { pathname } = useLocation()
  const ws = useWsTo()
  const excluded = useExcludedMap()
  let act = action, ok = allowed, deny = denyReason, prefixed = false
  if (entity && action) {
    const inWs = parseWsPath(pathname)
    const l = entityLink(entity, { currentWs: inWs ? inWs.ws : '', excluded })
    if (l.href) { act = { ...action, to: l.href }; prefixed = true } else { ok = false; deny = l.reason || 'Nothing to open' }
  }
  const m = whyDoModel({ path: path || pathname, action: act, allowed: ok, perm, denyReason: deny, healthy, why })
  return (
    <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 text-xs" data-testid="why-do" data-kind={m.kind}>
      {m.why ? <InfoTip label="Why this matters" testid="why-do-why"><span className="text-gray-400">Why:</span> {m.why}</InfoTip> : null}
      {m.kind === 'action' || m.kind === 'confirm' ? <Link to={prefixed ? m.to : ws(m.to || '/')} className="font-mono text-cyan-300 hover:underline" data-testid="why-do-action">{m.label} →</Link> : null}
      {m.kind === 'denied' ? (
        <span className="font-mono">
          <button type="button" disabled aria-disabled="true" title={m.reason} className="text-gray-600 cursor-not-allowed">{m.label}</button>
          <span className="ml-2 text-gray-500">{m.reason}</span>
        </span>
      ) : null}
      {m.kind === 'none' ? <span className="font-mono text-gray-500">{m.label}</span> : null}
    </div>
  )
}
