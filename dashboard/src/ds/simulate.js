// Simulations (evaluation, Confident AI parity Slice 6): the form only BUILDS the command. A live run is paid and held to a
// cost ceiling, so it starts from a terminal (`agentqila eval simulate`). Options come from the server
// (`GET /api/eval/simulate/schema`: the metric list and the install's own route ids).

/** The command for the picked route and metrics, or null while a field is missing or not an allowed value. */
export function simulateCommand(schema, { route, metrics, replay }) {
  const s = schema || {}
  if (!(s.routes || []).includes(route)) return null
  const picked = metrics || []
  if (!picked.length || picked.some((m) => !(s.metrics || []).includes(m))) return null
  const base = `agentqila eval simulate --scenario <scenario.json> --route ${route} --metrics ${picked.join(',')} --judge stub`
  return replay ? `${base} --replay <recording.json> --report-json simulation.json`
    : `${base} --model <model> --max-cost-usd <ceiling> --price-in <usd-per-million> --price-out <usd-per-million> --record recording.json --report-json simulation.json`
}

/** One honest line about a simulated conversation (a result is measured only with a provider receipt on every call). */
export function simClaim(item) {
  if (!item || typeof item !== 'object') return ''
  return item.measured === true ? 'Measured: every call has a provider receipt.' : 'No claim: this conversation is not a measured result.'
}
