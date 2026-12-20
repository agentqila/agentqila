import { OBSERVED_ONLY_LABEL, OBSERVED_ONLY_TIP, isObservedOnly } from '../../ds/observedOnly'

/** The "Observed only" badge for a run or agent row (renders nothing for any other row). */
export default function ObservedOnlyBadge({ of }) {
  if (!isObservedOnly(of)) return null
  return <span className="px-1.5 rounded bg-amber-400/10 text-amber-200 cc-text-label font-semibold" title={OBSERVED_ONLY_TIP} data-testid="observed-only">{OBSERVED_ONLY_LABEL}</span>
}
