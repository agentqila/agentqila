/* Which workspace the spend figures cover (pure). Since Task 5c the spend endpoints are workspace-scoped in shared
   mode while other tiles stay org-wide, so spend panels say so. Local single-user mode: no note. The `org` flag is for
   the later org toggle (a recorded follow-up; nothing sends scope=org yet). */

export const MAX_NAME = 40

/** The workspace's display name, truncated; '' when unknown (the raw id is never shown as a name). */
export function workspaceLabel(ws) {
  const n = ws && typeof ws.name === 'string' ? ws.name.trim() : ''
  if (!n) return ''
  return [...n].length > MAX_NAME ? [...n].slice(0, MAX_NAME - 1).join('') + '…' : n
}

export function spendScopeNote(mode, workspace, { org = false } = {}) {
  if (mode !== 'shared') return ''
  if (org) return 'Spend shown for the whole organisation'
  const name = workspaceLabel(workspace)
  return name ? `Spend shown for the selected workspace: ${name}` : 'Spend shown for the selected workspace'
}
