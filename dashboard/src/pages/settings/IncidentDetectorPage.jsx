import React from 'react'
import { Link } from 'react-router-dom'
import PageFrame from '../../components/ds/PageFrame'
import IncidentDetectorSettings from '../../components/ds/IncidentDetectorSettings'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import { readDetectorStatus } from '../../ds/incidentsBoard'

/* Admin console > Platform settings > Incident detector: turn the detector on, how often it checks, where it alerts. It was a section of the
   Incidents page; the Incidents page keeps a one-line state and a link here. The status read is GET /api/anomaly/status, the settings
   are the instance settings (the editor refuses anyone but an organisation admin). */
export function IncidentDetectorPageView({ status, onChanged, onRetry, incidentsTo = '/incidents' }) {
  return (
    <div className="space-y-4 max-w-3xl" data-testid="incident-detector-page">
      <PageFrame heading={<h1 className="text-lg font-bold text-white">Incident detector</h1>}
        about={<>The detector watches the measures of this install against their own history and opens an incident when one moves far outside it. Incidents are reviewed on the <Link to={incidentsTo} className="text-cyan-300 hover:underline" data-testid="detector-incidents-link">Incidents page</Link>.</>} />
      <IncidentDetectorSettings status={status} onChanged={onChanged} onRetry={onRetry} />
    </div>
  )
}

export default function IncidentDetectorPage() {
  const [status, reload] = useLoad(() => readDetectorStatus(fetchJson), [])
  return <IncidentDetectorPageView status={status.loading ? null : status.data} onChanged={reload} onRetry={reload} />
}
