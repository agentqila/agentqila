import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ALL_DEPARTMENTS, departmentOptions, departmentOf, workspacesIn } from '../ds/departmentScope'

// The workspace menu in the top bar (spec 7.5): the current workspace; my workspaces with my role (searchable above
// 8); "Manage workspaces" for org admins. Choosing one calls onSelect(id). When the workspaces carry their stored
// department (shared mode), a department dropdown comes first (Organization > Department > Workspace); otherwise
// (no department known) nothing extra appears; a local install with a single department does not show the step either.
export default function WorkspaceSwitcher({ current, workspaces, onSelect, canManage, canCreate = false, local = false }) {
  const [open, setOpen] = useState(false)
  const [q, setQ] = useState('')
  const [dept, setDept] = useState(ALL_DEPARTMENTS)
  const box = useRef(null)
  const list = Array.isArray(workspaces) ? workspaces : []
  const cur = list.find(w => w.id === (current && current.id ? current.id : current))
  const name = (current && current.name) || (cur && cur.name) || (current && current.id) || current || 'Workspace'

  useEffect(() => {
    if (!open) return undefined
    const away = e => { if (box.current && !box.current.contains(e.target)) setOpen(false) }
    const esc = e => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', away)
    window.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', away); window.removeEventListener('keydown', esc) }
  }, [open])

  const curId = (current && current.id) || current
  const departments = departmentOptions(list)
  const inDept = workspacesIn(list, dept)
  const showDept = departments.length > (local ? 1 : 0)
  const shown = q ? inDept.filter(w => `${w.name} ${w.id}`.toLowerCase().includes(q.toLowerCase())) : inDept
  return (
    <div className="relative" ref={box}>
      <button type="button" data-testid="workspace-switcher" aria-haspopup="menu" aria-expanded={open}
        onClick={() => { setOpen(o => !o); setQ(''); setDept(departmentOf(list, curId)) }}
        className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-white/5 border border-white/10 hover:border-white/20 text-xs font-mono text-gray-200 max-w-[14rem]">
        <span className="truncate">{name}</span>
        <span className="text-gray-500">▾</span>
      </button>
      {open && (
        <div role="menu" data-testid="workspace-menu"
          className="absolute left-0 mt-1 w-72 rounded-lg border border-white/10 bg-[#0d1117] shadow-2xl z-50 py-1">
          {showDept && (  // a local install has one department by default: no step to choose it
            <div className="px-2 pb-1">
              <label className="block cc-text-label text-gray-500 font-mono mb-0.5" htmlFor="ws-switch-department">Department</label>
              <select id="ws-switch-department" data-testid="switch-department" value={dept} onChange={e => setDept(e.target.value)}
                className="w-full bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 focus:outline-none">
                <option value={ALL_DEPARTMENTS}>All departments ({list.length})</option>
                {departments.map(d => <option key={d.id} value={d.id}>{d.name} ({d.count})</option>)}
              </select>
            </div>
          )}
          {inDept.length > 8 && (
            <div className="px-2 pb-1">
              <input autoFocus aria-label="Search workspaces" placeholder="Search workspaces…" value={q}
                onChange={e => setQ(e.target.value)}
                className="w-full bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200 placeholder:text-gray-600 focus:outline-none" />
            </div>
          )}
          <div className="max-h-72 overflow-y-auto">
            {shown.length === 0 && <div className="px-3 py-2 text-xs text-gray-600">No workspace matches.</div>}
            {shown.map(w => (
              <button key={w.id} type="button" role="menuitem" data-testid={`switch-${w.id}`}
                onClick={() => { setOpen(false); if (w.id !== curId) onSelect(w.id) }}
                className={`w-full flex items-center gap-2 px-3 py-1.5 text-left text-xs hover:bg-white/5 ${w.id === curId ? 'text-cyan-300' : 'text-gray-300'}`}>
                <span className="w-3">{w.id === curId ? '✓' : ''}</span>
                <span className="flex-1 truncate">{w.name}{!showDept && w.department_name ? <span className="text-gray-500" data-testid={`switch-department-${w.id}`}> · {w.department_name}</span> : null}</span>
                {w.ws_role && <span className="text-[10px] font-mono text-gray-500">{w.ws_role}</span>}
              </button>
            ))}
          </div>
          {canManage && (
            <>
              <div className="my-1 border-t border-white/5" />
              {canCreate && (
                <Link to="/account/workspaces?new=1" role="menuitem" onClick={() => setOpen(false)} data-testid="new-workspace"
                  className="block px-3 py-1.5 pl-8 text-xs text-cyan-300 hover:bg-white/5">New workspace</Link>
              )}
              <Link to="/account/workspaces" role="menuitem" onClick={() => setOpen(false)} data-testid="manage-workspaces"
                className="block px-3 py-1.5 pl-8 text-xs text-gray-400 hover:bg-white/5 hover:text-gray-200">Manage workspaces</Link>
            </>
          )}
        </div>
      )}
    </div>
  )
}
