// Models for the Insights page: model comparison, setup checklist, weekly report. Every figure comes from an endpoint
// answer passed in; a missing answer gives a null/empty result, never a sample value.
const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const arr = (x) => (Array.isArray(x) ? x : [])
const money = (v) => (fin(v) ? `$${v >= 100 ? Math.round(v).toLocaleString('en-US') : v.toFixed(2)}` : null)
const count = (v) => (fin(v) ? Math.round(v).toLocaleString('en-US') : null)

/** Rows of the model comparison from GET /api/llm-usage: model, requests, cost per request (cost / requests). */
export function modelRows(usage) {
  return arr(usage && usage.models).filter(m => m && m.model).map((m) => ({
    model: String(m.model).replace('claude-', ''), requests: fin(m.requests) ? m.requests : 0,
    cost: fin(m.cost) ? m.cost : null, costPerRequest: fin(m.cost) && m.requests > 0 ? m.cost / m.requests : null,
    priced: m.priced !== false, approximate: !!m.cost_approximate,
  }))
}

/** The six setup steps. Inputs: proxy (GET /api/guard/restart), runs (GET /api/runs answer), channels (GET /api/rules/channels),
 * storage (GET /api/content-storage). state: done | check | todo | unknown ('unknown' = this console cannot tell). */
export function setupSteps({ proxy, runs, channels, storage } = {}) {
  const reach = proxy && proxy.reachable === true
  const n = arr(runs && runs.runs).length
  const chans = arr(channels && channels.channels).length
  const rec = storage && storage.recording && typeof storage.recording === 'object' ? storage.recording : null
  return [
    { id: 'proxy', text: 'Proxy running', state: proxy ? (reach ? 'done' : 'todo') : 'unknown', sub: reach ? 'The proxy answered the dashboard.' : proxy ? 'The proxy did not answer. Start it, then reload.' : 'The proxy status could not be read.', act: { label: 'Open Safety', to: '/guard' } },
    { id: 'sdk', text: 'SDK installed', state: 'unknown', capture: 'ins.setup_integrations', sub: 'This console cannot see which apps use an SDK.' },
    { id: 'key', text: 'API key created', state: 'unknown', capture: 'ins.setup_integrations', sub: 'Key creation is not recorded here.', act: { label: 'Open Account tokens', to: '/account/tokens' } },
    { id: 'run', text: 'First run seen', state: runs ? (n ? 'done' : 'todo') : 'unknown', sub: n ? `${n >= 500 ? '500+' : n} runs seen in the last 30 days.` : runs ? 'No run in the last 30 days.' : 'Runs could not be read.', act: { label: 'Open Runs', to: '/runs' } },
    { id: 'integrations', text: 'Integration health', state: channels ? (chans ? 'check' : 'todo') : 'unknown', capture: 'ins.setup_integrations',
      sub: channels ? (chans ? `${chans} alert channel${chans === 1 ? '' : 's'} configured; test each one on the Alerts page.` : 'No alert channel configured.') : 'Channels could not be read.', act: { label: 'Open Alerts', to: '/guard/alerts' } },
    { id: 'privacy', text: 'Content privacy mode chosen', state: rec ? 'check' : 'unknown', sub: rec ? `Content storage is ${rec.store_content ? 'on' : 'off'}. The mode is set on the proxy, so this console cannot tell if it was chosen on purpose.` : 'Content storage could not be read.', act: { label: 'Choose a mode', to: '/settings/privacy' } },
  ]
}

export const doneCount = (steps) => steps.filter(s => s.state === 'done').length

/** Weekly report sentences from real answers only; a section whose input is missing is returned with text null. */
export function reportSections({ usage, overview, evaluation, guard } = {}) {
  const cost = usage && usage.totals && fin(usage.totals.cost) ? usage.totals.cost : null
  const comp = overview && overview.compression
  const saved = comp && fin(comp.tokens_saved) ? comp : null
  const q = evaluation && fin(evaluation.avg_score) && evaluation.scored > 0 ? evaluation.avg_score : null
  const g = guard && fin(guard.warnings) ? guard : null
  return [
    { head: 'Spend.', text: cost === null ? null : `Agents cost ${money(cost)} in the last 7 days.` },
    { head: 'Savings.', text: saved ? `Compression removed ${count(saved.tokens_saved)} tokens${fin(saved.usd_saved) ? `, about ${money(saved.usd_saved)} (estimate)` : ''}${fin(saved.pct_of_input) ? `, ${saved.pct_of_input.toFixed(1)}% of the input` : ''}.` : null },
    { head: 'Quality.', text: q === null ? null : `Average answer quality was ${(q * 100).toFixed(0)} out of 100 (a rule-based estimate, ${count(evaluation.scored)} scored calls).` },
    { head: 'Safety.', text: g ? `Guard recorded ${count(g.warnings)} warnings and ${count(g.blocks || 0)} blocks.` : null },
    { head: 'Your decision.', text: null, capture: 'comp2.approvals' },
  ]
}
