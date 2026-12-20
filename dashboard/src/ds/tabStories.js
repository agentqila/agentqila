// Tab stories (plan 2026-11-08-every-page-tells-a-story): the one-sentence story and the one action of a Safety tab, shown in a
// tooltip beside the page title (components/ds/StoryTip). Pure. Every figure comes from the read the page already made; nothing is
// invented, and a missing figure is left out of the sentence, not shown as zero.
// A story is {text, basis: 'measured' | 'estimated', action: {label, to} | {label, select} | null}.

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v.toLocaleString('en-US') : null)
const plural = (n, one, many) => (n === 1 ? one : many)

/** Tool decisions: how many calls were decided, how many refused, which tool was refused most. `m` = decisionsModel(). */
export function toolDecisionsStory(m) {
  if (!m) return null
  if (m.empty) return { text: 'No tool decisions were recorded in this range, so there is nothing to review yet.', basis: 'measured', action: null }
  const refusedBy = new Map()
  for (const t of m.tools || []) if (t.refused) refusedBy.set(t.tool, (refusedBy.get(t.tool) || 0) + t.n)
  const top = [...refusedBy.entries()].sort((a, b) => b[1] - a[1])[0] || null
  const parts = [`${num(m.total)} tool ${plural(m.total, 'call was', 'calls were')} decided`]
  const refused = (m.outcomes || []).filter((o) => o.refused).reduce((a, o) => a + o.n, 0)
  parts.push(refused ? `${num(refused)} refused${m.rate ? ` (${m.rate})` : ''} by the user, a rule or a hook` : 'none refused')
  if (m.failed) parts.push(`${num(m.failed)} ran and failed`)
  let text = `${parts.join('; ')}.`
  if (top) text += ` Refused most: ${top[0]} (${num(top[1])}).`
  const action = top
    ? { label: `Show decisions for ${top[0]}`, to: `/guard/tools?tool=${encodeURIComponent(top[0])}` }
    : { label: 'Open the runs', to: '/runs' }
  return { text, basis: 'measured', action }
}

/** Attachments: how many distinct files, how often they were included, how much of that was a resend. `m` = attachmentsModel(). */
export function attachmentsStory(m) {
  if (!m) return null
  if (m.empty) return { text: 'No file was uploaded or included in a request in this range.', basis: 'measured', action: null }
  const r = m.raw || {}
  const parts = []
  if (num(r.unique) !== null) parts.push(`${num(r.unique)} distinct ${plural(r.unique, 'file was', 'files were')} included in requests ${num(r.inclusions)} ${plural(r.inclusions, 'time', 'times')}`)
  if (m.repeatShare) parts.push(`${m.repeatShare} of those inclusions resent a file already sent`)
  let text = `${parts.join('; ')}.`
  if (r.repeatInclusions > 0) text += ' Every resend is paid for again in tokens.'
  const tokens = m.estimate && m.estimate.tokens
  if (tokens) text += ` About ${tokens} tokens (an estimate).`
  return { text, basis: tokens ? 'estimated' : 'measured', action: { label: 'Open the attachment rules', to: '/guard?tab=rules' } }
}

/** Approvals: what waits for a decision in the open view. `rows` = the requests, `backend` = the answer's backend, `view` = {id, label},
    `open` = the rows still open. The action selects the first open request on the page. */
export function approvalsStory({ backend, rows, view, open }) {
  if (backend && backend.connected === false) {
    return { text: 'No approvals backend is connected, so no request can arrive or be decided. Connect an approvals engine to start receiving them.', basis: 'measured', action: null }
  }
  const all = Array.isArray(rows) ? rows : []
  const label = view && view.label ? view.label : 'this view'
  if (!all.length) return { text: `No request is listed in "${label}".`, basis: 'measured', action: null }
  const o = Array.isArray(open) ? open : []
  if (!o.length) return { text: `${num(all.length)} ${plural(all.length, 'request', 'requests')} in "${label}", none open: nothing waits for a decision.`, basis: 'measured', action: null }
  return {
    text: `${num(o.length)} of ${num(all.length)} ${plural(all.length, 'request', 'requests')} in "${label}" ${plural(o.length, 'is', 'are')} open and waiting for a decision.`,
    basis: 'measured',
    action: { label: 'Review the first open request', select: o[0].id },
  }
}

const compact = (v) => {
  if (typeof v !== 'number' || !Number.isFinite(v)) return null
  const a = Math.abs(v)
  if (a >= 1e9) return `${(v / 1e9).toFixed(1)}B`
  if (a >= 1e6) return `${(v / 1e6).toFixed(1)}M`
  if (a >= 1e4) return `${(v / 1e3).toFixed(0)}K`
  return v.toLocaleString('en-US')
}
const usd = (v) => (typeof v === 'number' && Number.isFinite(v) ? `$${v.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : null)
const secs = (ms) => (typeof ms === 'number' && Number.isFinite(ms) ? (ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${Math.round(ms)} ms`) : null)

/** Cost > Limits: tokens in the window, the biggest source, and whether any limit stands. `d` = GET /api/budget. */
export function limitsStory(d) {
  if (!d || typeof d !== 'object' || typeof d.total_tokens !== 'number') return null
  const top = (Array.isArray(d.by_source) ? d.by_source : [])[0] || null
  const win = d.window ? ` in the last ${d.window}` : ''
  let text = `${compact(d.total_tokens)} tokens were sent${win}`
  if (top && top.source_type) text += `; ${top.source_type} is the biggest source${typeof top.pct === 'number' ? ` (${top.pct}%)` : ''}`
  text += '.'
  const limits = Object.keys(d.limits || {}).length
  const alerts = Array.isArray(d.alerts) ? d.alerts.length : 0
  text += limits
    ? ` ${limits} agent ${plural(limits, 'limit is', 'limits are')} set${alerts ? `, ${alerts} ${plural(alerts, 'alert', 'alerts')} raised` : ''}.`
    : ' No token limit is set, so nothing here stops a run whose token use keeps growing.'
  return { text, basis: 'measured', action: { label: limits ? 'Review the limits' : 'Set a limit', to: '/admin/budgets' } }
}

/** Cost > By agent: spend, agents, runs and what the prompt cache saved. `t` = totals of GET /api/agent-analytics, `hours` = its window. */
export function agentsStory(t, hours) {
  if (!t || typeof t !== 'object') return null
  const spend = usd(t.llm_cost)
  if (spend === null && !t.runs) return { text: 'No agent run was recorded in this window.', basis: 'measured', action: null }
  const win = hours ? ` in the last ${hours >= 48 && hours % 24 === 0 ? `${hours / 24} days` : `${hours} h`}` : ''
  const who = t.unique_agents ? ` across ${num(t.unique_agents)} ${plural(t.unique_agents, 'agent', 'agents')}` : ''
  let text = `${spend ? `${spend} of model spend` : `${num(t.runs)} runs`}${who}${win}.`
  if (spend && t.runs) text += ` ${num(t.runs)} ${plural(t.runs, 'run', 'runs')} in all.`
  const saved = usd(t.cache_savings)
  if (saved && t.cache_savings > 0) text += ` The prompt cache saved about ${saved}${typeof t.cache_savings_pct === 'number' ? ` (${t.cache_savings_pct}%)` : ''}.`
  return { text, basis: t.llm_cost_approximate ? 'estimated' : 'measured', action: { label: "Open an agent's runs", to: '/runs' } }
}

/** Quality > Reliability: is the path to the model working. `d` = GET /api/reliability. */
export function reliabilityStory(d) {
  if (!d || typeof d !== 'object' || typeof d.requests !== 'number') return null
  if (!d.requests) return { text: 'No request went to a model in this range.', basis: 'measured', action: null }
  const kinds = [['stream_failed', 'stream failure', 'stream failures'], ['unreachable', 'unreachable', 'unreachable'], ['rate_limited', 'rate limited', 'rate limited'], ['server_errors', 'server error', 'server errors'], ['client_errors', 'client error', 'client errors']]
    .filter(([k]) => d[k] > 0).map(([k, one, many]) => `${num(d[k])} ${plural(d[k], one, many)}`)
  let text = `${num(d.requests)} ${plural(d.requests, 'request', 'requests')}; ${d.ok_pct}% succeeded.`
  if (d.failed > 0) text += ` ${num(d.failed)} failed${kinds.length ? ` (${kinds.join(', ')})` : ''}.`
  const t = d.timing || {}
  if (secs(t.upstream_p50_ms) && secs(t.upstream_p95_ms)) text += ` Provider time: median ${secs(t.upstream_p50_ms)}, 95th percentile ${secs(t.upstream_p95_ms)}.`
  return { text, basis: t.approximate ? 'estimated' : 'measured', action: d.failed > 0 ? { label: 'Open the runs behind the errors', to: '/runs' } : null }
}

/** Quality > Datasets: what exists to run offline checks on. `list` = GET /api/datasets. */
export function datasetsStory(list) {
  if (!Array.isArray(list)) return null
  if (!list.length) return { text: 'No dataset exists yet, so no offline check can run. Create one with New Dataset, from real runs or uploaded rows.', basis: 'measured', action: null }
  return { text: `${num(list.length)} ${plural(list.length, 'dataset is', 'datasets are')} available for offline checks. Run one to compare setups on the same rows.`, basis: 'measured', action: null }
}

/** Cost > Savings: what compression removed. `c` = the `compression` block of GET /api/overview (tokens_saved, usd_saved, pct_of_input). */
export function savingsStory(c) {
  if (!c || typeof c !== 'object' || typeof c.tokens_saved !== 'number') return null
  if (!c.tokens_saved) return { text: 'Compression removed nothing in this range, so no tokens were saved.', basis: 'measured', action: { label: 'Turn on a strategy', to: '/settings/configuration' } }
  let text = `${compact(c.tokens_saved)} tokens were removed before the model saw them`
  if (typeof c.pct_of_input === 'number') text += ` (${c.pct_of_input}% of the input)`
  const dollars = usd(c.usd_saved)
  text += dollars ? `, about ${dollars} saved.` : '.'
  return { text, basis: dollars ? 'estimated' : 'measured', action: { label: 'Turn on a strategy', to: '/settings/configuration' } }
}

/** Cost > By model: calls, spend, the model that takes the most, and the least reliable one. `d` = GET /api/models/summary. */
export function modelsStory(d) {
  if (!d || typeof d !== 'object' || !Array.isArray(d.models)) return null
  const ms = d.models
  const win = d.range ? ` in the last ${d.range}` : ''
  if (!ms.length) return { text: `No model answered a call${win}.`, basis: 'measured', action: null }
  const calls = ms.reduce((a, m) => a + (m.calls || 0), 0)
  const cost = ms.reduce((a, m) => a + (m.cost || 0), 0)
  const top = [...ms].sort((a, b) => (b.cost || 0) - (a.cost || 0))[0]
  let text = `${num(ms.length)} ${plural(ms.length, 'model', 'models')} answered ${num(calls)} ${plural(calls, 'call', 'calls')}${win}, costing ${usd(cost)}.`
  if (top && typeof top.spend_share === 'number') text += ` ${top.model} takes ${Math.round(top.spend_share * 100)}% of the spend.`
  const worst = ms.filter((m) => m.failed_calls > 0).sort((a, b) => (b.failure_rate || 0) - (a.failure_rate || 0))[0]
  if (worst) text += ` Least reliable: ${worst.model}, ${num(worst.failed_calls)} of ${num(worst.calls)} calls failed.`
  return { text, basis: ms.some((m) => m.cost_approximate) ? 'estimated' : 'measured', action: { label: 'Compare two models', to: '/cost/models' } }
}

/** Cost > Combined view: spend with what guard stopped. `t` = totals of GET /api/agent-analytics (30 days), `s` = GET /api/safety. */
export function combinedStory(t, s) {
  if (!t || typeof t !== 'object') return null
  const spend = usd(t.llm_cost)
  if (spend === null) return null
  let text = `${spend} of model spend in the last 30 days.`
  const blocks = s && typeof s.blocks === 'number' ? s.blocks : null
  if (blocks !== null) text += ` Guard blocked ${num(blocks)} ${plural(blocks, 'action', 'actions')}`
  if (s && typeof s.total_pii === 'number') text += `${blocks !== null ? ';' : ' Guard found'} ${num(s.total_pii)} personal-data ${plural(s.total_pii, 'finding', 'findings')}`
  if (s && typeof s.total_secrets === 'number') text += ` and ${num(s.total_secrets)} ${plural(s.total_secrets, 'secret', 'secrets')}`
  if (blocks !== null || (s && typeof s.total_pii === 'number')) text += '.'
  return { text, basis: t.llm_cost_approximate ? 'estimated' : 'measured', action: { label: 'Open what guard stopped', to: '/guard' } }
}

/** Quality > Checks: calls scored and the heuristic quality score. `s` = GET /api/stats. The score is a heuristic estimate, never an accuracy figure. */
export function checksStory(s) {
  if (!s || typeof s !== 'object' || typeof s.total_calls !== 'number') return null
  if (!s.total_calls) return { text: 'No call has been scored yet.', basis: 'measured', action: null }
  let text = `${num(s.total_calls)} ${plural(s.total_calls, 'call was', 'calls were')} scored`
  if (typeof s.avg_quality === 'number') text += `; the average heuristic quality score is ${s.avg_quality.toFixed(2)} (an estimate, not a measure of accuracy)`
  text += '.'
  if (typeof s.total_blocked === 'number') text += ` ${num(s.total_blocked)} ${plural(s.total_blocked, 'was', 'were')} blocked`
  if (typeof s.total_pii === 'number') text += `${typeof s.total_blocked === 'number' ? ' and' : ''} ${num(s.total_pii)} personal-data ${plural(s.total_pii, 'finding was', 'findings were')} found`
  if (typeof s.total_blocked === 'number' || typeof s.total_pii === 'number') text += '.'
  return { text, basis: 'estimated', action: { label: 'Compare a good run with a failing one', to: '/offline-eval/runs' } }
}

/** Quality > Compare setups: the A/B tests recorded. `list` = GET /api/ab-tests. */
export function abTestsStory(list) {
  if (!Array.isArray(list)) return null
  if (!list.length) return { text: 'No A/B test has been recorded, so there is nothing to compare yet. Run a test to see two setups side by side on the same prompts.', basis: 'measured', action: null }
  return { text: `${num(list.length)} A/B ${plural(list.length, 'test is', 'tests are')} recorded. Open one to see which setup won and by how much.`, basis: 'measured', action: null }
}

/** Quality > Compare runs: compressed (A) against passthrough (B) token use. `d` = GET /api/ab/summary; savings_pct is null without B runs. */
export function abCompareStory(d) {
  if (!d || typeof d !== 'object') return null
  if (d.savings_pct == null || !d.b_total_tokens) {
    return { text: 'No run used the passthrough (B) variant in the last 24 hours, so there is nothing to compare the compressed (A) runs with.', basis: 'measured', action: null }
  }
  const verdict = d.savings_pct > 0 ? `the compressed variant used ${d.savings_pct}% fewer output tokens`
    : d.savings_pct < 0 ? `the compressed variant used ${Math.abs(d.savings_pct)}% more output tokens` : 'both variants used the same output tokens'
  return { text: `A used ${compact(d.a_total_tokens)} output tokens and B used ${compact(d.b_total_tokens)}: ${verdict} (last 24 hours).`, basis: 'measured', action: null }
}
