import { useState } from 'react'
import { useStore } from '../../store'
import { localWorkspacesOn } from '../../ds/workspaceMode'
import { wsApi } from '../../workspaceApi'
import useLoad from './useLoad'
import { EnumSelect } from './ChoiceInputs'

const BTN = 'px-2 py-1 rounded bg-white/5 text-gray-200 text-xs hover:bg-white/10 disabled:opacity-50 disabled:cursor-not-allowed'

/** Rows for a select: the options of the server's lists, never free text. */
export const profileRows = (profiles, mapped) => [{ value: '', label: 'Choose a client profile' },
  ...profiles.filter(p => !mapped.has(p)).map(p => ({ value: p, label: p }))]
export const workspaceRows = (workspaces) => workspaces.map(w => ({ value: w.id, label: w.name || w.id }))

/** Local install with workspaces: which client profile's traffic lands in which workspace (proxy attribution, L4). A
    token still wins; a profile with no mapping lands in the Default workspace. Workspace admins edit; others read. */
export function ProfileMappingView({ state, ws, canManage, onMap, onUnmap, busy = false, initialClient = '', initialWs = null }) {
  const [client, setClient] = useState(initialClient)
  const [target, setTarget] = useState(initialWs || ws)
  const mappings = state.mappings || []
  const mapped = new Set(mappings.map(m => m.client_profile))
  const name = id => (state.workspaces.find(w => w.id === id) || {}).name || id
  return (
    <section className="space-y-2" data-testid="profile-mapping">
      <h2 className="text-sm font-semibold text-gray-200">Client profiles in this install</h2>
      <p className="text-xs text-gray-400">A request without a token goes to the workspace its client profile is mapped to; any other goes to the Default workspace.</p>
      {mappings.length === 0 ? <p className="text-xs text-gray-500" data-testid="profile-mapping-empty">No client profile is mapped yet.</p> : (
        <ul className="text-xs text-gray-200 space-y-1">
          {mappings.map(m => (
            <li key={m.client_profile} className="flex items-center gap-3" data-testid={`mapping-${m.client_profile}`}>
              <span className="font-mono">{m.client_profile}</span><span className="text-gray-500">goes to</span><span>{name(m.workspace_id)}</span>
              {canManage && m.workspace_id === ws && <button type="button" className={BTN} disabled={busy} onClick={() => onUnmap(m.client_profile)}>Remove</button>}
            </li>))}
        </ul>)}
      {canManage && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <label htmlFor="map-client" className="text-gray-400">Client profile</label>
          <EnumSelect id="map-client" value={client} rows={profileRows(state.client_profiles || [], mapped)} onChange={setClient} testid="map-client" />
          <label htmlFor="map-ws" className="text-gray-400">goes to</label>
          <EnumSelect id="map-ws" value={target} rows={workspaceRows(state.workspaces)} onChange={setTarget} testid="map-ws" />
          <button type="button" className={BTN} disabled={busy || !client} onClick={() => onMap(client, target)} data-testid="map-save">Map</button>
        </div>)}
    </section>)
}

export default function ProfileMapping({ ws, canManage }) {
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  const [{ data }, reload] = useLoad(() => (local ? wsApi.attribution(ws) : Promise.resolve(null)), [ws, local])
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState(false)
  if (!local || !data) return null
  const run = (p, done) => { setBusy(true); p.then(() => { setMsg(done); reload() }).catch(e => setMsg(`Not saved: ${e.message || e}`)).finally(() => setBusy(false)) }
  return (
    <div className="space-y-2">
      <ProfileMappingView state={data} ws={ws} canManage={canManage} busy={busy}
        onMap={(c, w) => run(wsApi.mapProfile(w, c), `${c} now goes to ${w}`)}
        onUnmap={c => run(wsApi.unmapProfile(ws, c), `${c} is no longer mapped`)} />
      {msg && <p className="text-xs text-emerald-300" role="status" data-testid="mapping-status">{msg}</p>}
    </div>)
}
