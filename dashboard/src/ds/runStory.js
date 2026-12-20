// The run page's story (plan 2026-11-08-every-page-tells-a-story, slice S1): the headline from the run detail
// (GET /api/runs/{id}), the Why sentence of each run tab, and the page's primary action. Pure.
import { fmtUsd, fmtDuration, num } from '../runsShared.js'

const has = (v) => v !== undefined && v !== null && v !== ''
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`

/** {text, tone, basis} for the run page (any tab); null when the run recorded neither cost nor duration (the page then shows
    its no-data reason, never "$0.00 in 0s"). ctx.rootLabel names the root run when this one has a parent. */
export function runStory(tab, data, { rootLabel = '' } = {}) {
  const r = data && data.run
  if (!r || (!has(r.total_cost_usd) && !has(r.duration_s))) return null
  const parts = [`${r.status || 'Ran'}${has(r.duration_s) ? ` in ${fmtDuration(num(r.duration_s))}` : ''}${has(r.total_cost_usd) ? `, ${fmtUsd(r.total_cost_usd)}` : ''}`]
  const kids = Array.isArray(data.children) ? data.children.length : 0
  const shape = [plural(kids, 'sub-agent')]
  if (has(r.total_tool_calls)) shape.push(plural(num(r.total_tool_calls), 'tool call'))
  parts.push(shape.join(', '))
  parts.push(r.parent_run_id ? `root: ${rootLabel || 'unknown (parent not readable)'}` : 'this is the root run')
  const bad = /fail|error|stopp|block|no end/i.test(String(r.status || ''))
  const text = parts.join('; ')
  return { text: text.charAt(0).toUpperCase() + text.slice(1), tone: bad ? 'bad' : 'plain', basis: 'measured' }
}

/** Why each run tab matters (Appendix A of the plan). */
export const RUN_TAB_WHY = {
  overview: 'Where time and money went in this run, turn by turn and model by model.',
  timeline: 'The steps of the run in order, so the slow one stands out.',
  turns: 'The cost of each turn, so you can open the one that cost most.',
  heatmap: 'The hot parts of the run at a glance: where it spent tokens or time.',
  health: 'Errors, retries and incomplete streams: whether the run was flaky.',
  advisor: 'The cheapest fixes found for this run, with what each would save.',
  agents: 'The delegation shape: which sub-agents ran, in parallel or in series, and what they handed back.',
  topology: 'The shape of this run: which agents, tools and models called which.',
  trace: 'Every span of the run with timing, to debug one call.',
  spans: 'Each span of the run with size, latency and cost, and which spans each evaluation score used.',
  context: 'How big the context window got and how much compression removed.',
  lineage: 'Where the data in the prompts came from and whether sensitive data reached a model.',
  quality: 'How well the prompts of this run scored, how much compression kept of the meaning (retention), and which dimension is weak.',
  incidents: 'The incidents linked to this run or its subagents, with severity and status.',
  warnings: 'Safety: guard warnings and blocks in this run, and the rule that fired most.',
  cost: 'Where this run spent its money: the cost split, each turn, cache misses and what compression saved.',
}

/** The run page's primary action: Replay with another model (needs write). */
export function runAction(runId, { canWrite = false } = {}) {
  return { action: { label: 'Replay with another model', to: `/runs/${runId}/replay` }, allowed: !!canWrite, perm: 'write' }
}
