import React from 'react'
import { useLocation } from 'react-router-dom'
import { parseWsPath } from '../../shell'
import { SettingsTabs } from '../settings/SettingsPages'
import Dictionary from '../Dictionary'

// Settings > Dictionary (plan cluster C8), at /settings/dictionary: the old Dictionary page under the Settings sections. Old URL:
// /dictionary redirects here. Gated by `ui:dictionary` through PathGate. In a workspace the Settings strip is not shown (the
// workspace's Settings has its own tabs); the page itself is the same.
export default function SettingsDictionary() {
  const { pathname } = useLocation()
  const inWs = !!parseWsPath(pathname)
  return (
    <div className="space-y-4" data-testid="settings-dictionary">
      {inWs ? null : <SettingsTabs />}
      <Dictionary />
    </div>
  )
}
