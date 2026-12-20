import React, { useEffect, useRef, useState } from 'react'
import { apiFetch, scope, isScopeChange } from '../../api'
import { useStore } from '../../store'
import { LevelNote, ViewAsMenu } from './ViewAs'
import { canViewAs } from '../../ds/viewAs'
import { crumbs, levelName, loadLevel, meUnavailable, offersSwitcher, onPage, reconcile, rollupLabel, saveLevel } from '../../ds/viewLevel'

/* The breadcrumb of levels, shared by both switchers: Organization > Department > Workspace as buttons limited to the
   levels this person holds, `aria-current` on the active one, arrow keys move between them, a visible focus ring. A
   department select appears when they hold several departments, a workspace select (`workspaces`) when asked. The roll-up is
   named under it ("Department: Finance, 4 workspaces"). Colours come from the dashboard's own light and dark tokens. */
export function LevelNav({ options, level, department = '', onChoose, workspace = '', onWorkspace, note = '', partial = false }) {
  const buttons = useRef([])
  const orgName = useStore(s => s.catalogContext && s.catalogContext.org_name)  // the organization's own name labels its level
  const segs = crumbs(options, level, orgName)
  const depts = options.departments || []
  const onKey = (e, i) => {
    const d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0
    if (!d) return
    const next = buttons.current[(i + d + segs.length) % segs.length]
    if (next) { e.preventDefault(); next.focus() }
  }
  const inDept = (options.workspaces || []).filter(w => !department || w.department_id === department)
  return (
    <nav aria-label="View level" data-testid="view-level" className="flex flex-wrap items-center gap-x-3 gap-y-1">
      <ol className="flex items-center gap-1 text-xs font-mono">
        {segs.map((c, i) => (
          <li key={c.level} className="flex items-center gap-1">
            {i > 0 && <span aria-hidden="true" className="text-gray-600">›</span>}
            <button type="button" ref={el => { buttons.current[i] = el }} data-testid={`view-level-${c.level}`}
              aria-current={c.current ? 'true' : undefined} onKeyDown={e => onKey(e, i)}
              onClick={() => { if (!c.current) onChoose(c.level, c.level === 'department' && depts.length === 1 ? depts[0].id : '') }}
              className={`px-2 py-1 rounded-lg border focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400 ${c.current ? 'border-cyan-400/40 bg-cyan-400/10 text-cyan-300' : 'border-white/10 bg-white/5 text-gray-300 hover:border-white/20'}`}>
              {c.label}
            </button>
          </li>
        ))}
      </ol>
      {meUnavailable(options) && segs.length > 0 && (
        <span className="flex items-center gap-1">
          <span aria-hidden="true" className="text-gray-600">›</span>
          <button type="button" disabled aria-disabled="true" data-testid="view-level-user-unavailable" title={meUnavailable(options)}
            className="px-2 py-1 rounded-lg border border-white/10 bg-white/5 text-gray-500 cursor-not-allowed text-xs font-mono">{levelName('user')}</button>
          <span className="sr-only">{meUnavailable(options)}</span>
        </span>
      )}
      {level === 'department' && depts.length > 1 && (
        <label className="flex items-center gap-1 text-xs font-mono text-gray-400">
          <span>Department</span>
          <select data-testid="view-level-department" value={department} onChange={e => onChoose('department', e.target.value)}
            className="bg-white/5 border border-white/10 rounded px-2 py-1 text-gray-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
            <option value="">All of mine ({depts.length})</option>
            {depts.map(d => <option key={d.id} value={d.id}>{d.name}</option>)}
          </select>
        </label>
      )}
      {level === 'workspace' && onWorkspace && inDept.length > 1 && (
        <label className="flex items-center gap-1 text-xs font-mono text-gray-400">
          <span>Workspace</span>
          <select data-testid="view-level-workspace" value={workspace} onChange={e => onWorkspace(e.target.value)}
            className="bg-white/5 border border-white/10 rounded px-2 py-1 text-gray-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
            {inDept.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </label>
      )}
      <span className="text-xs font-mono text-gray-400" data-testid="view-level-label">{rollupLabel(options, level, department, orgName)}</span>
      {note && <span role="status" className="text-xs text-amber-300" data-testid="view-level-note">{note}</span>}
      {partial && level !== 'workspace' && level !== 'user' && (
        <span className="text-xs text-gray-500" data-testid="view-level-partial">Panels that are not rolled up yet still show the workspace you are in.</span>
      )}
    </nav>
  )
}

/* The level a data page is looked at from (Overview, Runs, Costs, Safety, Quality): GET /api/me/view-scopes (the Rust matrix)
   says which levels this person holds here. Choosing one aborts what is in flight and bumps the scope epoch exactly as a
   catalog scope change does (scopeState.js), sends X-CC-Level / X-CC-Department on the routes that honour them, and is
   remembered per page (cc_view_level, best effort). The server re-checks every request: a refused remembered level falls
   back to one the person holds, with a note. Nothing is drawn when the server offers one level (a single user, a plain
   member, a page it does not roll up), so those pages and their requests are exactly what they were. `initial` seeds
   {options, level, department, note, state} for a server render (effects do not run there). */
export default function ViewLevelSwitcher({ page, initial }) {
  const [options, setOptions] = useState((initial && initial.options) || null)
  const [state, setState] = useState((initial && initial.state) || 'loading')  // loading | ready | error
  const [note, setNote] = useState((initial && initial.note) || '')
  useStore(s => s.scopeEpoch)  // re-render on a scope or level change
  const ctx = useStore(s => s.catalogContext)
  const level = (initial && initial.level !== undefined) ? initial.level : scope.level
  const department = (initial && initial.department !== undefined) ? initial.department : scope.department

  useEffect(() => {
    if (initial) return undefined
    let live = true
    scope.setLevelGate(() => onPage(page, window.location.pathname))
    ;(async () => {
      try {
        const res = await apiFetch(`/api/me/view-scopes?page=${encodeURIComponent(page)}`, { keepSession: true })
        if (!res.ok) throw new Error(`view levels: ${res.status}`)
        const o = await res.json()
        if (!live) return
        scope.setLeveledRoutes(o.leveled_routes)
        setOptions(o)
        const r = reconcile(o, loadLevel(page), scope.workspace || 'ws_default')
        setNote(r.note)
        setState('ready')
        scope.changeLevel(r.level, r.department)
      } catch (e) {
        if (!live || isScopeChange(e)) return
        setState('error')
      }
    })()
    return () => { live = false }
  }, [page])  // eslint-disable-line react-hooks/exhaustive-deps

  // A request the server refused for the level (a stale remembered choice, a revoked delegation): fall back, say so.
  useEffect(() => {
    if (initial) return undefined
    const onRefused = () => {
      if (!options) return
      const r = reconcile(options, null, scope.workspace || 'ws_default')
      setNote(`You cannot view this level; showing ${levelName(r.level || 'workspace')}.`)
      saveLevel(page, r.level, r.department)
      scope.changeLevel(r.level, r.department)
    }
    window.addEventListener('cc-level-refused', onRefused)
    return () => window.removeEventListener('cc-level-refused', onRefused)
  }, [page, options])  // eslint-disable-line react-hooks/exhaustive-deps

  if (state === 'error') {
    return <div role="status" className="text-xs text-gray-400" data-testid="view-level-error">Could not read the levels you may view here; showing the workspace.</div>
  }
  const mayPreview = canViewAs(ctx).ok  // an org admin on a shared install: the "View as" chooser sits beside the levels
  if (!offersSwitcher(options)) {
    // No switcher: say why in one line (a single-user install, a plain member), and keep the preview reachable for an org admin.
    if (state === 'loading' && !(initial && initial.state)) return null
    return (
      <div className="flex flex-wrap items-center gap-3" data-testid="view-level-hidden">
        <LevelNote options={options} state={state} ctx={ctx} />
        {mayPreview ? <ViewAsMenu options={options} ctx={ctx} /> : null}
      </div>
    )
  }
  const choose = (lv, dept = '') => {
    saveLevel(page, lv, dept)
    setNote('')
    scope.changeLevel(lv, dept)
  }
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
      <LevelNav options={options} level={level} department={department} onChoose={choose} note={note} partial />
      {mayPreview ? <ViewAsMenu options={options} ctx={ctx} /> : null}
    </div>
  )
}
