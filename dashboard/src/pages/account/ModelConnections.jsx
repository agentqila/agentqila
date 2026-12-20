import { useCallback, useEffect, useState } from 'react'
import Alert from '../../components/ds/Alert'
import EmptyState from '../../components/ds/EmptyState'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { AccountGate, PageHeader } from './common'
import { BTN, Field, INPUT } from './models/fields'
import { loadAll, send } from './models/modelsApi'
import { RoleCards } from './models/RoleCards'
import ConnectionsList from './models/ConnectionsList'
import ModelSetup from './models/ModelSetup'
import ModelBind from './models/ModelBind'
import ModelSlm from './models/ModelSlm'
import { DEFAULT_TRAFFIC, costBody, roleCards } from '../../ds/modelConnections'

// Admin console > Connections > Model connections: one place for the models the product uses. The six ROLES show the model in
// force today (read from the settings that already decide), what it may be sent, what it costs and what happens when it fails; the guided
// setup adds a connection (a credential REFERENCE, never a secret) and Tests it; a role can be bound to a connection and model with a check
// that explains any refusal. Rust (cc-models, via /api/models/*) decides every answer; this page renders them. Stored bindings are recorded and
// not yet followed by the judges, the proxy or the compressor, and the page says so.

/** The traffic the cost estimates assume (the admin's numbers, labelled as an assumption). */
export function TrafficForm({ traffic, setTraffic, onUpdate, busy }) {
  return (
    <form className="flex items-end gap-3 flex-wrap" onSubmit={e => { e.preventDefault(); onUpdate() }} data-testid="traffic-form" aria-label="Traffic assumed for the cost lines">
      {[['requests_per_day', 'Requests a day'], ['avg_in_tokens', 'Tokens in per request'], ['avg_out_tokens', 'Tokens out per request']].map(([k, l]) => (
        <div key={k} className="w-36"><Field id={`traffic-${k}`} label={l}><input id={`traffic-${k}`} inputMode="numeric" className={INPUT} value={traffic[k]} onChange={e => setTraffic({ ...traffic, [k]: e.target.value })} data-testid={`traffic-${k}`} /></Field></div>
      ))}
      <button type="submit" className={BTN} disabled={busy} data-testid="traffic-update">Update the cost lines</button>
      <span className="cc-text-label text-gray-500">An assumption you set, not measured traffic. Worked out from each model's price; no model is called.</span>
    </form>
  )
}

/** The page body from plain props (the tests render each state). */
export function ModelConnectionsView({ data, err, explains, costs, traffic, setTraffic, onUpdateCosts, costBusy, onRetry, bindRole, onBind, reload, initial = {} }) {
  const canWrite = !!(data && data.schema && data.schema.can_write)
  return (
    <div className="space-y-5" data-testid="account-models">
      <PageHeader title="Model connections" />
      <p className="text-xs text-gray-400">The models AgentQila uses, and for which job. A <strong>model role</strong> is one job (the agent's own traffic, judging, compressing, classifying, routing, embedding); a <strong>model connection</strong> is one place a model can be reached.</p>
      {err ? <Alert tone="error" title="Could not load model connections" testid="models-error" action={<button type="button" className={BTN} onClick={onRetry} data-testid="models-retry">Retry</button>}>{err}</Alert> : null}
      {!data && !err ? <div data-testid="models-loading" aria-busy="true"><LoadingSkeleton rows={6} /></div> : null}
      {data ? (
        <>
          {data.schema.enforcement_note ? <Alert tone="info" testid="models-enforcement">{data.schema.enforcement_note}</Alert> : null}
          {(data.schema.roles || []).length ? (
            <>
              <TrafficForm traffic={traffic} setTraffic={setTraffic} onUpdate={onUpdateCosts} busy={costBusy} />
              <RoleCards cards={roleCards(data.schema, data.bindings, explains, costs)} onBind={canWrite ? onBind : null} />
            </>
          ) : <EmptyState title="No roles to show" body="The server returned no model roles." testid="models-empty" />}
          <ConnectionsList schema={data.schema} connections={data.connections} canWrite={canWrite} onChanged={reload} initialResults={initial.results} />
          <ModelSetup schema={data.schema} canWrite={canWrite} onSaved={reload} initial={initial.setup} />
          <ModelBind key={bindRole || 'none'} schema={data.schema} connections={data.connections} bindings={data.bindings.bindings || []} canWrite={canWrite} role={bindRole} onChanged={reload} initial={initial.bind} />
          <ModelSlm connections={data.connections} initial={initial.slm} />
        </>
      ) : null}
    </div>
  )
}

export default function AccountModelConnections() {
  const [data, setData] = useState(null)
  const [err, setErr] = useState('')
  const [explains, setExplains] = useState({})
  const [costs, setCosts] = useState({})
  const [traffic, setTraffic] = useState(DEFAULT_TRAFFIC)
  const [costBusy, setCostBusy] = useState(false)
  const [bindRole, setBindRole] = useState('')

  const estimate = useCallback(async (d, t) => {
    if (!d) return
    setCostBusy(true)
    const out = {}
    await Promise.all(((d.bindings && d.bindings.in_force) || []).filter(b => b.model).map(async b => {
      const conn = ((d.bindings.in_force_connections) || []).find(c => c.connection_id === b.connection_id)
      const r = await send('POST', '/api/models/cost-estimate', costBody(b, conn, t))
      if (r.ok) out[b.role] = r.data
    }))
    setCosts(out)
    setCostBusy(false)
  }, [])

  const load = useCallback(async () => {
    const r = await loadAll()
    if (r.error) { setErr(r.error); return }
    setErr(''); setData(r)
    const roles = (r.schema.roles || []).map(x => x.id)
    const answers = await Promise.all(roles.map(id => send('GET', `/api/models/roles/${encodeURIComponent(id)}/explain`)))
    setExplains(Object.fromEntries(roles.map((id, i) => [id, answers[i].ok ? answers[i].data : null])))
    estimate(r, traffic)
  }, [estimate, traffic])
  useEffect(() => { load() }, []) // eslint-disable-line react-hooks/exhaustive-deps

  const onBind = (role) => { setBindRole(role); try { document.getElementById('bind-role') && document.getElementById('bind-role').scrollIntoView({ block: 'center' }) } catch { /* no scrolling is fine */ } }
  return (
    <AccountGate>
      <ModelConnectionsView data={data} err={err} explains={explains} costs={costs} traffic={traffic} setTraffic={setTraffic} costBusy={costBusy} onUpdateCosts={() => estimate(data, traffic)}
        onRetry={() => { setErr(''); load() }} bindRole={bindRole} onBind={onBind} reload={load} />
    </AccountGate>
  )
}
