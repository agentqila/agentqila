import { useState } from 'react'
import { levelLabel } from '../ds/levels'
import PageFrame from '../components/ds/PageFrame'
import { apiFetch } from '../api'

const LEVELS = ['O0', 'O1', 'O2', 'O3']

export default function Playground() {
  const [input, setInput] = useState('')
  const [level, setLevel] = useState('O2')
  const [scanPii, setScanPii] = useState(true)
  const [useDict, setUseDict] = useState(false)
  const [abMode, setAbMode] = useState(false)
  const [result, setResult] = useState(null)
  const [passthroughResult, setPassthroughResult] = useState(null)
  const [decompressed, setDecompressed] = useState(null)
  const [loading, setLoading] = useState(false)
  const [decompressing, setDecompressing] = useState(false)
  const [showDiff, setShowDiff] = useState(false)
  const [templates, setTemplates] = useState([])
  const [templateName, setTemplateName] = useState('')

  const compress = async () => {
    if (!input.trim()) return
    setLoading(true)
    setDecompressed(null)
    try {
      const res = await apiFetch('/api/playground/compress', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: input, level, scan_pii: scanPii, use_dict: useDict }),
      })
      const data = await res.json()
      setResult(data)

      // If A/B mode, also run a passthrough (O0) request
      if (abMode) {
        const resB = await apiFetch('/api/playground/compress', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: input, level: 'O0', scan_pii: false, use_dict: false }),
        })
        const dataB = await resB.json()
        setPassthroughResult(dataB)
      } else {
        setPassthroughResult(null)
      }
    } catch (e) {
      setResult({ error: e.message })
    }
    setLoading(false)
  }

  const decompress = async () => {
    if (!result?.compressed) return
    setDecompressing(true)
    try {
      const res = await apiFetch('/api/playground/decompress', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: result.compressed }),
      })
      const data = await res.json()
      setDecompressed(data)
    } catch (e) {
      setDecompressed({ error: e.message })
    }
    setDecompressing(false)
  }

  const saveTemplate = async () => {
    if (!templateName.trim()) return
    const res = await apiFetch('/api/playground/templates', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: templateName, text: input, level }),
    })
    const t = await res.json()
    setTemplates([...templates, t])
    setTemplateName('')
  }

  const loadTemplate = (t) => {
    setInput(t.text)
    setLevel(t.level)
  }

  const outputCols = abMode ? 'grid-cols-1 lg:grid-cols-3' : 'grid-cols-1 lg:grid-cols-2'

  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Prompt Playground</h1>}>

      <div className={`grid ${outputCols} gap-4`}>
        {/* Input panel */}
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-gray-200 font-semibold">Input</h3>
            <div className="flex items-center gap-2">
              <select value={level} onChange={e => setLevel(e.target.value)} className="bg-black/30 border border-cc-border rounded px-2 py-1 text-sm text-gray-200">
                {LEVELS.map(l => <option key={l} value={l}>{levelLabel(l)}</option>)}
              </select>
              <label className="flex items-center gap-1 text-xs text-gray-400">
                <input type="checkbox" checked={scanPii} onChange={e => setScanPii(e.target.checked)} className="rounded" />
                PII Scan
              </label>
              <label className="flex items-center gap-1 text-xs text-gray-400">
                <input type="checkbox" checked={useDict} onChange={e => setUseDict(e.target.checked)} className="rounded" />
                Dictionary
              </label>
              <label className="flex items-center gap-1 text-xs text-purple-400">
                <input type="checkbox" checked={abMode} onChange={e => setAbMode(e.target.checked)} className="rounded" />
                A/B Mode
              </label>
              <button onClick={compress} disabled={loading || !input.trim()} className="px-4 py-1.5 bg-blue-600 hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed text-white rounded text-sm font-medium">
                {loading ? 'Compressing...' : 'Compress'}
              </button>
            </div>
          </div>
          <textarea
            value={input}
            onChange={e => setInput(e.target.value)}
            placeholder="Paste your prompt, context, or tool output here..."
            className="w-full h-80 bg-black/30 border border-cc-border rounded p-3 text-sm text-gray-200 font-mono resize-none"
          />
        </div>

        {/* Output panel A: Compressed */}
        <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
          <div className="flex items-center justify-between mb-3">
            <h3 className="text-gray-200 font-semibold">{abMode ? 'A: Compressed' : 'Compressed Output'}</h3>
            <div className="flex items-center gap-2">
              {result && !result.error && (
                <button onClick={decompress} disabled={decompressing} className="px-3 py-1 bg-amber-600 hover:bg-amber-500 disabled:opacity-50 disabled:cursor-not-allowed text-white rounded text-xs font-medium">
                  {decompressing ? 'Restoring...' : 'Decompress'}
                </button>
              )}
              <label className="flex items-center gap-1 text-xs text-gray-400">
                <input type="checkbox" checked={showDiff} onChange={e => setShowDiff(e.target.checked)} className="rounded" />
                Diff View
              </label>
            </div>
          </div>
          <pre className="w-full h-80 bg-black/30 border border-cc-border rounded p-3 text-sm text-gray-300 font-mono overflow-auto whitespace-pre-wrap">
            {result?.error ? <span className="text-red-400">{result.error}</span> : result?.compressed || 'Results will appear here...'}
          </pre>
        </div>

        {/* Output panel B: Original (passthrough) — only in A/B mode */}
        {abMode && (
          <div className="bg-cc-surface rounded-lg border border-purple-700/50 p-4">
            <div className="flex items-center justify-between mb-3">
              <h3 className="text-purple-300 font-semibold">B: Original (passthrough)</h3>
            </div>
            <pre className="w-full h-80 bg-black/30 border border-cc-border rounded p-3 text-sm text-gray-300 font-mono overflow-auto whitespace-pre-wrap">
              {passthroughResult?.compressed || 'Run compression to see passthrough...'}
            </pre>
          </div>
        )}
      </div>

      {/* Decompressed result */}
      {decompressed && (
        <div className="bg-cc-surface rounded-lg border border-amber-700/50 p-4">
          <h3 className="text-amber-300 font-semibold mb-2">Decompressed (Restored)</h3>
          {decompressed.error && <p className="text-xs text-amber-400 mb-1">Note: {decompressed.error}</p>}
          <pre className="w-full h-40 bg-black/30 border border-cc-border rounded p-3 text-sm text-gray-300 font-mono overflow-auto whitespace-pre-wrap">
            {decompressed.decompressed}
          </pre>
        </div>
      )}

      {/* Metrics bar */}
      {result && !result.error && (
        <div className="grid grid-cols-2 md:grid-cols-6 gap-3">
          {[
            { label: 'Input Tokens', value: result.input_tokens?.toLocaleString() },
            { label: 'Output Tokens', value: result.output_tokens?.toLocaleString() },
            { label: 'Ratio', value: `${((1 - (result.compression_ratio || 1)) * 100).toFixed(1)}% saved` },
            { label: 'Quality', value: `${((result.quality_score || 1) * 100).toFixed(1)}%` },
            { label: 'Latency', value: `${result.latency_ms?.toFixed(1)}ms` },
            { label: 'PII Found', value: result.pii_found?.length || 0 },
          ].map(m => (
            <div key={m.label} className="bg-cc-surface rounded border border-cc-border p-3 text-center">
              <div className="text-lg font-bold text-blue-400">{m.value}</div>
              <div className="text-xs text-gray-500">{m.label}</div>
            </div>
          ))}
        </div>
      )}

      {/* A/B comparison metrics */}
      {abMode && result && passthroughResult && !result.error && (
        <div className="bg-cc-surface rounded-lg border border-purple-700/50 p-4">
          <h3 className="text-purple-300 font-semibold mb-2">A/B Comparison</h3>
          <div className="grid grid-cols-3 gap-4 text-center text-sm">
            <div>
              <div className="text-gray-400 text-xs mb-1">Metric</div>
              <div className="text-gray-500">Tokens</div>
              <div className="text-gray-500">Ratio</div>
              <div className="text-gray-500">Latency</div>
            </div>
            <div>
              <div className="text-blue-400 text-xs mb-1 font-semibold">A: Compressed</div>
              <div className="text-gray-200">{result.output_tokens?.toLocaleString()}</div>
              <div className="text-gray-200">{((1 - (result.compression_ratio || 1)) * 100).toFixed(1)}%</div>
              <div className="text-gray-200">{result.latency_ms?.toFixed(1)}ms</div>
            </div>
            <div>
              <div className="text-purple-400 text-xs mb-1 font-semibold">B: Passthrough</div>
              <div className="text-gray-200">{passthroughResult.output_tokens?.toLocaleString()}</div>
              <div className="text-gray-200">{((1 - (passthroughResult.compression_ratio || 1)) * 100).toFixed(1)}%</div>
              <div className="text-gray-200">{passthroughResult.latency_ms?.toFixed(1)}ms</div>
            </div>
          </div>
        </div>
      )}

      {/* Templates */}
      <div className="bg-cc-surface rounded-lg border border-cc-border p-4">
        <h3 className="text-gray-200 font-semibold mb-2">Templates</h3>
        <div className="flex gap-2 mb-2">
          <input placeholder="Template name" value={templateName} onChange={e => setTemplateName(e.target.value)} className="bg-black/30 border border-cc-border rounded px-3 py-1.5 text-sm text-gray-200 flex-1" />
          <button onClick={saveTemplate} disabled={!templateName.trim() || !input.trim()} className="px-3 py-1.5 bg-green-600 hover:bg-green-500 disabled:opacity-50 disabled:cursor-not-allowed text-white rounded text-sm">Save</button>
        </div>
        {templates.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {templates.map(t => (
              <button key={t.id} onClick={() => loadTemplate(t)} className="px-3 py-1 bg-gray-700 hover:bg-gray-600 text-gray-300 rounded text-xs">{t.name} ({levelLabel(t.level)})</button>
            ))}
          </div>
        )}
      </div>
    </PageFrame>
  )
}
