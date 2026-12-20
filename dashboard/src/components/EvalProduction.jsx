import { useState } from 'react'
import InfoTip from './ds/InfoTip'
import * as v from '../ds/evalView'
import Collapsible from './ds/Collapsible'
import { Note, Td, Th, useEvalGet } from './evalUi'

// `?clients=a,b` in the page URL is the client selection; the page owns the URL, this reads and writes only that one key.
function useClientsParam() {
  const [clients, setClients] = useState(() => (typeof window === 'undefined' ? [] : v.clientsFromSearch(window.location.search)))
  const set = next => {
    setClients(next)
    if (typeof window !== 'undefined') {
      const url = `${window.location.pathname}${v.clientsToSearch(window.location.search, next)}${window.location.hash}`
      window.history.replaceState(window.history.state, '', url)
    }
  }
  return [clients, set]
}

// Judged scores of production traces per client and agent, beside the cheap CBE estimate (labelled as an estimate).
// Props (all optional): `clients` + `onClientsChange` let the host page own the filter (the hub passes its ClientFilter
// chips through `filterSlot`); without them a text box keeps the selection in `?clients=`.
// Mount: Quality > Results, below the existing Evaluation page (docs/eval.md "Dashboard mount points").
export default function EvalProduction({ clients: given, onClientsChange, filterSlot = null, hours = 24 }) {
  const [own, setOwn] = useClientsParam()
  const clients = given || own
  const setClients = onClientsChange || setOwn
  const [draft, setDraft] = useState(clients.join(','))
  const data = useEvalGet(v.productionUrl({ clients, hours }))
  const rows = v.productionRows(data.status === 200 ? data.data : null)
  const cbe = v.cbeRows(data.status === 200 ? data.data : null)

  return (
    <Collapsible title="Judged quality of production traffic" summary="per client and agent, from a sample of stored traces" testid="eval-production" anchor="eval-production">
      {filterSlot || (
        <form className="flex flex-wrap items-center gap-2 text-xs text-gray-300" onSubmit={e => { e.preventDefault(); setClients(draft.split(',').map(t => t.trim()).filter(Boolean)) }}>
          <label>Clients (comma separated; (unknown) for none recorded)
            <input aria-label="Clients" value={draft} onChange={e => setDraft(e.target.value)} placeholder="all clients" className="ml-2 px-2 py-1 rounded bg-black/30 border border-cc-border" />
          </label>
          <button type="submit" className="px-2 py-1 rounded border border-cc-border">Apply</button>
        </form>
      )}
      {data.status === 503 && <Note testid="eval-production-note">{v.clientFilterNote(data.data) || data.error}</Note>}
      {data.status === 422 && <Note>That client filter was not accepted.</Note>}
      {data.status === 200 && (
        <>
          <Note testid="eval-production-partition">{v.partitionNote(data.data)}</Note>
          {rows.length > 0 && (
            <table className="w-full" data-testid="eval-production-table">
              <thead><tr><Th>Client</Th><Th>Agent</Th><Th>Metric</Th><Th>Mean</Th><Th>95% interval</Th><Th>Scored</Th><Th>Basis</Th></tr></thead>
              <tbody>{rows.map(r => (
                <tr key={r.key} className="border-t border-cc-border"><Td>{r.client}</Td><Td>{r.agent}</Td><Td>{r.metric}</Td><Td>{r.mean}</Td><Td>{r.ci}</Td><Td>{r.n}</Td><Td>{r.label}</Td></tr>
              ))}</tbody>
            </table>
          )}
          <Note testid="eval-production-cbe-note">{v.cbeNote(data.data)}</Note>
          {cbe.length > 0 && (
            <div data-testid="eval-production-cbe">
              <p className="text-[11px] font-mono text-gray-500">CBE estimates, per agent <InfoTip label="About CBE estimates">Cheap word-overlap estimates (CBE), per agent: not a check that answers are correct.</InfoTip></p>
              <table className="w-full">
                <thead><tr><Th>Agent</Th><Th>Mean</Th><Th>Scored</Th><Th>Basis</Th></tr></thead>
                <tbody>{cbe.map(r => <tr key={r.agent} className="border-t border-cc-border"><Td>{r.agent}</Td><Td>{r.mean}</Td><Td>{r.n}</Td><Td>{r.label}</Td></tr>)}</tbody>
              </table>
            </div>
          )}
        </>
      )}
    </Collapsible>
  )
}
