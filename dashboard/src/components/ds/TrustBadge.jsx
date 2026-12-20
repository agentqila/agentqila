import { trustView } from '../../ds/trustLabels'

// The one badge that says how far a number can be trusted (proxy observed, client reported, estimated, ...). The label and
// its reason come from the server's `trust` object (decided in Rust); nothing is computed here. Hover or focus for the reason.
// `compact` shows a short mark in a table cell. Renders nothing when the payload carries no label.
export default function TrustBadge({ trust, compact = false }) {
  const v = trustView(trust)
  if (!v) return null
  return (
    <span className={`inline-block ml-1 px-1 rounded border cc-text-label leading-4 align-middle font-mono cursor-help ${v.cls}`}
      data-testid="trust-badge" data-trust={v.label} title={v.tip} tabIndex={0} aria-label={v.tip}>
      {compact ? v.mark : v.short}
    </span>
  )
}
