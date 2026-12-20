import { useEffect, useId, useMemo, useRef, useState } from 'react'
import HoverTip from './ds/HoverTip'
import { scopeLabel } from '../ds/topBar'
import { scope, setScope } from '../api'
import { useStore } from '../store'
import { ORG_DEFAULT, scopeLabeler } from '../scopeState'

// The persistent scope selector and active-scope indicator in the header. Local mode has one implicit namespace,
// so it shows a fixed chip; shared mode lists the organization, catalogs and namespaces this user may browse.
// Inside a workspace (`orgLabel` given) the top of the tree is the workspace's bound catalogs, not the organization.
// compact: a small button showing the current scope (full text in its tooltip and accessible name); the select opens in
// a popover on click and closes on choice, Escape or a click elsewhere.
export default function ScopeSelector({ orgLabel, compact = false } = {}) {
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  const selId = useId()
  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = e => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away); document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])
  const ctx = useStore(s => s.catalogContext)
  const nodes = useStore(s => s.catalogNodes)
  useStore(s => s.scopeEpoch)  // re-render on a scope change
  const labelOf = useMemo(() => scopeLabeler(orgLabel ? nodes.filter(n => n.kind !== 'org') : nodes), [nodes, orgLabel])
  if (!ctx) return null
  if (ctx.mode !== 'shared') {
    return (
      <span className="text-[11px] font-mono px-2 py-1 rounded bg-white/5 text-gray-500" data-testid="scope-indicator"
        title="Single-user install: one implicit organization and namespace">Local · one namespace</span>
    )
  }
  const options = nodes.filter(n => n.privilege)
  const current = scope.scope
  const label = id => (orgLabel && id === ORG_DEFAULT ? orgLabel : labelOf(id))
  if (compact) {
    const text = scopeLabel(label(current))
    return (
      <span className="relative shrink-0" ref={box}>
        <HoverTip tip={text}>
          <button type="button" data-testid="scope-button" aria-haspopup="dialog" aria-expanded={open} aria-label={`${text}. Change scope`}
            onClick={() => setOpen(o => !o)}
            className="flex items-center gap-1.5 px-2 h-7 rounded-lg border border-white/10 bg-white/5 cc-text-meta font-mono text-gray-400 hover:text-gray-200 whitespace-nowrap focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
            <svg aria-hidden="true" viewBox="0 0 16 16" className="w-3.5 h-3.5" fill="none" stroke="currentColor" strokeWidth="1.4">
              <path d="M2 3h12l-4.5 5.5V13l-3 1.5V8.5z" />
            </svg>
            <span data-testid="scope-indicator" className="truncate max-w-[9rem] text-cyan-300">{label(current)}</span>
          </button>
        </HoverTip>
        {open && (
          <span role="dialog" aria-label="Choose scope"
            className="absolute right-0 top-full mt-1 z-50 p-2 rounded-lg border border-white/10 bg-[#0d1117] shadow-2xl flex flex-col gap-1 cc-text-meta font-mono text-gray-500">
            <label htmlFor={selId}>Scope</label>
            <select id={selId} data-testid="scope-selector" value={current} autoFocus
              onChange={e => { setScope(e.target.value); setOpen(false) }}
              className="bg-white/5 border border-white/10 rounded px-2 py-1 text-gray-200 w-64">
              {!options.some(n => n.id === current) && <option value={current}>{label(current)}</option>}
              {options.map(n => (
                <option key={n.id} value={n.id}>{label(n.id)}</option>
              ))}
            </select>
          </span>
        )}
      </span>
    )
  }
  return (
    <label className="flex items-center gap-2 text-[11px] font-mono text-gray-500">
      <span>Scope</span>
      <select data-testid="scope-selector" value={current} onChange={e => setScope(e.target.value)}
        className="bg-white/5 border border-white/10 rounded px-2 py-1 text-gray-200 max-w-[16rem]">
        {!options.some(n => n.id === current) && <option value={current}>{label(current)}</option>}
        {options.map(n => (
          <option key={n.id} value={n.id}>{label(n.id)}</option>
        ))}
      </select>
      <span data-testid="scope-indicator" className="px-2 py-0.5 rounded bg-cyan-500/10 text-cyan-300">
        {label(current)}
      </span>
    </label>
  )
}
