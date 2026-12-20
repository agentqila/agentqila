import { useState } from 'react'
import { simulateCommand } from '../ds/simulate'
import { Note, useEvalGet } from './evalUi'

// Simulations: a user-side model plays a scenario against one of your OWN routes; the conversation is scored with the
// conversational metrics. Metrics and routes come from the server. The page builds the command; a live run is paid and starts
// from a terminal.
export default function SimulationPanel() {
  const { data, loading, error } = useEvalGet('/api/eval/simulate/schema')
  const [route, setRoute] = useState('')
  const [picked, setPicked] = useState([])
  const [replay, setReplay] = useState(true)
  if (loading) return <Note testid="sim-loading">Loading…</Note>
  if (error || !data) return <Note testid="sim-error">{error || 'The simulation options could not be loaded.'}</Note>
  const toggle = (m) => setPicked((p) => (p.includes(m) ? p.filter((x) => x !== m) : [...p, m]))
  const cmd = simulateCommand(data, { route, metrics: picked, replay })
  return (
    <div className="space-y-3 text-xs text-gray-300" data-testid="sim-panel">
      <p className="text-gray-400">Play a scripted user against one of your own routes, up to {data.max_turns} turns, and score the conversation. Replay from a recording is free and offline; a live run costs money, is held to a ceiling and starts from a terminal.</p>
      <label className="flex flex-col gap-1 w-64">Route (your own)
        <select aria-label="Route" value={route} onChange={(e) => setRoute(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border" data-testid="sim-route">
          <option value="">choose a route</option>
          {(data.routes || []).map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </label>
      <fieldset>
        <legend className="mb-1 text-gray-400">Metrics</legend>
        <div className="flex flex-wrap gap-x-5 gap-y-1">
          {(data.metrics || []).map((m) => (
            <label key={m} className="flex items-center gap-2"><input type="checkbox" checked={picked.includes(m)} onChange={() => toggle(m)} data-testid={`sim-metric-${m}`} />{m}</label>
          ))}
        </div>
      </fieldset>
      <label className="flex items-center gap-2"><input type="checkbox" checked={replay} onChange={(e) => setReplay(e.target.checked)} data-testid="sim-replay" />Replay a recording (offline, free)</label>
      {cmd ? <pre className="p-2 rounded bg-black/40 border border-cc-border whitespace-pre-wrap font-mono" data-testid="sim-command">{cmd}</pre>
        : <Note testid="sim-incomplete">Pick a route and at least one metric.</Note>}
      <p className="cc-text-label font-mono text-gray-500">A conversation is shown as measured only when every call has a provider receipt. See docs/eval-simulation.md.</p>
    </div>
  )
}
