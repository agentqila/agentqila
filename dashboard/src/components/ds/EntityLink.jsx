import React from 'react'
import { Link, useLocation } from 'react-router-dom'
import { entityLink } from '../../ds/entityLinks'
import { parseWsPath } from '../../shell'
import { useExcludedMap } from '../../ds/capability'

/* A run / session / sub-agent / span / tool / ... as a link to its page (ds/entityLinks.js is the only route map).
   Props: kind, id, ws (the entity's workspace when known), label, redacted, className, tab / sub (a run's tab or replay/provenance page), bare (keep the caller's link look), children (label). Muted id, underline on hover (no
   blue noise in tables). When the link cannot be followed (excluded by policy, another workspace, redacted) it renders
   plain text whose title gives the reason. `current` marks the page being viewed (aria-current, no link). */
export default function EntityLink({ kind, id, ws, label, redacted, current = false, className = '', children, tab, sub, bare = false }) {
  const { pathname } = useLocation()
  const inWs = parseWsPath(pathname)
  const excluded = useExcludedMap()
  const l = entityLink({ kind, id, ws, label: typeof children === 'string' ? children : label, redacted, tab, sub }, { currentWs: inWs ? inWs.ws : '', excluded })
  const common = { 'data-testid': 'entity-link', 'data-kind': kind, title: l.reason || (l.id && l.label !== l.id ? l.id : undefined) }
  if (current) return <span {...common} aria-current="page" className={`font-mono text-gray-200 ${className}`}>{l.label}</span>
  if (!l.href) return <span {...common} className={`font-mono text-gray-500 ${className}`}>{children && typeof children !== 'string' ? children : l.label}{l.reason ? <span className="sr-only"> ({l.reason})</span> : null}</span>
  // bare: the caller's className only (a page keeping its own link look); children that are not a string are rendered as given
  const body = children && typeof children !== 'string' ? children : l.label
  return <Link {...common} to={l.href} className={bare ? className : `font-mono text-gray-300 hover:text-cyan-300 hover:underline ${className}`}>{body}</Link>
}
