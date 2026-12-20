import EmptyState from './EmptyState'
import { useOnboarding } from './Onboarding'
import { useWsTo } from './useHubBase'
import { noTrafficYet, FIRST_RUN_TEXT } from '../../ds/firstRun'

/** The header of a hub: before the install has any traffic, ONE shared empty state (what this page will show, and a Connect an agent action)
 *  instead of the headline, which would otherwise say "Guard fired no rule" in a healthy tone about an install that has seen nothing.
 *  `page`: runs | safety | cost | quality | incidents. `children`: the normal header, drawn once traffic exists (or the checklist cannot be read). */
export default function FirstRunEmpty({ page, children }) {
  const { data } = useOnboarding()
  const ws = useWsTo()
  if (!noTrafficYet(data)) return children
  const t = FIRST_RUN_TEXT[page]
  return <EmptyState testid={`first-run-${page}`} title={t.title} body={t.body} action={{ label: 'Connect an agent', to: ws('/connect') }} />
}
