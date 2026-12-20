import React from 'react'
import useLoad from './useLoad'
import { Pill, useIsAdmin } from './Wf'
import InstanceSettingEditor from '../../pages/settings/InstanceSettingEditor'
import { fetchJson } from '../../runsShared'
import { apiFetch } from '../../api'
import { saveInstanceSetting } from '../../ds/instanceSettings'
import { fmtTime } from '../../ds/incidentsBoard'

export const DETECTOR_SETTINGS = ['CC_ANOMALY', 'CC_ANOMALY_INTERVAL_S', 'CC_INCIDENT_ESCALATE_H', 'CC_ANOMALY_WEBHOOK_KIND', 'CC_ANOMALY_WEBHOOK_URL']

/** The one status sentence: on or off, last check, how many measures are watched, and why it is not running. */
export function detectorStatusLine(status, sep = ', ') {
  if (!status) return 'Loading the detector status.'
  if (status.read_error) return 'Could not read the detector state.'
  const t = status.tick || {}
  const parts = [status.on ? 'On' : 'Off']
  parts.push(t.last_ok_at ? `last check ${fmtTime(t.last_ok_at)}` : 'no check yet')
  const n = (status.watching || []).length
  parts.push(`watching ${n} measure${n === 1 ? '' : 's'}`)
  let line = parts.join(sep)
  if (status.why_not_running) line += `. ${status.why_not_running}`
  return line
}

const WHO = 'Only an organisation admin can change these. Every change is written to the audit log and applies within seconds, with no restart.'

// the settings, in two groups (CC_ANOMALY is the master switch in the header)
const GROUPS = [
  { title: 'Detection', names: ['CC_ANOMALY_INTERVAL_S', 'CC_INCIDENT_ESCALATE_H'] },
  { title: 'Notifications', names: ['CC_ANOMALY_WEBHOOK_KIND', 'CC_ANOMALY_WEBHOOK_URL'] },
]

const sourceNote = i => (i.source === 'env var' ? 'From the installation environment.' : i.source === 'ui' ? `Set by ${i.updated_by || 'an admin'}.` : '')

/** The master On/Off switch (CC_ANOMALY): the one primary control of the page, for an admin who may change it. */
function MasterSwitch({ item, on, onSaved }) {
  const [busy, setBusy] = React.useState(false)
  const [err, setErr] = React.useState('')
  if (!item || item.locked) return item && item.locked ? <span className="ise-msg" data-testid="detector-locked">Set by environment variable; change it there.</span> : null
  const flip = async () => {
    setBusy(true); setErr('')
    const r = await saveInstanceSetting(apiFetch, item.name, on ? 'off' : 'on', onSaved)
    setBusy(false)
    if (r.error) setErr(r.error)
  }
  return (
    <span className="ise-switch">
      <button type="button" role="switch" aria-checked={on} aria-label="Incident detector" className={`cc-switch${on ? ' on' : ''}`} disabled={busy} onClick={flip} data-testid="detector-switch"><span className="cc-knob" /></button>
      <span className="ise-switch-l">{on ? 'On' : 'Off'}</span>
      {err ? <span className="ise-msg bad" role="alert">{err}</span> : null}
    </span>
  )
}

// "Incident detector" settings on the Incidents page. Admins edit (dropdowns for fixed sets, bounded number inputs, a masked
// https URL); everyone else sees the same state read-only. `status` is the body of GET /api/anomaly/status.
export default function IncidentDetectorSettings({ status, onChanged, onRetry }) {
  const isAdmin = useIsAdmin()
  const [inst, reload] = useLoad(() => (isAdmin ? fetchJson('/api/settings/instance').catch(() => null) : Promise.resolve(null)), [isAdmin])
  const by = {}
  for (const i of ((inst.data && inst.data.items) || [])) by[i.name] = i
  const saved = () => { if (reload) reload(); if (onChanged) onChanged() }
  const on = !!(status && status.on)
  const chip = status && status.read_error ? 'Unknown' : on ? 'On' : 'Off'
  return (
    <section className="glass-card ise-card" data-testid="detector-settings">
      <header className="ise-head">
        <div className="ise-title"><h2>Incident detector</h2>
          <Pill tone={status && status.read_error ? 'bad' : on ? 'ok' : 'warn'}>{chip}</Pill></div>
        {isAdmin ? <MasterSwitch item={by.CC_ANOMALY} on={on} onSaved={saved} /> : null}
      </header>
      <p className="ise-status" data-testid="detector-status-line">{detectorStatusLine(status, ' · ')}{status && status.read_error && onRetry ? <> <button type="button" className="cc-link-btn" onClick={onRetry} data-testid="detector-retry">Retry</button></> : null}</p>
      <p className="ise-who" data-testid="detector-who">{WHO}</p>
      {isAdmin && GROUPS.some(g => g.names.some(n => by[n])) ? (
        <div data-testid="detector-settings-rows">
          {GROUPS.map(g => {
            const rows = g.names.map(n => by[n]).filter(Boolean)
            return rows.length ? (
              <section key={g.title} className="ise-group" aria-label={g.title}>
                <h3>{g.title}</h3>
                <dl>
                  {rows.map(i => (
                    <div key={i.name} className="ise-item" data-testid={`detector-setting-${i.name}`}>
                      <dt>{i.label}<span className="ise-help">{[sourceNote(i), i.default != null && i.default !== '' && i.kind !== 'secret_url' ? `Default: ${i.default}` : ''].filter(Boolean).join(' ')}</span></dt>
                      <dd><InstanceSettingEditor item={i} onSaved={saved} /></dd>
                    </div>
                  ))}
                </dl>
              </section>
            ) : null
          })}
        </div>
      ) : (
        <p className="ise-who" data-testid="detector-readonly">
          {status && !status.read_error ? `Check every ${status.interval_s} seconds.` : ''} Changing the detector needs the organisation admin role.
        </p>
      )}
    </section>
  )
}
