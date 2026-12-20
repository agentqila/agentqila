import { useState, useEffect, useCallback, useMemo } from 'react'
import { levelLabel } from '../ds/levels'
import { askConfirm } from '../components/ds/askConfirm'
import { apiFetch } from '../api'
import useTableFilter from '../components/ds/TableFilter'
import Alert from '../components/ds/Alert'
import StoryTip from '../components/ds/StoryTip'
import { datasetsStory } from '../ds/tabStories'
import PageFrame from '../components/ds/PageFrame'

const LEVELS = ['O0', 'O1', 'O2', 'O3']

export default function Datasets() {
  const [datasets, setDatasets] = useState([])
  const [loaded, setLoaded] = useState(false)  // the story waits for the first answer: an empty list before it is not "no dataset"
  const [selected, setSelected] = useState(null)
  const [uploadErr, setUploadErr] = useState('')
  const [rows, setRows] = useState([])
  const [runs, setRuns] = useState([])
  const [newName, setNewName] = useState('')
  const [newDesc, setNewDesc] = useState('')
  const [uploadText, setUploadText] = useState('')
  const [runLevel, setRunLevel] = useState('O2')
  const [activeRun, setActiveRun] = useState(null)
  const [showCreate, setShowCreate] = useState(false)
  const dsFilter = useTableFilter(datasets, ['name', 'description'], { noun: 'dataset' })
  const indexedRows = useMemo(() => rows.map((r, i) => ({ r, i })), [rows]) // keeps each row's number when the list is filtered
  const rowFilter = useTableFilter(indexedRows, ['r.preview'], { noun: 'row' })
  const runFilter = useTableFilter(runs, ['level', r => new Date(r.created_at).toLocaleString()], { noun: 'run' })

  const fetchDatasets = useCallback(async () => {
    try {
      const res = await apiFetch('/api/datasets')
      const data = await res.json()
      setDatasets(Array.isArray(data) ? data : [])
      setLoaded(Array.isArray(data))
    } catch (_) {}
  }, [])

  useEffect(() => { fetchDatasets() }, [fetchDatasets])

  const createDataset = async () => {
    if (!newName.trim()) return
    await apiFetch('/api/datasets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: newName, description: newDesc }),
    })
    setNewName('')
    setNewDesc('')
    setShowCreate(false)
    fetchDatasets()
  }

  const deleteDataset = async (id) => {
    await apiFetch(`/api/datasets/${id}`, { method: 'DELETE' })
    if (selected?.id === id) {
      setSelected(null)
      setRows([])
      setRuns([])
    }
    fetchDatasets()
  }

  const selectDataset = async (ds) => {
    setSelected(ds)
    try {
      const [rowsRes, runsRes] = await Promise.all([
        apiFetch(`/api/datasets/${ds.id}/rows`),
        apiFetch(`/api/datasets/${ds.id}/compare`),
      ])
      setRows(await rowsRes.json())
      setRuns(await runsRes.json())
    } catch (_) {}
  }

  const uploadRows = async () => {
    if (!selected || !uploadText.trim()) return
    setUploadErr('')
    let parsed
    try {
      parsed = JSON.parse(uploadText)
      if (!Array.isArray(parsed)) parsed = [parsed]
    } catch (_) {
      setUploadErr('Invalid JSON. Provide an array of strings or objects with a "text" field, then upload again.')
      return
    }
    if (parsed.length === 0) {
      setUploadErr('The list is empty. Add at least one row, then upload again.')
      return
    }
    await apiFetch(`/api/datasets/${selected.id}/rows`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rows: parsed }),
    })
    setUploadText('')
    selectDataset(selected)
    fetchDatasets()
  }

  const startRun = async () => {
    if (!selected) return
    const res = await apiFetch(`/api/datasets/${selected.id}/run`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ level: runLevel }),
    })
    const data = await res.json()
    setActiveRun(data.run_id)
    // Poll for completion
    const poll = setInterval(async () => {
      const r = await apiFetch(`/api/datasets/${selected.id}/runs/${data.run_id}`)
      const run = await r.json()
      if (run.status !== 'running') {
        clearInterval(poll)
        setActiveRun(null)
        selectDataset(selected)
      }
    }, 2000)
  }

  return (
    <PageFrame
      heading={<h1 className="text-lg font-bold text-white flex items-center gap-2">Dataset Management<StoryTip story={loaded ? datasetsStory(datasets) : null} testid="datasets-story" /></h1>}
      actions={
        <button onClick={() => setShowCreate(!showCreate)} className="px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded text-sm">
          {showCreate ? 'Cancel' : 'New Dataset'}
        </button>
      }
    >

      {/* Create form */}
      {showCreate && (
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4 space-y-2">
          <input placeholder="Dataset name" value={newName} onChange={e => setNewName(e.target.value)} className="w-full bg-black/30 border border-cc-border rounded px-3 py-1.5 text-sm text-gray-200" />
          <input placeholder="Description (optional)" value={newDesc} onChange={e => setNewDesc(e.target.value)} className="w-full bg-black/30 border border-cc-border rounded px-3 py-1.5 text-sm text-gray-200" />
          <button onClick={createDataset} disabled={!newName.trim()} className="px-4 py-1.5 bg-green-600 hover:bg-green-500 disabled:opacity-50 text-white rounded text-sm">Create</button>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {/* Dataset list */}
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <h3 className="text-gray-200 font-semibold mb-3">Datasets</h3>
          {datasets.length === 0 ? (
            <p className="text-sm text-gray-500">No datasets yet. Create one to get started.</p>
          ) : (
            <div className="space-y-2">
              {dsFilter.bar}
              {dsFilter.shown.map(ds => (
                <div key={ds.id} className={`p-2 rounded cursor-pointer border transition-colors ${selected?.id === ds.id ? 'border-blue-500 bg-blue-500/10' : 'border-cc-border hover:bg-white/5'}`}>
                  <div className="flex items-center justify-between" onClick={() => selectDataset(ds)}>
                    <div>
                      <div className="text-sm text-gray-200 font-medium">{ds.name}</div>
                      <div className="text-xs text-gray-500">{ds.row_count} rows</div>
                    </div>
                    <button type="button" aria-label={`Delete dataset ${ds.name}`} onClick={async (e) => { e.stopPropagation(); if (await askConfirm({ title: `Delete dataset ${ds.name}`, body: `This removes the dataset and its ${ds.row_count} rows. It cannot be undone.`, confirmLabel: 'Delete dataset', danger: true })) deleteDataset(ds.id) }} className="text-red-400 hover:text-red-300 text-xs">Delete</button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Detail panel */}
        <div className="lg:col-span-2 space-y-4">
          {selected ? (
            <>
              {/* Upload rows */}
              <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
                <h3 className="text-gray-200 font-semibold mb-2">Upload Rows</h3>
                <textarea
                  value={uploadText}
                  onChange={e => setUploadText(e.target.value)}
                  placeholder='["text one", "text two"] or [{"text": "...", "metadata": {...}}]'
                  className="w-full h-24 bg-black/30 border border-cc-border rounded p-3 text-sm text-gray-200 font-mono resize-none mb-2"
                />
                {uploadErr ? <Alert className="mb-2" onDismiss={() => setUploadErr('')}>{uploadErr}</Alert> : null}
                <button onClick={uploadRows} disabled={!uploadText.trim()} className="px-4 py-1.5 bg-green-600 hover:bg-green-500 disabled:opacity-50 text-white rounded text-sm">Upload</button>
              </div>

              {/* Rows preview */}
              {rows.length > 0 && (
                <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
                  <h3 className="text-gray-200 font-semibold mb-2">Rows ({rows.length})</h3>
                  {rowFilter.bar}
                  <div className="space-y-1 max-h-40 overflow-auto">
                    {rowFilter.shown.map(({ r, i }) => (
                      <div key={r.id} className="text-xs text-gray-400 border-b border-cc-border pb-1">
                        <span className="text-gray-500 mr-2">#{i}</span>
                        {r.preview}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Run batch */}
              <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
                <h3 className="text-gray-200 font-semibold mb-2">Batch Run</h3>
                <div className="flex items-center gap-3">
                  <select value={runLevel} onChange={e => setRunLevel(e.target.value)} className="bg-black/30 border border-cc-border rounded px-2 py-1 text-sm text-gray-200">
                    {LEVELS.map(l => <option key={l} value={l}>{levelLabel(l)}</option>)}
                  </select>
                  <button onClick={startRun} disabled={!!activeRun || selected.row_count === 0} className="px-4 py-1.5 bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white rounded text-sm">
                    {activeRun ? 'Running...' : 'Run Compression'}
                  </button>
                </div>
              </div>

              {/* Comparison table */}
              {runs.length > 0 && (
                <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
                  <h3 className="text-gray-200 font-semibold mb-2">Run Comparison</h3>
                  {runFilter.bar}
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="text-gray-400 border-b border-cc-border">
                        <th className="text-left py-2">Level</th>
                        <th className="text-right py-2">Avg Ratio</th>
                        <th className="text-right py-2">Avg Quality</th>
                        <th className="text-right py-2">Total In</th>
                        <th className="text-right py-2">Total Out</th>
                        <th className="text-right py-2">PII</th>
                        <th className="text-right py-2">Date</th>
                      </tr>
                    </thead>
                    <tbody>
                      {runFilter.shown.map(r => (
                        <tr key={r.id} className="text-gray-300 border-b border-cc-border/50">
                          <td className="py-2 font-mono text-blue-400">{levelLabel(r.level)}</td>
                          <td className="py-2 text-right">{(r.aggregate?.avg_ratio ?? 1).toFixed(4)}</td>
                          <td className="py-2 text-right">{(r.aggregate?.avg_quality ?? 1).toFixed(4)}</td>
                          <td className="py-2 text-right">{(r.aggregate?.total_input ?? 0).toLocaleString()}</td>
                          <td className="py-2 text-right">{(r.aggregate?.total_output ?? 0).toLocaleString()}</td>
                          <td className="py-2 text-right">{r.aggregate?.total_pii ?? 0}</td>
                          <td className="py-2 text-right text-xs text-gray-500">{new Date(r.created_at).toLocaleString()}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          ) : (
            <div className="bg-cc-surface rounded-lg border border-cc-border p-8 text-center text-gray-500">
              Select a dataset or create a new one to get started.
            </div>
          )}
        </div>
      </div>
    </PageFrame>
  )
}
