// The Runs hub's story per tab (plan 2026-11-08-every-page-tells-a-story, slice S2, Appendix A), from the one read the hub
// already makes (GET /api/runs?since=24h). Pure. null when the tab has no story of its own from that data: the hub headline
// (ds/hubHeadlines.runsHeadline) is shown instead.
import { listFor } from './entityLinks.js'

const n = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : 0)
const score = (r) => n(r.guard_blocks) * 1000 + n(r.guard_warnings) * 10 + n(r.total_warnings)
const plural = (k, w) => `${k} ${w}${k === 1 ? '' : 's'}`

/** {text, tone, basis, entity} for a Runs tab; entity = the run the primary action opens. */
export function runsTabStory(tab, data) {
  const runs = data && Array.isArray(data.runs) ? data.runs.filter((r) => r && r.run_id) : []
  if (!runs.length) return null
  const cap = runs.length >= 500 ? ' (the newest 500)' : ''
  const flagged = runs.filter((r) => score(r) > 0)
  if (tab === 'list') {
    if (!flagged.length) return { text: `${plural(runs.length, 'run')} in the last 24 hours${cap}, none with a warning or a guard stop.`, tone: 'ok', basis: 'measured', entity: null }
    const worst = flagged.slice().sort((a, b) => score(b) - score(a))[0]
    const by = {}
    for (const r of flagged) by[r.client || 'unknown client'] = (by[r.client || 'unknown client'] || 0) + 1
    const [top, k] = Object.entries(by).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0]
    return { text: `${flagged.length} of ${runs.length} runs in the last 24 hours${cap} had a warning or a guard stop; ${k} in ${top}.`, tone: 'warn', basis: 'measured', entity: { kind: 'run', id: worst.run_id } }
  }
  if (tab === 'heatmap') {
    const hours = {}
    // the viewer's local hour, as the heatmap page labels its columns (RunsHeatmap colLabel)
    for (const r of runs) { const t = Date.parse(r.started_at || ''); if (Number.isFinite(t)) { const h = String(new Date(t).getHours()).padStart(2, '0'); (hours[h] = hours[h] || []).push(r) } }
    const best = Object.entries(hours).sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))[0]
    if (!best) return null
    const f = best[1].filter((r) => score(r) > 0).length
    return { text: `Busiest hour ${best[0]}:00: ${plural(best[1].length, 'run')}, ${f} with a warning or a guard stop.`, tone: f ? 'warn' : 'plain', basis: 'measured', entity: null, to: listFor('runs', { ids: best[1].map((r) => r.run_id).slice(0, 50).join(',') }) }
  }
  if (tab === 'topology') {
    // GET /api/runs lists root runs only, each with its `subagents` count (server.query_runs)
    const subs = runs.reduce((k, r) => k + n(r.subagents), 0)
    if (!subs) return { text: `${plural(runs.length, 'root run')}, no sub-agents.`, tone: 'plain', basis: 'measured', entity: null }
    const most = runs.slice().sort((a, b) => n(b.subagents) - n(a.subagents))[0]
    return { text: `${plural(runs.length, 'root run')} started ${plural(subs, 'sub-agent run')}; most delegated: ${plural(n(most.subagents), 'sub-agent')}.`, tone: 'plain', basis: 'measured', entity: { kind: 'run', id: most.run_id, tab: 'topology' } }
  }
  return null
}

/** The primary action label of each Runs tab (Appendix A); the target comes from runsTabStory().entity or the tab itself. */
export const RUNS_TAB_ACTION = {
  list: 'Open the worst run',
  heatmap: 'Open runs in the busiest hour',
  topology: 'Open the most delegated run',
  lineage: 'Open the lineage of the newest run',
  traces: 'Open the slowest trace',
  explore: 'Open the newest run',
}
