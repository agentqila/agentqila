// Pure helpers for the Sub-agents view of the Runs heatmap. Input: the rows of GET /api/runs/heatmap?kind=subagents
// (sub-agent runs with parent_agent / parent_client). Output reuses heatGrid (ds/runsHeat.js): a row's group name is
// put in `client`, so the grid, measures and time axis are the ones of the Agents view.

export const KINDS = [{ id: 'agents', label: 'Agents' }, { id: 'subagents', label: 'Sub-agents' }]
export const KIND_KEY = 'cc.runsHeatmap.kind'
export const SUB_ROWS = [
  { id: 'sub', label: 'Sub-agents (name or type)' },
  { id: 'parent', label: 'Parent agents' },
  { id: 'run', label: 'Runs' },
]
export const UNNAMED = 'unnamed sub-agent'
export const NO_PARENT = 'no parent recorded'

export const normKind = v => (v === 'subagents' ? 'subagents' : 'agents')

/** The kind to show: the URL wins, then the remembered one, then Agents. `storage` is injectable (may throw or be null). */
export function resolveKind(urlKind, storage) {
  if (urlKind === 'agents' || urlKind === 'subagents') return urlKind
  try { return normKind(storage && storage.getItem(KIND_KEY)) } catch (e) { return 'agents' }
}
export function rememberKind(kind, storage) {
  try { if (storage) storage.setItem(KIND_KEY, normKind(kind)) } catch (e) { /* storage blocked: the URL still carries it */ }
}

/** Name of a sub-agent run: its agent name, else its agent type, else a stand-in. */
export const subName = run => String((run && (run.agent_name || run.agent_type)) || '').trim() || UNNAMED
/** Name of the parent agent that spawned it. */
export const parentName = run => String((run && (run.parent_agent || run.parent_client)) || '').trim() || NO_PARENT

const list = v => (Array.isArray(v) ? v : [])

/** Distinct parents with their run counts, busiest first. -> [{name, count}] */
export function parentsOf(runs) {
  const m = new Map()
  for (const r of list(runs)) m.set(parentName(r), (m.get(parentName(r)) || 0) + 1)
  return [...m].map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
}

/** Keep the runs of one parent ('' = all). */
export const filterParent = (runs, parent) => (parent ? list(runs).filter(r => parentName(r) === parent) : list(runs))

/** Runs shaped for heatGrid: `client` carries the row group (sub-agent name, or parent name when rows are parents). */
export function asHeatRuns(runs, rowBy) {
  return list(runs).map(r => ({ ...r, client: rowBy === 'parent' ? parentName(r) : subName(r) }))
}

/** Which parents spawned the runs of a heat row (by its label) -> sorted names. */
export function rowParents(runs, rowLabel, rowBy) {
  const set = new Set()
  for (const r of list(runs)) if ((rowBy === 'parent' ? parentName(r) : subName(r)) === rowLabel) set.add(parentName(r))
  return [...set].sort()
}

/** Text of the parent column: one name, or the first two and a count. */
export function parentCell(names) {
  if (!names.length) return NO_PARENT
  return names.length <= 2 ? names.join(', ') : `${names.slice(0, 2).join(', ')} +${names.length - 2}`
}

/** The runs of a cell (by id), in start order, for the drill-down list. */
export function cellRuns(runs, ids) {
  const want = new Set(ids || [])
  return list(runs).filter(r => want.has(r.run_id)).sort((a, b) => String(a.started_at).localeCompare(String(b.started_at)))
}

/** One-line headline for the sub-agent view. */
export function subHeadline(runs, winLabel) {
  const l = list(runs)
  if (!l.length) return ''
  const parents = parentsOf(l)
  const side = l.filter(r => r.side_call).length
  return `${l.length} sub-agent run${l.length === 1 ? '' : 's'} in the last ${winLabel}, spawned by ${parents.length} parent agent${parents.length === 1 ? '' : 's'}`
    + (parents.length ? ` (most by ${parents[0].name}, ${parents[0].count})` : '') + (side ? `; ${side} ${side === 1 ? 'is a side call' : 'are side calls'}, not delegations` : '') + '.'
}

export const EMPTY_TEXT = 'No sub-agent runs in this scope. Sub-agent rows come from Task or Agent tool spawns: when an agent hands work to a helper agent through that tool, the helper is recorded as its own run under the parent. Pick a longer range, widen to Overall, or use an agent that delegates.'
