import React, { useState } from 'react'
import { postJson, errText } from '../../runsShared'

/* Simulation Lab: compress pasted text with one strategy. Hypothetical — nothing is sent or stored. */
export function SimulationLab() {
  const [text, setText] = useState('')
  const [strategy, setStrategy] = useState('smart')
  const [result, setResult] = useState(null)
  const [busy, setBusy] = useState(false)
  const run = async () => {
    setBusy(true)
    try { setResult(await postJson('/api/context-analytics/simulate', { text, strategy })) } catch (e) { setResult({ error: errText(e) }) }
    setBusy(false)
  }
  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      <div>
        <label className="text-[10px] text-gray-500 uppercase tracking-wider mb-1 block font-mono">Text to try</label>
        <textarea value={text} onChange={(e) => setText(e.target.value)} placeholder="Paste any text, JSON, YAML, logs, or HTML..."
          className="w-full h-36 bg-black/40 border border-white/10 rounded-lg p-3 text-xs text-gray-300 font-mono resize-none focus:border-cyan-500/50 focus:outline-none" />
        <div className="flex gap-2 mt-2">
          <select value={strategy} onChange={(e) => setStrategy(e.target.value)} aria-label="Strategy"
            className="bg-black/40 border border-white/10 rounded px-2 py-1 text-xs text-gray-300 font-mono">
            <option value="smart">Smart (auto-detect)</option>
            <option value="dictionary">Dictionary</option>
            <option value="shorthand">Shorthand</option>
            <option value="notation">AQ Notation</option>
          </select>
          <button onClick={run} disabled={!text.trim() || busy}
            className="px-3 py-1 bg-cyan-600/60 hover:bg-cyan-500/60 disabled:opacity-50 text-white rounded text-xs font-mono">
            {busy ? 'Compressing…' : 'Try compression'}
          </button>
        </div>
      </div>
      <div>
        <label className="text-[10px] text-gray-500 uppercase tracking-wider mb-1 block font-mono">Result (hypothetical)</label>
        <div className="h-36 bg-black/40 border border-white/10 rounded-lg p-3 text-xs text-green-300 font-mono overflow-auto whitespace-pre-wrap">
          {result?.error ? <span className="text-red-400">{result.error}</span>
            : result?.compressed ? result.compressed : <span className="text-gray-600">Results appear here…</span>}
        </div>
        {result && !result.error ? (
          <div className="flex flex-wrap gap-3 mt-2 text-[11px] font-mono text-gray-400">
            <span>{result.original_chars} → {result.compressed_chars} chars</span>
            <span className="text-green-400">−{result.savings_pct}%</span>
            <span>{result.strategy}</span>
          </div>
        ) : null}
      </div>
    </div>
  )
}

/* What-if re-compression of one stored piece (POST /api/context-analytics/compress-piece). Shown only when the
   piece's text is stored and the viewer may read stored text; errors (404 not stored, 409) are shown as given. */
export function WhatIf({ packetId, stored, canView }) {
  const [state, setState] = useState(null)
  if (!packetId || !stored || !canView) return null
  if (state && state.busy) return <span className="text-[10px] font-mono text-gray-500">…</span>
  if (state && state.error) return <span className="text-[10px] font-mono text-red-400" title={state.error}>{state.error}</span>
  if (state && state.result) {
    const r = state.result
    return (
      <span className="text-[10px] font-mono text-gray-300" title="What-if re-compression of the stored text: hypothetical, nothing was changed or sent">
        what-if: {r.original_chars} → {r.compressed_chars} chars (−{r.savings_pct}%, {r.strategy})
      </span>
    )
  }
  const go = async () => {
    setState({ busy: true })
    try { setState({ result: await postJson('/api/context-analytics/compress-piece', { packet_id: packetId }) }) } catch (e) { setState({ error: errText(e) }) }
  }
  return (
    <button onClick={go} title="Re-compress the stored text to see what AQ could remove (hypothetical)"
      className="px-2 py-0.5 border border-white/15 rounded text-[10px] text-gray-300 font-mono hover:border-cyan-500/40">
      what-if
    </button>
  )
}
