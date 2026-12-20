/* Helpers shared by the Execution Trace page and the Agent Run AQ Pipeline tab. */
export const num = (v) => (typeof v === 'number' && isFinite(v) ? v : 0)
export const arr = (v) => (Array.isArray(v) ? v : [])

export const ACTION_COLOR = {
  applied: '#22d3ee',
  passed: '#10b981',
  skipped: '#6b7280',
  warned: '#f59e0b',
  blocked: '#ef4444',
  error: '#f43f5e',
}

/* Steps written by the span SDK (trace_step) or an OpenTelemetry exporter rather than by a pipeline stage. */
export const EXTERNAL_STEP_LABELS = { app: 'App step', llm_ext: 'External LLM call' }
export const componentLabel = (id) => EXTERNAL_STEP_LABELS[id] || id
/* The tokens cell of a step: an external call's tokens are what it was sent (never a saving). */
export function stepTokensText(s, fmt) {
  if (!s) return '-'
  if (s.component === 'llm_ext') return num(s.tokens_before) > 0 ? `${fmt(s.tokens_before)} in` : '-'
  return num(s.tokens_before) > num(s.tokens_after) ? `${fmt(s.tokens_before)} → ${fmt(s.tokens_after)}` : '-'
}
