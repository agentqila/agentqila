// Pure helpers of Account > Workspace > Responses API (C3 R4 RA12 / RA15). Nothing here decides anything: the server
// validates the policy again (workspace_store.validate_responses_policy) and the proxy and the embedded runtime apply
// it. This words the two switches, turns the form into the body the API takes and back, and says what a switch means.

// The two switches, the value that means "refuse" for each, and what each choice does (server wording, RA12 / RA15).
export const SWITCHES = [
  {
    key: 'server_history',
    label: 'Refuse history the provider holds',
    off: 'allow',
    on: 'refuse',
    line: 'A request that continues a stored response (previous_response_id), uses a conversation, an item reference or a '
      + 'stored prompt makes the model read items the provider holds and AgentQila cannot inspect. Switched on, '
      + 'such a request is refused with 400 before it is forwarded, so clients must send their history in the request.',
  },
  {
    key: 'store',
    label: 'Do not let the provider store responses',
    off: 'allow',
    on: 'no_store',
    line: 'Switched on, a request that asks to store (store: true) is refused with 400, and one that does not say gets '
      + 'store: false added. Chained turns stop working, so clients must send history statelessly (reasoning models also '
      + 'need include: ["reasoning.encrypted_content"]).',
  },
]

export const BACKGROUND_NOTE = 'background: true is refused whatever these switches say: its output and usage arrive on later calls AgentQila may never see.'
export const SAVED_NOTE = 'Responses API policy saved; every proxy applies it within 2 s and an embedded app with its next policy bundle'

// The form is one boolean per switch (true = the restrictive choice).
export function formFromPolicy(policy) {
  const p = policy || {}
  const out = {}
  for (const s of SWITCHES) out[s.key] = p[s.key] === s.on
  return out
}

// The body the API takes: every switch spelled out.
export function policyFromForm(form) {
  const out = {}
  for (const s of SWITCHES) out[s.key] = form && form[s.key] ? s.on : s.off
  return out
}

export function isDirty(policy, form) {
  const a = policyFromForm(formFromPolicy(policy))
  const b = policyFromForm(form)
  return SWITCHES.some(s => a[s.key] !== b[s.key])
}

// One line saying what the saved policy does, for the summary under the switches.
export function summary(policy) {
  const f = formFromPolicy(policy)
  const parts = []
  if (f.server_history) parts.push('requests that rely on provider-held history are refused')
  if (f.store) parts.push('responses are not stored by the provider')
  return parts.length ? parts.join('; ') : 'both switches off: history and storage are the client\'s choice'
}
