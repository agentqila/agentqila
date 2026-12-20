import { useState } from 'react'
import EmptyState from '../../../components/ds/EmptyState'
import { BTN, Badge, Verdict } from './fields'
import { send } from './modelsApi'
import { connectionRow, testWords } from '../../../ds/modelConnections'

/** The stored connections, each with its Test button and a words-only verdict. */
export function ConnectionsTable({ rows, results, busyId, canWrite, onTest, onRemove }) {
  if (!rows.length) return <EmptyState title="No model connection yet" body="Add one with the guided setup below. Until you do, every role keeps following the settings that already exist." testid="connections-empty" />
  return (
    <ul className="space-y-2" data-testid="connections-list">
      {rows.map(r => (
        <li key={r.id} className="glass-card p-3 space-y-1" data-testid={`connection-${r.id}`}>
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <h3 className="text-sm font-bold text-white flex items-center gap-2 flex-wrap">{r.name} <Badge>{r.provider}</Badge> <Badge tone={r.dataClass === 'third party' ? 'warn' : 'ok'}>{r.dataClass}</Badge>{r.enabled ? null : <Badge>Off</Badge>}</h3>
            <span className="flex items-center gap-2">
              <button type="button" className={BTN} disabled={busyId === r.id} onClick={() => onTest(r.id)} data-testid={`connection-test-${r.id}`} aria-label={`Test ${r.name}`}>{busyId === r.id ? 'Testing...' : 'Test'}</button>
              {canWrite ? <button type="button" className={BTN} disabled={busyId === r.id} onClick={() => onRemove(r.id)} data-testid={`connection-remove-${r.id}`} aria-label={`Remove ${r.name}`}>Remove</button> : null}
            </span>
          </div>
          <p className="text-xs text-gray-400">Credential: <span className="font-mono">{r.credential}</span>. Models: {r.models || 'none listed'}. {r.lastTest}.</p>
          {results[r.id] ? <Verdict tone={testWords(results[r.id]).tone} testid={`connection-result-${r.id}`}>{testWords(results[r.id]).text}</Verdict> : null}
        </li>
      ))}
    </ul>
  )
}

/** Connections of this workspace. */
export default function ConnectionsList({ schema, connections, canWrite, onChanged, initialResults = {} }) {
  const [results, setResults] = useState(initialResults)
  const [busyId, setBusyId] = useState('')
  const stored = (connections && connections.connections) || []
  const rows = stored.map(c => connectionRow(c, schema))
  const test = async (id) => {
    const c = stored.find(x => x.connection_id === id)
    setBusyId(id)
    const r = await send('POST', `/api/models/connections/${encodeURIComponent(id)}/test`, { model: (c && c.models && c.models[0]) || '' })
    setBusyId('')
    setResults({ ...results, [id]: r.ok ? r.data.result : { ok: false, message: (r.data && r.data.message) || 'The test could not run.' } })
    if (r.ok && onChanged) onChanged()
  }
  const remove = async (id) => { setBusyId(id); await send('DELETE', `/api/models/connections/${encodeURIComponent(id)}`, {}); setBusyId(''); if (onChanged) onChanged() }
  return (
    <section className="space-y-2" aria-label="Model connections" data-testid="model-connections-list">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Model connections</h2>
      <ConnectionsTable rows={rows} results={results} busyId={busyId} canWrite={canWrite} onTest={test} onRemove={remove} />
    </section>
  )
}
