/* Run page summary line, header meta and KPI sub-lines. Presentation only: every number and every severity comes
   from the API unchanged (guard counts, limits, cache fields); nothing here decides a threshold. */
import { arr, num, fmtUsd, fmtDuration, fmtModelsUsed } from '../runsShared.js'

const has = (v) => v !== null && v !== undefined && Number.isFinite(Number(v))
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`

/* Model names only ("sonnet-5-5, opus-5-5"); the per-model call counts go to modelsTitle (tooltip). */
export function modelNames(list, fallback) {
  const names = arr(list).map((m) => String(m && m.model ? m.model : '?').replace('claude-', ''))
  return names.length ? names.join(', ') : (fallback || '')
}
export function modelsTitle(list) {
  const s = fmtModelsUsed(list)
  return s ? `Models the run and its subagents called (calls): ${s}` : 'Models the run and its subagents called'
}

/* Dot colour from the guard state the API reported: blocked or stopped -> red, any warning -> amber, else neutral. */
export function statusTone(guard) {
  if (!guard) return 'neutral'
  if (num(guard.blocks) > 0 || guard.stopped) return 'red'
  if (num(guard.warnings) > 0) return 'amber'
  return 'neutral'
}

/* The one-sentence status as segments [{text, strong}]. Warnings / block / cache clauses appear only when the page
   has that data (guard loaded; cache fields present and non-zero). */
export function statusSegments(run, guard) {
  const r = run || {}
  const out = []
  const push = (text, strong = false) => out.push({ text, strong })
  push(fmtUsd(r.total_cost_usd), true)
  if (has(r.duration_s) && num(r.duration_s) > 0) { push(' over '); push(fmtDuration(r.duration_s), true) }
  push('.')
  if (guard) {
    const w = num(guard.warnings), b = num(guard.blocks)
    if (w > 0 || b > 0) {
      push(' '); push(plural(w, 'warning'), true)
      push(b > 0 ? `, ${plural(b, 'block')}${guard.stopped ? ', session stopped' : ''}.` : (guard.stopped ? ', session stopped.' : ', none blocking.'))
    } else push(guard.stopped ? ' No warnings, session stopped.' : ' No warnings.')
  }
  if (has(r.cache_misses) && num(r.cache_misses) > 0) {
    push(' Real cache misses: '); push(`${num(r.cache_misses)}${has(r.miss_cost_usd) ? ` (${fmtUsd(r.miss_cost_usd)})` : ''}`, true); push('.')
  }
  return out
}

/* "14x the $20 warn" from a limitScale result and the limit's formatted warn value; '' when not over warn. */
export function ratioShort(scale, warnText) {
  return scale ? `${scale.ratio}x the ${warnText} warn` : ''
}

/* The single warning group worth a line: a block group first, then the most repeated. null when none. */
export function topGroup(groups) {
  const g = arr(groups)
  if (!g.length) return null
  return g.slice().sort((a, b) => (b.action === 'block') - (a.action === 'block') || b.count - a.count)[0]
}
export function topGroupLine(g) {
  if (!g) return null
  return { block: g.action === 'block', title: g.title, count: g.count, predicted: !!g.predicted, last: g.last }
}

/* Compact token count for a tile: 135M, 1.2M, 387K, 950. */
export function fmtCompact(v) {
  const n = num(v)
  const trim = (x) => (x >= 100 ? String(Math.round(x)) : String(Math.round(x * 10) / 10))
  if (n >= 1e6) return `${trim(n / 1e6)}M`
  if (n >= 1e3) return `${trim(n / 1e3)}K`
  return String(Math.round(n))
}

/* KPI tiles: ONE short sub-line each, and the longer explanation kept as the tooltip. */
export function kpiSubs(run) {
  const r = run || {}
  const sub = Math.max(0, num(r.total_cost_usd) - num(r.cost_usd))
  const inTok = num(r.input_tokens) + num(r.cache_read_tokens) + num(r.cache_write_tokens)
  return {
    cost: { sub: `this agent ${fmtUsd(r.cost_usd)} · subagents ${fmtUsd(sub)}`, title: `this agent ${fmtUsd(r.cost_usd)}, subagents and side calls ${fmtUsd(sub)}` },
    requests: { sub: `${fmtCompact(inTok)} in · ${fmtCompact(r.output_tokens)} out`, title: 'Input includes cache reads and cache writes' },
    turns: { sub: plural(num(r.subagents), 'subagent') + (num(r.side_calls) ? ` · ${plural(num(r.side_calls), 'side call')}` : ''), title: '' },
    duration: { sub: 'first to last request', title: '' },
    misses: { sub: `${fmtUsd(r.miss_cost_usd)} on misses`, title: `${fmtUsd(r.miss_cost_usd)} spent on misses` },
    warnings: { sub: `${num(r.blocked)} blocked · ${num(r.errors)} errors`, title: '' },
  }
}
