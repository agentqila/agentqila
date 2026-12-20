/* Visual vocabulary shared by the classic Agent Run span timeline and the run page's Timeline tab. */

export const SOURCE_COLORS = {
  system: '#06b6d4', tool: '#10b981', history: '#f59e0b',
  rag: '#a855f7', llm_call: '#ec4899', mcp: '#22d3ee',
  user: '#3b82f6', response: '#22d3ee', assistant: '#22d3ee',
  agent: '#f97316', a2a: '#f43f5e', memory: '#8b5cf6', file: '#78716c',
  embedding: '#0ea5e9', audio: '#d946ef', error: '#dc2626',
  memory_read: '#8b5cf6', memory_write: '#7c3aed',
  sub_agent: '#fb923c', callback: '#14b8a6',
}

/* Run timeline event kinds (runsShared.timelineKind) -> colour, icon and label. */
export const TIMELINE_KIND_STYLE = {
  tool_ok: { color: SOURCE_COLORS.tool, icon: '⚒', label: 'tool' },
  tool_error: { color: SOURCE_COLORS.error, icon: '✗', label: 'tool error' },
  tool_open: { color: SOURCE_COLORS.mcp, icon: '⏳', label: 'running' },
  tool_unknown: { color: '#898781', icon: '?', label: 'tool (error status not recorded)' },
  agent: { color: SOURCE_COLORS.agent, icon: '✦', label: 'agent' },
  request: { color: SOURCE_COLORS.llm_call, icon: '⇄', label: 'request' },
  handoff: { color: SOURCE_COLORS.history, icon: '↪', label: 'handoff' },
}

export function formatTimestamp(ts) {
  if (!ts) return ''
  const d = new Date(ts)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}.${String(d.getMilliseconds()).padStart(3, '0')}`
}
