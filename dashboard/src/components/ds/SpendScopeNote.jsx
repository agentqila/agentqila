import React from 'react'
import { useStore } from '../../store'
import { currentWorkspace } from '../../api'
import { spendScopeNote } from '../../ds/spendScope'

// "Spend shown for the selected workspace: <name>" in shared mode (the spend endpoints are workspace-scoped there,
// unlike some tiles beside them); nothing in local mode. Shown beside, not instead of, the client scope note.
export default function SpendScopeNote({ className = 'text-[11px] text-gray-400' }) {
  const mode = useStore(s => s.catalogContext && s.catalogContext.mode)
  const summary = useStore(s => s.workspaceSummary)
  const workspaces = useStore(s => s.workspaces)
  const id = currentWorkspace()
  const ws = (summary && summary.id === id ? summary : null) || (workspaces || []).find(w => w.id === id) || null
  const note = spendScopeNote(mode, ws)
  return note ? <p className={className} data-testid="spend-scope-note">{note}</p> : null
}
