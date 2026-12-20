import React, { useEffect, useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import { apiFetch, isScopeChange } from '../../api'
import { monitorChoice, monitorLanding, monitorPage, offersSwitcher } from '../../ds/viewLevel'
import { LevelNav } from './ViewLevelSwitcher'

/* The Control tower at every level it is rolled up at (/api/monitor/org, /departments/{id}, /workspaces/{id}): the same
   breadcrumb as the other data pages, but each level is its own page, so a choice navigates instead of changing a header.
   An org admin lands on the organization and drills to a department or workspace; a department admin lands on their
   department and sees only its workspaces; a workspace admin lands on their workspace. `at` is the page being shown:
   `{level, id}`. The roll-up routes decide what each person may read (403 `level_not_allowed` with X-CC-Level, the older
   404 / monitor_scope answers without it); this only offers what the server says they hold. `initial` seeds a render test. */
export default function ControlTowerLevels({ at, initial }) {
  const [options, setOptions] = useState((initial && initial.options) || null)
  const navigate = useNavigate()
  useEffect(() => {
    if (initial) return undefined
    let live = true
    apiFetch('/api/me/view-scopes?page=control-tower', { keepSession: true })
      .then(r => (r.ok ? r.json() : null)).then(o => { if (live) setOptions(o) }, e => { if (!isScopeChange(e)) setOptions(null) })
    return () => { live = false }
  }, [])  // eslint-disable-line react-hooks/exhaustive-deps
  if (!options) return null
  const landing = monitorLanding(options, at)
  if (landing) return <Navigate to={landing} replace />
  if (!offersSwitcher(options)) return null
  const dept = at.level === 'department' ? at.id
    : at.level === 'workspace' ? ((options.workspaces || []).find(w => w.id === at.id) || {}).department_id || '' : ''
  const go = (to) => { if (to) navigate(to) }
  return <LevelNav options={options} level={at.level} department={dept} workspace={at.level === 'workspace' ? at.id : ''}
    onChoose={(level, d) => go(monitorChoice(options, level, d))}
    onWorkspace={(id) => go(monitorPage('workspace', id))} />
}
