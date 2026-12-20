import React from 'react'
import { Link } from 'react-router-dom'
import PageTabs from '../../components/ds/PageTabs'
import HubHeadline from '../../components/ds/HubHeadline'
import { useWsTo } from '../../components/ds/useHubBase'
import { SettingsTabs } from '../settings/SettingsPages'
import { parseWsPath } from '../../shell'
import { useLocation } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import { useStore } from '../../store'
import { apiFetch } from '../../api'
import { tabHref, tabFromLocation } from '../../ds/pageTabs'
import WhyDo from '../../components/ds/WhyDo'
import { auditTabAction } from '../../ds/auditStory'
import { tabCapability } from '../../ds/hubTabs'
import { useExcludedMap, isExcluded } from '../../ds/capability'
import { changeRows } from '../../ds/auditLog'
import { auditHeadline } from '../../ds/hubHeadlines'
import ChangeLog from '../ChangeLog'
import Compliance from '../Compliance'
import { AdminAudit } from '../Admin'

// Audit (plan cluster C7), under Settings at /settings/audit: Changes (the old Change log), Compliance, Admin audit. Bodies are
// the existing pages, unchanged. Admin audit is an admin-only tab (omitted for others) and also stays at /admin/audit.
// Old URLs: /changes -> /settings/audit/changes, /compliance -> /settings/audit/compliance. The tabs link to each other
// ("Open the same data as ...": all three read the audit log).
function SameData({ base, items }) {
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs font-mono" data-testid="audit-same-data">
      {items.map(([id, label]) => <Link key={id} to={tabHref({ mode: 'path', base, id, defaultId: 'changes' })} className="text-cyan-300 hover:underline">Open the same data as {label} →</Link>)}
    </div>
  )
}
const withLinks = (body, base, items) => <div className="space-y-3">{body}<SameData base={base} items={items} /></div>

// one role source for the tabs and the headline: the shell's catalog context (the same one PageTabs reads)
const tabsFor = (base, isAdmin) => [
  { id: 'changes', label: 'Changes', element: withLinks(<ChangeLog />, base, [['compliance', 'Compliance']]), capability: tabCapability('settings/audit', 'changes'), orgWide: true },
  { id: 'compliance', label: 'Compliance', element: withLinks(<Compliance />, base, [['changes', 'Changes'], ...(isAdmin ? [['admin', 'Admin audit']] : [])]), capability: tabCapability('settings/audit', 'compliance'), orgWide: true },
  { id: 'admin', label: 'Admin audit', element: withLinks(<AdminAudit />, base, [['changes', 'Changes']]), adminOnly: true, orgWide: true },
]

function Headline({ base }) {
  const isAdmin = useStore(s => s.catalogContext?.role === 'admin')
  const excluded = useExcludedMap()
  const compOn = !tabCapability('settings/audit', 'compliance').some(id => isExcluded(excluded, id))
  const [r] = useLoad(async () => {
    if (!isAdmin) return { state: 'denied' }
    try {
      const res = await apiFetch('/api/audit?limit=500', { keepSession: true })
      if (!res.ok) return { state: 'error' }
      const d = await res.json()
      return { rows: Array.isArray(d) ? d : null }
    } catch (_) { return { state: 'error' } }
  }, [isAdmin])
  const h = auditHeadline(r.loading && !r.data ? { state: 'loading' } : r.data || { state: 'error' }, changeRows)
  return (
    <div className="space-y-1">
    <HubHeadline testid="audit-headline" base={base} defaultTab="changes" text={h.text} tone={h.tone}
      actions={compOn ? [{ label: 'Verify the log', tab: 'compliance' }] : []}
      seeAlso={[{ label: 'Guard rules', to: '/guard' }]} />
      <TabWhyDo base={base} />
    </div>
  )
}

// the open tab's Why and its next step (plan 2026-11-08 slice S9, Appendix A: export / verify stay on their tab)
function TabWhyDo({ base }) {
  const loc = useLocation()
  const role = useStore((s) => (s.user ? s.user.role : null))
  const a = auditTabAction(tabFromLocation({ mode: 'path', base, pathname: loc.pathname }) || 'changes', { role })
  return a ? <WhyDo action={a.action} allowed={a.allowed} perm={a.perm} /> : null
}

export default function AuditHub() {
  const ws = useWsTo()
  const base = ws('/settings/audit')
  const isAdmin = useStore(s => s.catalogContext?.role === 'admin')
  const inWs = !!parseWsPath(useLocation().pathname)
  // under Settings: the Settings sections strip sits above the Audit tabs (not in a workspace, whose Settings has its own tabs)
  const header = <>{inWs ? null : <SettingsTabs />}<Headline base={base} /></>
  return <PageTabs base={base} tabs={tabsFor(base, isAdmin)} mode="path" defaultTab="changes" testid="audit-hub" heading={<h1 className="text-lg font-bold text-white">Audit</h1>} header={header} />
}
