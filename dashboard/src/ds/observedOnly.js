// "Observed only": a run or agent seen after the fact from AWS traces (Bedrock Agents) or OpenTelemetry (AgentCore and other
// emitters). AgentQila did not sit in front of its model calls. The wording is fixed by the design spec
// (docs/superpowers/specs/2026-12-03-bedrock-agents-otlp-design.md, "Product wording"); do not reword it here.
export const OBSERVED_ONLY_LABEL = 'Observed only'
export const OBSERVED_ONLY_TIP = 'Seen after the fact from AWS traces or OpenTelemetry. AgentQila did not sit in front of these model calls, so it could not block, redact or compress them. Tool calls checked from your Bedrock action-group Lambda were governed.'
export const OBSERVE_ONLY_REASON = 'Observe-only source: model calls run outside AgentQila and cannot be blocked, redacted or compressed.'

/** True for a run or agent row the server marks `observe_only` (or whose mode is `observe_only`), or a run whose client label is
 *  the observe-only importer's (`bedrock_agent`, `otlp:<service>`). Never guessed from anything else. */
export function isObservedOnly(x) {
  if (!x || typeof x !== 'object') return false
  if (x.observe_only === true || x.mode === 'observe_only') return true
  return typeof x.client === 'string' && (x.client === 'bedrock_agent' || x.client.startsWith('otlp:'))
}
