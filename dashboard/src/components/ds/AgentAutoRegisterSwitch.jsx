import React from 'react'

// Workspace setting agents.auto_register (default off). When on, a known application may register a new agent ID without
// approval, but only if the process asks too (autowire register_agents="auto"). Admins see a switch; others read the state.
export default function AgentAutoRegisterSwitch({ enabled, canAct, busy, onChange }) {
  return <div className="text-xs text-gray-300" data-testid="agent-auto-register">
    <label className="inline-flex items-center gap-2">
      <input type="checkbox" checked={!!enabled} disabled={!canAct || busy} onChange={event => onChange(event.target.checked)} />
      <span>Let applications register new agents without approval</span>
    </label>
    <p className="text-gray-400">{enabled ? 'On: a process using register_agents="auto" is registered at once. A dismissed agent ID is never auto-registered.' : 'Off (default): every new agent ID waits for an administrator to approve it.'}{canAct ? '' : ' Only a workspace administrator can change this.'}</p>
  </div>
}
