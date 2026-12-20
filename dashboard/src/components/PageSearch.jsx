import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { apiFetch, unlessScopeChanged } from '../api'
import { parseWsPath, searchPages } from '../shell'
import { useStore } from '../store'
import { adminModeOf } from '../ds/navLayout'
import DialogLayer from './ds/DialogLayer'

// Ctrl+K (or Cmd+K) toggles the search; Escape closes it.
export function useSearchHotkey(setSearchOpen) {
  useEffect(() => {
    const handler = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault()
        setSearchOpen(prev => !prev)
      }
      if (e.key === 'Escape') setSearchOpen(false)
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [])
}

// The page, catalog-node and span search (shared by the R1 header and the workspace top bar).
export default function PageSearch({ setSearchOpen }) {
  const user = useStore(s => s.user)
  const catalogNodes = useStore(s => s.catalogNodes)
  const ctx = useStore(s => s.catalogContext)
  const navigate = useNavigate()
  // Inside a workspace a catalog node opens in that workspace's explorer.
  const inWs = parseWsPath(useLocation().pathname)
  const ws = inWs ? inWs.ws : null
  const [searchQuery, setSearchQuery] = useState('')
  const [searchResults, setSearchResults] = useState([])
  const [selectedIdx, setSelectedIdx] = useState(0)
  return (
    <DialogLayer onClose={() => { setSearchOpen(false); setSearchQuery(''); setSearchResults([]) }}>
    <div className="fixed inset-0 z-50 flex items-start justify-center pt-[15vh]" aria-modal="true" role="dialog" aria-label="Search" onClick={() => { setSearchOpen(false); setSearchQuery(''); setSearchResults([]) }}>
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" />
      <div className="relative w-full max-w-lg bg-[#0d1117] border border-white/10 rounded-xl shadow-2xl overflow-hidden"
        onClick={e => e.stopPropagation()}>
        <button onClick={() => { setSearchOpen(false); setSearchQuery(''); setSearchResults([]) }}
          className="absolute top-3 right-3 text-gray-600 hover:text-gray-300 transition-colors p-1"
          aria-label="Close search">&#10005;</button>
        <input autoFocus placeholder="Search pages, catalogs, namespaces, spans..."
          value={searchQuery}
          onChange={e => {
            const q = e.target.value
            setSearchQuery(q)
            setSelectedIdx(0)
            if (q.length < 1) { setSearchResults([]); return }
            const pageResults = searchPages(q, { isAdmin: user?.role === 'admin', nodes: catalogNodes, ws, adminMode: adminModeOf(ctx) })
            // Search spans from API
            apiFetch(`/api/spans?limit=50`).then(r => r.ok ? r.json() : []).then(spans => {
              const ql = q.toLowerCase()
              const spanResults = spans
                .filter(s => (s.agent_id || '').toLowerCase().includes(ql) || (s.span_id || '').toLowerCase().includes(ql))
                .slice(0, 8)
                .map(s => ({
                  type: 'span',
                  label: `${s.agent_id} — ${s.call_count} calls, ${s.savings_pct}% saved`,
                  path: `/agent-run?span=${s.span_id}`,
                  icon: s.end_time ? 'OK' : 'LV',
                  sub: s.span_id.slice(0, 8),
                }))
              setSearchResults([...pageResults, ...spanResults])
            }).catch(unlessScopeChanged(() => setSearchResults(pageResults)))
          }}
          onKeyDown={e => {
            if (e.key === 'ArrowDown') { e.preventDefault(); setSelectedIdx(i => Math.min(i + 1, searchResults.length - 1)) }
            if (e.key === 'ArrowUp') { e.preventDefault(); setSelectedIdx(i => Math.max(i - 1, 0)) }
            if (e.key === 'Enter' && searchResults[selectedIdx]) {
              navigate(searchResults[selectedIdx].path)
              setSearchOpen(false); setSearchQuery(''); setSearchResults([])
            }
          }}
          className="w-full px-5 py-4 bg-transparent text-gray-200 text-sm font-mono placeholder:text-gray-600 focus:outline-none" />
        {searchResults.length > 0 ? (
          <div className="border-t border-white/5 max-h-72 overflow-y-auto">
            {searchResults.map((r, i) => (
              <div key={i}
                className={`flex items-center gap-3 px-5 py-2.5 cursor-pointer transition-colors ${i === selectedIdx ? 'bg-cyan-500/10' : 'hover:bg-white/3'}`}
                onClick={() => { navigate(r.path); setSearchOpen(false); setSearchQuery(''); setSearchResults([]) }}
                onMouseEnter={() => setSelectedIdx(i)}>
                <span className={`w-6 h-6 rounded flex items-center justify-center text-[9px] font-bold font-mono ${r.type === 'span' ? 'bg-cyan-500/10 text-cyan-400' : 'bg-white/5 text-gray-400'}`}>
                  {r.icon}
                </span>
                <div className="flex-1 min-w-0">
                  <div className="text-[13px] text-gray-300 truncate">{r.label}</div>
                  {r.sub && <div className="text-[10px] text-gray-600 font-mono">{r.sub}</div>}
                </div>
                <span className="badge badge-neutral text-[9px]">{r.type}</span>
              </div>
            ))}
          </div>
        ) : searchQuery.length > 0 ? (
          <div className="border-t border-white/5 px-5 py-4 text-center">
            <div className="text-gray-600 text-xs font-mono">No results for "{searchQuery}"</div>
          </div>
        ) : (
          <div className="border-t border-white/5 px-5 py-3 text-[11px] text-gray-600 font-mono">
            <span className="text-gray-500">Tip:</span> Search agent names, span IDs, or page names. Arrow keys to navigate, Enter to select.
          </div>
        )}
      </div>
    </div>
    </DialogLayer>
  )
}
