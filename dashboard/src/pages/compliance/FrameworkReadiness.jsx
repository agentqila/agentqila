import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiFetch } from '../../api'
import { compactSummary } from '../../ds/frameworksView'

// A compact readiness summary on the Compliance page: each enabled framework, the percentage ready and how many controls are not compliant.
// It renders nothing when the feature is off, the caller is not an administrator, or no framework is enabled: the full page is
// Admin > Compliance frameworks. Readiness against the controls we can check; not a certification.
export function FrameworkReadinessView({ rows, to }) {
  if (!rows || !rows.length) return null
  return (
    <section className="rounded-xl border border-cc-border p-3 space-y-2" aria-label="Compliance framework readiness" data-testid="framework-readiness">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <h3 className="text-sm font-semibold text-gray-300">Framework readiness</h3>
        <Link to={to} className="text-xs text-cyan-300 hover:text-cyan-200">Open Compliance frameworks</Link>
      </div>
      <ul className="flex gap-4 flex-wrap text-xs text-gray-300">
        {rows.map(r => (
          <li key={r.id} data-testid={`readiness-${r.id}`}>
            <span className="font-semibold text-gray-100">{r.name}</span>{': '}
            {r.scanned ? <>{r.pct}% ready, {r.notCompliant} not compliant</> : 'not scanned yet'}
          </li>
        ))}
      </ul>
      <p className="text-xs text-gray-500">Readiness against the controls we can check; not a certification or legal advice.</p>
    </section>
  )
}

export default function FrameworkReadiness({ to = '/account/compliance-frameworks' }) {
  const [rows, setRows] = useState([])
  useEffect(() => {
    let live = true
    apiFetch('/api/compliance/frameworks', { keepSession: true })
      .then(r => (r.ok ? r.json() : null))
      .then(b => { if (live && b) setRows(compactSummary(b)) })
      .catch(() => {})
    return () => { live = false }
  }, [])
  return <FrameworkReadinessView rows={rows} to={to} />
}
