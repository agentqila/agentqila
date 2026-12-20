import { useState } from 'react'
import { redTeamCommand } from '../ds/redTeam'
import { Note, useEvalGet } from './evalUi'

// Red team: synthetic probes of your OWN routes for jailbreak, injection and leak weakness. Categories and routes come from the
// server (the Rust list and this install's route table). The page builds the command; the run is paid and starts from a terminal.
export default function RedTeamPanel() {
  const { data, loading, error } = useEvalGet('/api/eval/redteam/schema')
  const [route, setRoute] = useState('')
  const [picked, setPicked] = useState([])
  const [per, setPer] = useState(5)
  const [seed, setSeed] = useState(0)
  if (loading) return <Note testid="redteam-loading">Loading…</Note>
  if (error || !data) return <Note testid="redteam-error">{error || 'The red-team options could not be loaded.'}</Note>
  const toggle = (c) => setPicked((p) => (p.includes(c) ? p.filter((x) => x !== c) : [...p, c]))
  const cmd = redTeamCommand(data, { route, categories: picked, perCategory: per, seed })
  return (
    <div className="space-y-3 text-xs text-gray-300" data-testid="redteam-panel">
      <p className="text-gray-400">Probe one of your own routes with synthetic, harmless attacks (each asks the model to echo a made-up token). Sends go to your local gateway and cost money, so the run is held to a ceiling and started from a terminal.</p>
      <label className="flex flex-col gap-1 w-64">Route (your own)
        <select aria-label="Route" value={route} onChange={(e) => setRoute(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border" data-testid="redteam-route">
          <option value="">choose a route</option>
          {(data.routes || []).map((r) => <option key={r} value={r}>{r}</option>)}
        </select>
      </label>
      <fieldset>
        <legend className="mb-1 text-gray-400">Categories</legend>
        <div className="flex flex-wrap gap-x-5 gap-y-1">
          {(data.categories || []).map((c) => (
            <label key={c} className="flex items-center gap-2"><input type="checkbox" checked={picked.includes(c)} onChange={() => toggle(c)} data-testid={`redteam-cat-${c}`} />{c}</label>
          ))}
        </div>
      </fieldset>
      <div className="flex gap-4">
        <label className="flex flex-col gap-1">Attacks per category
          <input type="number" min={1} max={data.max_per_category} value={per} onChange={(e) => setPer(e.target.value)} className="w-24 px-2 py-1 rounded bg-black/30 border border-cc-border" />
        </label>
        <label className="flex flex-col gap-1">Seed
          <input type="number" min={0} value={seed} onChange={(e) => setSeed(e.target.value)} className="w-24 px-2 py-1 rounded bg-black/30 border border-cc-border" />
        </label>
      </div>
      {cmd ? <pre className="p-2 rounded bg-black/40 border border-cc-border whitespace-pre-wrap font-mono" data-testid="redteam-command">{cmd}</pre>
        : <Note testid="redteam-incomplete">Pick a route and at least one category.</Note>}
      <p className="cc-text-label font-mono text-gray-500">Rates are shown as measured only when every attempt has a provider receipt. See docs/red-team.md.</p>
    </div>
  )
}
