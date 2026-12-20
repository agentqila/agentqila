// First run: nothing has been sent through the proxy yet. The server's onboarding checklist (GET /api/onboarding, Rust cc-policy::onboarding)
// decides: its `agent` step is done when a request arrived (detected) or a person marked it. This file only reads that answer. A failed or
// missing read is NOT "no traffic": the page then shows what it always showed, because we must not claim an empty install we could not check.
const arr = (x) => (Array.isArray(x) ? x : [])

/** True only when the checklist was read and its agent step is not done. */
export function noTrafficYet(onboarding) {
  if (!onboarding || onboarding.ok === false) return false
  const step = arr(onboarding.steps).find(s => s && s.id === 'agent')
  return !!step && step.state !== 'done'
}

/** The one-line explanation each page gives while the install has no traffic. */
export const FIRST_RUN_TEXT = {
  runs: { title: 'No runs yet', body: 'Every request an agent sends through AgentQila becomes a run here, with its cost, tools and warnings.' },
  safety: { title: 'Nothing to guard yet', body: 'Safety shows the rules that warned or blocked requests. It starts once an agent sends requests through the proxy.' },
  cost: { title: 'No spend recorded yet', body: 'Cost and savings are counted from the requests your agents send through the proxy.' },
  quality: { title: 'Nothing to score yet', body: 'Quality scores the requests your agents send through the proxy.' },
  incidents: { title: 'No incidents yet', body: 'Incidents are raised from your agents\' traffic, so there is nothing to watch until an agent is connected.' },
}
