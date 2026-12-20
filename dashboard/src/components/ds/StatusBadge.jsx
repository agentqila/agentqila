import { badgeTone } from '../../ds/badges'

const TONE_CLASS = { success: 'badge-success', warning: 'badge-warning', danger: 'badge-error', info: 'badge-info',
  neutral: 'badge-neutral' }

// A status chip (spec 8): active | archived | revoked | expired | expiring | disabled | pending; a tool's access:
// allowed | withheld (slice 2 spec 7.2).
export default function StatusBadge({ status, label }) {
  const text = label || (status ? status.charAt(0).toUpperCase() + status.slice(1) : '—')
  return <span className={`badge ${TONE_CLASS[badgeTone(status)]}`} data-status={status}>{text}</span>
}
