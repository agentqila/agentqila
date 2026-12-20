/* Delegation tree figures (pure, no React): the words for one run's sub-agent tree, its cost and its time. Figures are
   the server's (GET /api/runs/{id}/delegation, computed in Rust); this file only shapes and words them. An unknown
   figure is "—", never 0. The ways an answer can be partial are separate notes (never one "truncated"):
   `truncated` (nodes beyond the cap are not shown), `redone_partial` (the agent-span cap cut what "redone" is judged
   on, so redo flags may be incomplete), `roots_dropped` (whole families the summary cap left out) and
   `redacted_descendants` (another workspace's sub-agents, left out). */

import { fmtMoney } from './format.js'
import { fmtDur, shares } from './timeUse.js'

export const UNKNOWN = '—'
export const NO_SUBAGENTS = 'no sub-agents used'
/** Costs come from the price table applied to recorded token counts: estimates, not invoices. */
export const COST_FOOTNOTE = 'Costs are estimated from the price table and the recorded tokens.'

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])

/** USD -> '$0.42' / '<$0.01'; "—" when not a number. */
export function fmtCost(v) {
  return isNum(v) ? fmtMoney(v) : UNKNOWN
}

/** A whole-percent share of a 0..1 fraction; "—" when null / not a number. */
export function pct(v) { return isNum(v) ? `${Math.round(v * 100)}%` : UNKNOWN }

/** One node's time: '3m 10s (model 60% / tools 25% / idle 15%)'. The wall time alone when the split is not available,
 *  "—" when the node has no time use at all (self_time null: the server could not compute it, which is not 0). A
 *  still-running node says so. */
export function timeText(selfTime) {
  const t = selfTime
  if (!t || !isNum(t.wall_ms)) return UNKNOWN
  const base = fmtDur(t.wall_ms) + (t.running ? ' (running)' : '')
  if (![t.model_ms, t.tool_ms, t.idle_ms].every(isNum) || t.model_ms + t.tool_ms + t.idle_ms <= 0) return base
  const s = shares(t.model_ms, t.tool_ms, t.idle_ms)
  return `${base} (model ${s.model}% / tools ${s.tools}% / idle ${s.idle}%)`
}

/** A node's line: '$0.42 · 3m 10s (model 60% / tools 25% / idle 15%)'. Cost is the node's OWN model calls. */
export function nodeLine(node) {
  const n = node || {}
  return `${fmtCost(n.self_cost_usd)} · ${timeText(n.self_time)}`
}

/** 3 -> '3 in parallel'. */
export function parallelLabel(width) { return `${width} in parallel` }

/** Every parallel group in the tree, as labels (widest first). */
export function parallelGroups(root) {
  const out = []
  const walk = n => { arr(n && n.parallel_groups).forEach(w => out.push(w)); arr(n && n.children).forEach(walk) }
  walk(root)
  return out.sort((a, b) => b - a).map(parallelLabel)
}

/** 0.38 -> 'orchestrator 38% of cost'; "—" when the family cost is 0 (the share is null). */
export function orchestratorText(share) {
  return `orchestrator ${pct(share)} of cost`
}

/** Every node, depth first. */
export function flatten(root) {
  const out = []
  const walk = n => { if (n) { out.push(n); arr(n.children).forEach(walk) } }
  walk(root)
  return out
}

/** {run_id: line} for the map's cards. */
export function figuresByRun(d) {
  const m = {}
  flatten(d && d.root).forEach(n => { m[n.run_id] = nodeLine(n) })
  return m
}

/** The sub-agents' share of the family cost: 1 - orchestrator share; null when unknown. */
export function subagentShare(d) {
  return d && isNum(d.orchestrator_share) ? 1 - d.orchestrator_share : null
}

/** Headline (D38): '4 sub-agents (3 in parallel) cost 62% of this run; plan 3/5 done'. A run with no sub-agents is
 *  'no sub-agents used'. `plan` (the /plan root body) and `planText` (planPanel.planClause) add the plan clause. */
export function headline(d, plan, planText) {
  if (!d || d.available === false) return ''
  const n = Number(d.subagents) || 0
  let s
  if (n === 0) s = NO_SUBAGENTS
  else {
    const par = parallelGroups(d.root)
    s = `${n} sub-agent${n === 1 ? '' : 's'}${par.length ? ` (${par[0]})` : ''} cost ${pct(subagentShare(d))} of this run`
  }
  const p = planText ? planText(plan) : ''
  return p ? `${s}; ${p}` : s
}

/** The partial-answer notes of a delegation / plan / summary body, one per cause. */
export function coverageNotes(d) {
  const x = d || {}
  const out = []
  if (x.truncated) out.push({ code: 'truncated', text: `only the first ${x.node_cap || 'capped number of'} runs are shown; the rest of this family is not in the tree` })
  if (x.roots_dropped > 0) out.push({ code: 'roots_dropped', text: `${x.roots_dropped} whole famil${x.roots_dropped === 1 ? 'y' : 'ies'} left out because the node cap would have cut inside them` })
  if (x.redone_partial) out.push({ code: 'redone_partial', text: 'redo flags may be incomplete: the agent-span cap cut what "redone" is judged on (no run is missing)' })
  if (x.redacted_descendants > 0) out.push({ code: 'redacted', text: `${x.redacted_descendants} ${x.redacted_note || 'sub-agents attributed to another workspace, left out together with their subtrees'}` })
  return out
}

/** Shape notes (counts only): orphans and over-deep runs. */
export function shapeNotes(d) {
  const out = []
  if (d && d.orphans > 0) out.push(`${d.orphans} run${d.orphans === 1 ? '' : 's'} with a missing parent attached to the root`)
  if (d && d.truncated_nodes > 0) out.push(`${d.truncated_nodes} run${d.truncated_nodes === 1 ? '' : 's'} below the depth limit left out`)
  return out
}

/** Fewest runs of a sub-agent type for a verdict (Rust MIN_RUNS_FOR_VERDICT). */
export const MIN_TYPE_RUNS = 5

/** The types table: one row per sub-agent type; under MIN_TYPE_RUNS runs the verdict is "too few runs", never a flag. */
export function typeRows(types) {
  return arr(types).map(t => ({
    key: t.label, label: t.label || '(unlabelled)', runs: t.runs,
    cost: fmtCost(t.median_cost), total: fmtCost(t.total_cost),
    wall: isNum(t.median_wall_ms) ? fmtDur(t.median_wall_ms) : UNKNOWN,
    errors: isNum(t.tool_error_rate) ? t.tool_error_rate.toFixed(2) : UNKNOWN,
    redo: pct(t.redo_rate),
    verdict: t.runs < MIN_TYPE_RUNS ? 'too few runs' : t.flag === 'costly_for_results' ? 'costly for the results it gave' : '—',
  }))
}

/** Per-client rows of the summary: shape and plan figures; a figure the server could not give is "—" (planned share
 *  carries the server's "not recorded" note while the recorder is off). */
export function summaryColumns(d) {
  return Object.entries((d && d.per_client) || {}).map(([key, c]) => ({
    key, label: key,
    rows: [
      ['Runs', String(c.runs)],
      ['Runs that used sub-agents', String(c.delegating_runs)],
      ['Median depth', isNum(c.median_depth) ? String(c.median_depth) : UNKNOWN],
      ['Median widest fan-out', isNum(c.median_fan_out) ? String(c.median_fan_out) : UNKNOWN],
      ['Share of sub-agent time run serially', pct(c.serial_share)],
      ['Orchestrator share of cost', pct(c.orchestrator_share)],
      ['Runs with a plan', isNum(c.planned_share) ? pct(c.planned_share) : `${UNKNOWN} (${c.planned_share_note || 'not recorded'})`],
      ['Median plan completion', pct(c.median_completion)],
      ['Re-plans per planned run', isNum(c.replans_per_run) ? c.replans_per_run.toFixed(1) : UNKNOWN],
    ],
  }))
}

/** One-line headline of the summary: '12 of 40 runs used sub-agents'. '' without runs. */
export function summaryHeadline(d) {
  const cols = Object.values((d && d.per_client) || {})
  const runs = cols.reduce((s, c) => s + (c.runs || 0), 0)
  if (!runs) return ''
  const deleg = cols.reduce((s, c) => s + (c.delegating_runs || 0), 0)
  return `${deleg} of ${runs} run${runs === 1 ? '' : 's'} used sub-agents`
}
