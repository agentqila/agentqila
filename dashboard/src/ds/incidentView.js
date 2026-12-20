// Incident page: pure helpers. Incident records do not exist (no table, no endpoint), so a real incident never
// renders. For a run given as ?run=<id> the sections can be partly filled with data DERIVED from the run (guard
// firings, warnings, agents, tools); every derived block is labelled so. Nothing is invented.
import { num, arr } from '../runsShared.js'

export const INCIDENT_STATUSES = [
  { id: 'open', label: 'Open' }, { id: 'contained', label: 'Contained' }, { id: 'resolved', label: 'Resolved' },
]
export const STATUS_LEGEND = 'Open = still happening or not reviewed · Contained = stopped, not yet understood · Resolved = fixed and reviewed'
export const NO_RECORD_REASON = 'there are no incident records yet (nothing creates or stores an incident)'

/** The run id from ?run= (a uuid) or ''. */
export function runParam(v) {
  return typeof v === 'string' && /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(v) ? v.toLowerCase() : ''
}

const clock = (iso) => {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '' : d.toISOString().slice(11, 16)
}

/** Timeline rows from GET /api/runs/{id}/guard: [{t, at, kind, word, text}] oldest first. Words: Stop, Denied, Warning, Event. */
export function timelineFromGuard(guard) {
  const rows = arr(guard && guard.events).map((e) => {
    const stopped = e.kind === 'stopped'
    const word = stopped ? 'Stop' : e.action === 'block' ? 'Denied' : e.action === 'warn' ? 'Warning' : 'Event'
    const text = e.message || `${e.kind || 'guard'} ${e.action || ''}`.trim()
    return { at: e.created_at || '', t: clock(e.created_at), kind: stopped ? 'stop' : e.action === 'block' ? 'block' : e.action === 'warn' ? 'warn' : 'event', word, text }
  })
  return rows.sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : 0))
}

/** What the agent touched, derived from /agents and /tool-graph. -> [{kind: 'Agent'|'Tool'|'MCP server', name, detail}] */
export function touchedFromRun(agents, toolRows) {
  const out = []
  for (const a of arr(agents)) {
    out.push({ kind: 'Agent', name: a.name || a.agent_type || 'agent', detail: `${a.kind || 'agent'}${a.model ? `, model ${a.model}` : ''}${a.status ? `, ${a.status}` : ''}` })
  }
  const byTool = new Map()
  for (const r of arr(toolRows)) {
    if (r.group !== 'tool' && r.group !== 'server') continue
    const key = r.group === 'server' ? `s:${r.server}` : `t:${r.name}`
    const cur = byTool.get(key) || { kind: r.group === 'server' ? 'MCP server' : 'Tool', name: r.group === 'server' ? r.server : r.name, calls: 0, errors: 0 }
    cur.calls += num(r.calls)
    cur.errors += num(r.errors)
    byTool.set(key, cur)
  }
  for (const t of [...byTool.values()].sort((a, b) => b.calls - a.calls)) {
    out.push({ kind: t.kind, name: t.name, detail: `${t.calls} ${t.calls === 1 ? 'call' : 'calls'}${t.errors ? `, ${t.errors} failed` : ''}` })
  }
  return out
}

/** Header facts from the run record (GET /api/runs/{id}). Only what the run carries. */
export function headerFromRun(detail, guard) {
  const run = detail && detail.run
  if (!run) return null
  return {
    title: run.title || '',
    client: run.client || '',
    started: run.started_at || '',
    agent: run.agent_name || '',
    stopped: !!(guard && guard.stopped),
    warnings: num(guard && guard.warnings),
    blocks: num(guard && guard.blocks),
  }
}

/** The five recommended steps, with availability for this viewer. Each: {id, label, text, why, tone, confirm, to?, reason}
 *  reason '' = available (a link or a confirm), else why it is disabled. */
export function recommendedSteps({ role, runId }) {
  const admin = role === 'admin'
  const manage = (what) => (admin ? '' : `needs the manage privilege (admin) to ${what}`)
  return [
    { id: 'pause', label: 'Pause similar agents', tone: 'danger', confirm: true,
      text: 'Pause agents that share the same tool or source and the same grant',
      why: 'They could repeat this. Pause holds their next request; nothing is lost.',
      reason: 'there is no pause-by-agent endpoint and the agents sharing a tool are not recorded (debug hold works per run, from the Run page)' },
    { id: 'revoke', label: 'Revoke grant', tone: 'danger', confirm: true,
      text: 'Revoke the agent grant on the tool or source it should not have used',
      why: 'A grant on a source the agent had never used before this run is the usual cause.',
      reason: manage('revoke a grant') || 'an incident does not record which grant was involved, so there is nothing to revoke from here (revoke grants in the catalog)' },
    { id: 'rule', label: 'Add rule', tone: 'primary', confirm: false, to: '/guard',
      text: 'Add a guard rule that stops the same pattern in any namespace',
      why: 'Stops the same pattern in any namespace.',
      reason: manage('add a guard rule') },
    { id: 'fix', label: 'Test a fix', tone: 'primary', confirm: false, to: runId ? `/runs/${runId}/replay` : '',
      text: 'Replay this run with the rule in place',
      why: 'Creates a pending A/B Test. Open it in Evaluation, Experiment mode.',
      reason: runId ? '' : 'give a run (?run=<run id>) so there is a run to replay' },
    { id: 'export', label: 'Export report', tone: 'plain', confirm: false,
      text: 'Export an incident report (timeline, lineage, actions)',
      why: 'For the security owner. Contains metadata only.',
      reason: 'report export is not built (no incident record to export)' },
  ]
}

/** Section ids that always show 'No data available' without an incident record. */
export const INCIDENT_SECTIONS = ['happened', 'lineage', 'touched', 'blast', 'steps', 'log']
