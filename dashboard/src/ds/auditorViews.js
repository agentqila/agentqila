// Audit page tabs and the Decisions tab's view models (E1b auditor views). Pure: the server filters to the caller's
// scope and answers content-free rows; these only shape them.

export const AUDIT_TABS = [{ id: 'log', label: 'Log' }, { id: 'decisions', label: 'Decisions' }]

export function pickAuditTab(wanted) {
  return AUDIT_TABS.some(t => t.id === wanted) ? wanted : 'log'
}

export function configRows(answer) {
  return (answer?.rows || []).map(r => ({ id: r.id, at: r.at, action: r.action, resource: r.resource_id || '—', actor: r.actor }))
}

export function wouldDenyRows(answer) {
  return (answer?.rows || []).map(r => ({ key: `${r.workspace_id}|${r.application_id}|${r.tool}|${r.reason}`,
    workspace: r.workspace_id, application: r.application_id, tool: r.tool, reason: r.reason || '—', count: Number(r.count) || 0,
    lastSeen: r.last_seen || '' }))
}

export function evidenceRows(answer) {
  if (!answer || answer.available === false) return null
  return (answer.rows || []).map(r => ({ key: `${r.workspace_id}|${r.status}`, workspace: r.workspace_id, status: r.status,
    runs: Number(r.runs) || 0, lastFinished: r.last_finished || '' }))
}
