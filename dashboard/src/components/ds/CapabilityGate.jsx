import React from 'react'
import InfoTip from './InfoTip'
import { useCapability, useExcludedMap, pathExcludedId, excludedText, EXCLUDED_HELP } from '../../ds/capability'

/* The notice a page or panel shows when its capability is excluded. Not "No data available", not "off". */
export function ExcludedNotice({ what = 'This feature', text = 'Excluded by policy.' }) {
  return (
    <div className="p-4 rounded border border-white/10 text-sm text-gray-400" data-testid="excluded-notice" role="status">
      {what}: {text} <InfoTip label="Why is this excluded?">{EXCLUDED_HELP}</InfoTip>
    </div>
  )
}

/* Renders `children` unless capability `id` is excluded, then the notice (or `fallback`). */
export default function CapabilityGate({ id, what, fallback = null, children }) {
  const { excluded, text } = useCapability(id)
  if (!excluded) return children
  return fallback || <ExcludedNotice what={what} text={text} />
}

/* Gates a page route by its path (see PATH_CAPABILITY and pathExcludedId: a merged page's tab path or an old alias of a tab
   is gated by that tab's ids); a path no capability gates renders as it was. Merged pages gate their tabs themselves. */
export function PathGate({ path, children }) {
  const map = useExcludedMap()
  const id = pathExcludedId(path.startsWith('/') ? path : `/${path}`, map)
  return id ? <ExcludedNotice what="This page" text={excludedText(map, id)} /> : children
}
