import { sharedOnlyCopy } from '../../ds/workspaceMode'
import EmptyState from './EmptyState'

// The one empty state for a page whose backend is shared-only on this install. `code` is the server's refusal code
// (`code` / `reason` of the 404); the sentence is specific to it, never a blanket "available in shared mode".
// testid stays `account-unavailable` for the Account pages and callers can pass their own.
export default function SharedOnlyNotice({ code, reason, testid = 'account-unavailable', action }) {
  const copy = sharedOnlyCopy(code, reason)
  return (
    <div data-code={code || 'unknown'} data-testid="shared-only">
      <EmptyState testid={testid} title={copy.title}
        body={<><span>{copy.body}</span>{copy.how ? <span className="block mt-1 text-gray-500">{copy.how}</span> : null}</>}
        action={action} />
    </div>
  )
}
