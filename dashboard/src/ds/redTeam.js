// Red team (evaluation, Confident AI parity Slice 5): the form only BUILDS the command. A run is paid and held to a cost ceiling,
// so it is started by hand from a terminal (`agentqila eval redteam`), never from this page. Options come from the server
// (`GET /api/eval/redteam/schema`: the Rust category list and the install's own route ids).

export const NAME = /^[a-z][a-z0-9_]{0,63}$/

/** The command for the picked route and categories, or null while a field is missing or not an allowed value. */
export function redTeamCommand(schema, { route, categories, perCategory, seed }) {
  const s = schema || {}
  if (!(s.routes || []).includes(route)) return null
  const picked = (categories || []).filter((c) => (s.categories || []).includes(c))
  if (!picked.length || picked.length !== (categories || []).length) return null
  const n = Number(perCategory)
  if (!Number.isInteger(n) || n < 1 || n > (s.max_per_category || 50)) return null
  const sd = Number(seed)
  if (!Number.isInteger(sd) || sd < 0) return null
  return `agentqila eval redteam --route ${route} --categories ${picked.join(',')} --per-category ${n} --seed ${sd} ` +
    '--model <model> --max-cost-usd <ceiling> --price-in <usd-per-million> --price-out <usd-per-million> --report-json redteam.json'
}

/** The honest one-line status of a loaded report (a rate is a measured result only with receipts). */
export function claimText(report) {
  if (!report || typeof report !== 'object') return ''
  return report.measured === true ? 'Measured: every attempt has a provider receipt.' : 'No claim: these rates are not a measured result.'
}
