import { Link } from 'react-router-dom'
import { Pill } from '../../components/ds/Wf'
import { adminOverview } from '../../ds/navLayout'
import { PageHeader } from './common'
import useLoad from '../../components/ds/useLoad'
import { fetchJson } from '../../runsShared'
import { OnboardingBanner } from '../../components/ds/Onboarding'
import GuideStepper from '../../components/ds/GuideStepper'
import { guideModel, mapNodesOf, navRows } from '../../ds/adminSetup'
import { useStore } from '../../store'
import { orgLabel, orgNamed } from '../../ds/orgTree'

const TONE = { Organization: 'plain', Instance: 'warn', Workspace: 'ok', Personal: 'plain' }
const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-300 rounded'

/**
 * The Admin console home (/account, /admin): every group of the sidebar the person has, each row with what it does and its scope.
 * It reads the same nav as the sidebar (ds/adminLayout.js through `sections`), so it can never list a page the sidebar hides.
 */
export function ConsoleGroups({ sections }) {
  const groups = adminOverview(sections)
  return (
      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        {groups.map(g => (
          <section key={g.id} className="glass-card p-4 space-y-2" data-testid={`admin-group-${g.id}`} aria-label={g.label}>
            <h2 className="text-sm font-bold text-white">{g.label}</h2>
            {g.about ? <p className="cc-text-meta text-gray-400">{g.about}</p> : null}
            <ul className="space-y-1.5">
              {g.rows.map(r => (
                <li key={r.to} className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <Link to={r.to} className="text-sm text-cyan-300 hover:underline" data-testid="admin-page-link">{r.label}</Link>
                    {r.about ? <div className="cc-text-meta text-gray-400">{r.about}</div> : null}
                    {r.tabs && r.tabs.length > 1 ? (
                      <ul className="flex flex-wrap gap-x-3 cc-text-meta" aria-label={`Tabs of ${r.label}`} data-testid="admin-page-tabs">
                        {r.tabs.map(t => <li key={t.to}><Link to={t.to} className="text-cyan-300 hover:underline">{t.label}</Link></li>)}
                      </ul>
                    ) : null}
                  </div>
                  {r.scope ? <Pill tone={TONE[r.scope] || 'plain'} title={`Applies to: ${r.scope}`}>{r.scope}</Pill> : null}
                </li>
              ))}
            </ul>
          </section>
        ))}
      </div>
  )
}

/**
 * "How it fits together": the recommended setup order as ONE compact stepper (ds/GuideStepper), one open detail panel with what the step unlocks
 * and per page what it needs and what it feeds. The table is the Rust core's (GET /api/admin/flow); only steps and pages the viewer's nav has are drawn.
 */
export function GuideSection({ steps, loading = false }) {
  return (
    <section className="space-y-3" aria-labelledby="admin-guide-h" data-testid="admin-guide">
      <div>
        <h2 id="admin-guide-h" className="text-sm font-bold text-white">How it fits together</h2>
        <p className="cc-text-meta text-gray-400">A recommended order for setting up. Hover or focus a step for what it unlocks; select it to see its pages, what each needs first and what it feeds.</p>
      </div>
      {steps.length ? <GuideStepper steps={steps} />
        : <p className="cc-text-meta text-gray-400" data-testid="admin-guide-empty">{loading ? 'Loading the guide.' : 'No guide to show for your role, or it could not be read. The groups below list every page you can open.'}</p>}
    </section>
  )
}

/** The organization tree's card: the way in to the shape of the organization. Drawn only when the viewer's nav has the page. */
export function OrganizationCard({ sections, orgName = '' }) {
  const has = (sections || []).some(s => (s.items || []).some(i => i.to === '/account/organization' && !i.hidden))
  if (!has) return null
  return (
    <section className="glass-card p-4 flex flex-wrap items-center justify-between gap-3" aria-labelledby="admin-org-card-h" data-testid="admin-org-card">
      <div className="min-w-0">
        <h2 id="admin-org-card-h" className="text-sm font-bold text-white">{orgLabel(orgName)}</h2>
        <p className="cc-text-meta text-gray-400">{orgNamed(orgName) ? 'The departments, workspaces and agents of your organization, who is in each, and where every setting comes from.'
          : 'See the departments, workspaces and agents, who is in each, and where every setting comes from. Give your organization a name there.'}</p>
      </div>
      <Link to="/account/organization" className={`text-sm text-cyan-300 hover:underline ${FOCUS}`} data-testid="admin-org-card-link">Open the organization tree</Link>
    </section>
  )
}

export function ConsoleHomeView({ sections, testid = 'admin-console-home', flow = null, mapNodes = {}, loading = false }) {
  const orgName = useStore(s => s.catalogContext && s.catalogContext.org_name)
  return (
    <div className="space-y-6" data-testid={testid}>
      <PageHeader title="Admin console" />
      <p className="text-xs text-gray-400">Everything that sets up and governs this install, by task. The tag on each page says what it applies to: the whole Organization, this Instance, one Workspace or only you.</p>
      <OnboardingBanner rows={navRows(sections)} />
      <GuideSection steps={guideModel(flow, sections, mapNodes)} loading={loading} />
      <OrganizationCard sections={sections} orgName={orgName} />
      <ConsoleGroups sections={sections} />
    </div>
  )
}

export default function ConsoleHome({ sections }) {
  // two reads that already exist: the Rust guide table, and the System map for the done / not done chips; either failing leaves that part out
  const [flow] = useLoad(() => fetchJson('/api/admin/flow').catch(() => null), [])
  const [map] = useLoad(() => fetchJson('/api/system/map').catch(() => null), [])
  return <ConsoleHomeView sections={sections} flow={flow.data} mapNodes={mapNodesOf(map.data)} loading={flow.loading} />
}
