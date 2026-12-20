import { useState } from 'react'
import { Link } from 'react-router-dom'
import * as v from '../ds/evalView'
import Collapsible from './ds/Collapsible'
import { DisabledAction, MANAGE_REASON, useIsAdmin } from './ds/Wf'
import { FromTracesDialog, GenerateDialog } from './EvalDatasetDialogs'
import { ExportTracesDialog, ImportRunDialog } from './EvalInterop'
import { importFormatChoices } from '../ds/evalInterop'
import { Note, Td, Th, postJson, useEvalGet } from './evalUi'
import { useWsTo } from './ds/useHubBase'

// Eval datasets: the versions of each named dataset, and an import of another tool's rows (DeepEval, Ragas, LangSmith,
// OpenAI evals) or a JSONL. A dataset version is derived from its content: a changed set is a new version of the same name.
// Mount: Quality > Datasets tab body, below the existing Datasets page (see docs/eval.md "Dashboard mount points").
export default function EvalDatasets() {
  const list = useEvalGet('/api/eval/datasets')
  const [name, setName] = useState('')
  const [format, setFormat] = useState('auto')
  const [text, setText] = useState('')
  const [msg, setMsg] = useState({ text: '', ok: true })
  const groups = v.datasetGroups(list.data && list.data.datasets)
  const admin = useIsAdmin()
  const [dialog, setDialog] = useState('')
  const ws = useWsTo()
  const drafts = useEvalGet('/api/eval/review/queue?mode=golden&limit=1')
  const options = useEvalGet('/api/eval/review/options')
  const importFormats = importFormatChoices(options.data)
  const waiting = drafts.data && drafts.data.progress ? drafts.data.progress.draft : 0

  const submit = async e => {
    e.preventDefault()
    const req = v.importBody(name, text, format)
    if (req.error) return setMsg({ text: req.error, ok: false })
    const r = await postJson('/api/eval/datasets/import', req.body)
    if (r.ok) {
      setMsg({ text: `Imported ${r.data.items} item(s) as ${r.data.name} ${r.data.version} in ${r.data.namespace_id === 'ns_unassigned' ? 'Unassigned' : r.data.namespace_id}.`, ok: true })
      list.reload()
    } else setMsg({ text: r.data.message || r.data.error || 'The import was refused.', ok: false })
  }

  return (
    <Collapsible title="Eval datasets" summary="golden sets for scoring your own agent or RAG system" testid="eval-datasets" anchor="eval-datasets">
      <div className="flex items-center gap-2 flex-wrap" data-testid="eval-dataset-actions">
        {admin ? (
          <>
            <button type="button" className="px-3 py-1 rounded border border-cyan-400 text-cyan-200 text-xs" onClick={() => setDialog('traces')} data-testid="open-from-traces">Create dataset from traces</button>
            <button type="button" className="px-3 py-1 rounded border border-cyan-400 text-cyan-200 text-xs" onClick={() => setDialog('generate')} data-testid="open-generate">Generate cases</button>
            <button type="button" className="px-3 py-1 rounded border border-cyan-400 text-cyan-200 text-xs" onClick={() => setDialog('export')} data-testid="open-export-traces">Export runs for DeepEval / Confident AI</button>
          </>
        ) : <DisabledAction label="Create dataset from traces" reason={MANAGE_REASON} />}
        <button type="button" className="px-3 py-1 rounded border border-cyan-400 text-cyan-200 text-xs" onClick={() => setDialog('import-run')} data-testid="open-import-run">Import DeepEval run</button>
        {waiting > 0 ? <Link to={ws('/offline-eval/review')} className="text-xs font-mono text-amber-300 hover:underline" data-testid="drafts-waiting">{waiting} draft item{waiting === 1 ? '' : 's'} waiting for review →</Link> : null}
      </div>
      {dialog === 'traces' && <FromTracesDialog onClose={() => setDialog('')} onDone={() => { list.reload(); drafts.reload() }} />}
      {dialog === 'export' && <ExportTracesDialog onClose={() => setDialog('')} options={options.data || undefined} />}
      {dialog === 'import-run' && <ImportRunDialog onClose={() => setDialog('')} />}
      {dialog === 'generate' && <GenerateDialog onClose={() => setDialog('')} onDone={() => { list.reload(); drafts.reload() }} />}
      {list.error && <Note testid="eval-datasets-error">{list.error}</Note>}
      {!list.loading && !list.error && groups.length === 0 && <Note>No eval datasets yet. Import one below.</Note>}
      {groups.length > 0 && (
        <table className="w-full" data-testid="eval-datasets-table">
          <thead><tr><Th>Name</Th><Th>Namespace</Th><Th>Version</Th><Th>Items</Th><Th>Set hash</Th><Th>Source</Th></tr></thead>
          <tbody>
            {groups.flatMap(g => g.versions.map(d => (
              <tr key={`${g.name}|${d.version}`} className="border-t border-cc-border">
                <Td>{d.version === g.latest.version ? <strong>{g.name}</strong> : g.name}</Td>
                <Td>{!d.namespace_id || d.namespace_id === 'ns_unassigned' ? 'Unassigned' : d.namespace_id}</Td>
                <Td>{d.version}{d.version === g.latest.version ? ' (latest)' : ''}</Td>
                <Td>{d.items}</Td><Td title={d.set_hash}>{v.shortHash(d.set_hash)}</Td><Td>{d.source || '—'}</Td>
              </tr>
            )))}
          </tbody>
        </table>
      )}
      <form onSubmit={submit} className="space-y-2 text-xs text-gray-300" data-testid="eval-import-form">
        <Note>Imports belong to the selected catalog namespace. Choose a namespace in the catalog selector; imports at workspace level remain Unassigned.</Note>
        <div className="flex flex-wrap gap-2">
          <input aria-label="Dataset name" value={name} onChange={e => setName(e.target.value)} placeholder="name"
            className="px-2 py-1 rounded bg-black/30 border border-cc-border" />
          <select aria-label="Format" value={format} onChange={e => setFormat(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border">
            {importFormats.map(f => <option key={f.id} value={f.id}>{f.id}</option>)}
          </select>
        </div>
        <textarea aria-label="Rows" value={text} onChange={e => setText(e.target.value)} rows={5} placeholder="A JSON array of rows, or one JSON object per line"
          className="w-full px-2 py-1 rounded bg-black/30 border border-cc-border font-mono" />
        <div className="flex items-center gap-3">
          <button type="submit" className="px-3 py-1 rounded border border-cyan-400 text-cyan-200">Import</button>
          <span role="status" className={msg.ok ? 'text-gray-400' : 'text-red-400'}>{msg.text}</span>
        </div>
      </form>
    </Collapsible>
  )
}
