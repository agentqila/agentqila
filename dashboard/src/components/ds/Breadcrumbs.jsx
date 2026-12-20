import { useEffect, useRef, useState } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import InfoTip from './InfoTip'
import HoverTip from './HoverTip'
import { pageWhy } from '../../ds/pageWhy'
import { collapseCrumbs, crumbPath, crumbKind } from '../../ds/topBar'

// The '…' between the first and the last two crumbs: the full path in its tooltip and accessible name, and a click
// opens a menu with the hidden crumbs so none of them stops being reachable.
function Ellipsis({ crumb, navigate }) {
  const [open, setOpen] = useState(false)
  const box = useRef(null)
  useEffect(() => {
    if (!open) return undefined
    const away = (e) => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = (e) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away); document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); document.removeEventListener('keydown', esc) }
  }, [open])
  return (
    <span className="relative" ref={box}>
      <HoverTip tip={crumb.title} align="left">
        <button type="button" data-testid="breadcrumb-ellipsis" aria-haspopup="menu" aria-expanded={open}
          aria-label={`Show hidden path levels. Full path: ${crumb.title}`} onClick={() => setOpen((o) => !o)}
          className="text-gray-500 hover:text-gray-300 text-xs font-mono px-1 rounded">…</button>
      </HoverTip>
      {open && (
        <span role="menu" className="absolute left-0 top-full mt-1 min-w-[10rem] rounded-lg border border-white/10 bg-[#0d1117] shadow-2xl z-50 py-1 flex flex-col">
          {crumb.hidden.map((h, i) => (
            <button key={`${h.to}-${i}`} type="button" role="menuitem" onClick={() => { setOpen(false); navigate(h.to) }}
              className="text-left px-3 py-1.5 text-xs font-mono text-gray-400 hover:bg-white/5 hover:text-gray-200 whitespace-nowrap">{h.label}</button>
          ))}
        </span>
      )}
    </span>
  )
}

// The path from the area (or workspace, or Account) to the page: [{label, to}], built by shell.js breadcrumbs().
// One line always: the middle levels collapse into '…' and each label truncates with an ellipsis (full text in its title).
export default function Breadcrumbs({ items }) {
  const navigate = useNavigate()
  const crumbs = collapseCrumbs(items || [])
  const here = useLocation().pathname
  const why = pageWhy(here)
  return (
    <nav aria-label={`Breadcrumb: ${crumbPath(items || [])}`} data-testid="breadcrumbs" className="flex items-center gap-1.5 min-w-0 whitespace-nowrap">
      {crumbs.map((c, i) => (
        <span key={`${c.to || 'more'}-${i}`} className={`flex items-center gap-1.5 ${i === crumbs.length - 1 ? 'min-w-0 shrink' : 'min-w-0 shrink-[2]'}`}>
          {i > 0 && <span className="text-gray-700 shrink-0" aria-hidden="true">/</span>}
          {c.ellipsis
            ? <Ellipsis crumb={c} navigate={navigate} />
            : i === crumbs.length - 1
              ? <span aria-current="page" title={c.label} className="text-gray-300 text-xs font-mono font-bold truncate max-w-[16rem]">{c.label}</span>
              : !c.to ? <span title={c.label} className="text-gray-600 text-xs font-mono truncate max-w-[10rem]">{c.label}</span>
              : <button type="button" onClick={() => navigate(c.to)} title={crumbKind(c, here) ? `${crumbKind(c, here).kind}: ${c.label}. ${crumbKind(c, here).tip}` : c.label}
                  className="text-gray-600 hover:text-gray-300 text-xs font-mono truncate max-w-[10rem]">{c.label}</button>}
        </span>
      ))}
      {why ? (
        <InfoTip label="Why this page matters" testid="page-why" className="shrink-0">
          <div><span className="text-gray-400">Why it matters:</span> {why.why}</div>
          <div className="mt-1"><span className="text-gray-400">Open it:</span> {why.when}</div>
        </InfoTip>
      ) : null}
    </nav>
  )
}
