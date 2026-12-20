import { useState } from 'react'
import Alert from '../../../components/ds/Alert'
import { BTN, Choice, Field, INPUT, Verdict } from './fields'
import { send } from './modelsApi'
import { DEFAULT_TRAFFIC, connectionChoices, costBody, costLine, errorLines, slmBody, slmWords } from '../../../ds/modelConnections'

const FACTS = [
  ['samples', 'Sampled uses', 'How many shadow-run uses the numbers below average over (at least 50).'],
  ['saved_tokens', 'Tokens saved per use', 'Beyond what the plain compression already saves.'],
  ['latency_ms', 'Delay added per use (ms)', ''],
  ['cost_usd', 'Cost added per use (USD)', '0 for a local model.'],
  ['quality_delta', 'Quality change', 'From the evaluation scores; negative means worse (for example -0.05).'],
  ['upstream_price_in_per_mtok', 'Upstream input price (USD per million tokens)', 'Lets the saving be valued in money. Optional.'],
]

/** The helper from plain props: what a model would cost, and whether a small model is worth keeping. */
export function SlmView({ choices, cost, setCost, costResult, facts, setFacts, verdict, errors, busy, onCost, onAsk }) {
  const conn = choices.find(c => c.value === cost.connection_id)
  const v = slmWords(verdict)
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <form className="space-y-2" onSubmit={e => { e.preventDefault(); onCost() }} data-testid="cost-form" aria-label="What would it cost?">
        <h3 className="text-xs font-semibold text-gray-300">What would it cost?</h3>
        <p className="text-xs text-gray-500">Worked out from the prices on the connection. No model is called.</p>
        <Choice id="cost-connection" label="Model connection" value={cost.connection_id} options={choices} blank="Choose a connection" disabled={busy} onChange={x => setCost({ ...cost, connection_id: x, model: '' })} />
        {conn && conn.models.length ? <Choice id="cost-model" label="Model" value={cost.model} options={conn.models.map(m => ({ value: m, label: m }))} blank="Choose a model" disabled={busy} onChange={x => setCost({ ...cost, model: x })} />
          : <Field id="cost-model" label="Model"><input id="cost-model" className={INPUT} value={cost.model} disabled={busy || !conn} onChange={e => setCost({ ...cost, model: e.target.value })} data-testid="cost-model" /></Field>}
        {[['requests_per_day', 'Requests a day'], ['avg_in_tokens', 'Average tokens in'], ['avg_out_tokens', 'Average tokens out']].map(([k, l]) => (
          <Field key={k} id={`cost-${k}`} label={l}><input id={`cost-${k}`} inputMode="numeric" className={INPUT} value={cost[k]} disabled={busy} onChange={e => setCost({ ...cost, [k]: e.target.value })} data-testid={`cost-${k}`} /></Field>
        ))}
        <button type="submit" className={BTN} disabled={busy || !cost.connection_id || !cost.model} data-testid="cost-run">Estimate the cost</button>
        {costResult ? <Verdict tone={costResult.known ? 'ok' : 'warn'} testid="cost-result">{costLine(costResult)}</Verdict> : null}
      </form>
      <form className="space-y-2" onSubmit={e => { e.preventDefault(); onAsk() }} data-testid="slm-form" aria-label="Is a small model worth it?">
        <h3 className="text-xs font-semibold text-gray-300">Is a small model worth it?</h3>
        <p className="text-xs text-gray-500">Enter what a sampled shadow run measured. Leave a box blank when you do not know; the answer then says it needs more information.</p>
        {FACTS.map(([k, l, h]) => (
          <Field key={k} id={`slm-${k}`} label={l} hint={h}><input id={`slm-${k}`} inputMode="decimal" className={INPUT} value={facts[k]} disabled={busy} onChange={e => setFacts({ ...facts, [k]: e.target.value })} data-testid={`slm-${k}`} /></Field>
        ))}
        <button type="submit" className={BTN} disabled={busy} data-testid="slm-run">Check</button>
        {v ? <Verdict tone={v.tone} testid="slm-result">{v.text}</Verdict> : null}
        {errors.length ? <Alert tone="error" testid="slm-errors">{errors.join(' ')}</Alert> : null}
      </form>
    </div>
  )
}

export const blankFacts = () => ({ samples: '', saved_tokens: '', latency_ms: '', cost_usd: '', quality_delta: '', upstream_price_in_per_mtok: '' })
export const blankCost = () => ({ connection_id: '', model: '', ...DEFAULT_TRAFFIC })

/** The helper, wired. `initial` seeds the state (the tests render each one). */
export default function ModelSlm({ connections, initial = {} }) {
  const [cost, setCost] = useState(initial.cost || blankCost())
  const [costResult, setCostResult] = useState(initial.costResult || null)
  const [facts, setFacts] = useState(initial.facts || blankFacts())
  const [verdict, setVerdict] = useState(initial.verdict || null)
  const [errors, setErrors] = useState(initial.errors || [])
  const [busy, setBusy] = useState(false)
  const stored = (connections && connections.connections) || []
  const choices = connectionChoices(connections)
  const onCost = async () => {
    const row = stored.find(c => c.connection_id === cost.connection_id)
    setBusy(true)
    const r = await send('POST', '/api/models/cost-estimate', costBody({ model: cost.model }, row ? { name: row.name, provider: row.provider, endpoint: row.endpoint, credential: row.credential_ref, data_class: row.data_class,
      content_allowed: row.content_allowed, models: row.models, cost_table: row.cost_table, ...(row.settings || {}) } : {}, cost))
    setBusy(false)
    setCostResult(r.ok ? r.data : { known: false })
  }
  const onAsk = async () => { setBusy(true); setErrors([]); const r = await send('POST', '/api/models/slm-worth-it', slmBody(facts)); setBusy(false); if (r.ok) setVerdict(r.data); else setErrors(errorLines(r.data)) }
  return (
    <section className="space-y-3" aria-label="Small model helper" data-testid="model-slm">
      <h2 className="text-xs font-bold uppercase tracking-wide text-gray-400">Cost and "is a small model worth it?"</h2>
      <p className="text-xs text-gray-400">A small model on the Compressor role has to earn its place. This helper does not change anything; it only answers the two questions.</p>
      <SlmView choices={choices} cost={cost} setCost={setCost} costResult={costResult} facts={facts} setFacts={setFacts} verdict={verdict} errors={errors} busy={busy} onCost={onCost} onAsk={onAsk} />
    </section>
  )
}
