import React, { useState, useEffect, useLayoutEffect, useRef, lazy, Suspense } from 'react'
import { Routes, Route, Navigate, useLocation, useNavigate, useParams } from 'react-router-dom'

import AliasRedirect from './components/ds/AliasRedirect'
import { WIRED_ALIASES } from './ds/routeAliases'
import LegacyRedirect from './components/LegacyRedirect'
import Login from './pages/Login'
import PreAuth from './components/ds/PreAuth'
import SsoComplete from './pages/SsoComplete'
import { takeSsoCode } from './ssoSignIn'
import { apiFetch, createEventSource, markSignedIn, clearAuth, scope, setScope, setWorkspace, currentWorkspace,
  rememberedWorkspace, isScopeChange } from './api'
import { scopeInTree, validWorkspace } from './scopeState'
import { wsViewKey, accountNav, accountNavFor, workspaceNavFor, breadcrumbs, homeRedirect, keepsR1App, legacyRedirect, nodePath, parseWsPath, switchTarget, workspaceNav,
  wsPath } from './shell'
import AppShell, { LayoutSwitch as Layout } from './shell-modern/ShellSwitch'
import TopBar from './components/TopBar'
import EmptyState from './components/ds/EmptyState'
import SharedOnlyNotice from './components/ds/SharedOnlyNotice'
import SharedOnlyGate from './components/ds/SharedOnlyGate'
import { workspaceShellOn, localWorkspacesOn } from './ds/workspaceMode'
import { syncProfilePrefs } from './ds/profilePrefs'
import { isStaleChunkError, reloadForNewVersion } from './ds/staleBuild'
import { landingTarget, markLandingDone } from './ds/profile'
import { catalogApi, wsApi } from './workspaceApi'
import { tokenStatus } from './ds/badges'
import { useStore } from './store'
import { guardToastLimiter } from './runsShared'
import { PathGate } from './components/ds/CapabilityGate'
import PageViewReporter from './components/ds/PageViewReporter'
import RoleViewSync, { RoleLanding } from './components/ds/RoleViewSync'
import ViewAsBanner from './components/ds/ViewAs'
import { SampleBanner } from './components/ds/SampleOrg'
import Alert from './components/ds/Alert'
import useMyScopes from './components/ds/useMyScopes'
import { administers, delegatedAccountNav, delegatedHome } from './ds/delegationsView'
import { filterAccountSections } from './ds/roleViews'
import { adminHomeTo } from './ds/adminHome'
import { normalizeToast, pushToast } from './ds/toasts'
import { errorWords } from './ds/errorWords'

// Every page loads on demand (one chunk per page, plus shared chunks the bundler derives): the first paint needs the shell,
// the router and the page the URL names, not the other sixty pages. Login stays eager (the signed-out screen).
const Traces = lazy(() => import('./pages/Traces'))
const Settings = lazy(() => import('./pages/Settings'))
const ReplayPage = lazy(() => import('./pages/run/ReplayPage'))
const IncidentPage = lazy(() => import('./pages/run/IncidentPage'))
const ProvenancePage = lazy(() => import('./pages/run/ProvenancePage'))
const RunExecution = lazy(() => import('./pages/run/RunExecution'))
const ConfigurationPage = lazy(() => import('./pages/settings/SettingsPages').then(m => ({ default: m.ConfigurationPage })))
const EvaluationSettingsPage = lazy(() => import('./pages/settings/SettingsPages').then(m => ({ default: m.EvaluationSettingsPage })))
const PrivacyPage = lazy(() => import('./pages/settings/SettingsPages').then(m => ({ default: m.PrivacyPage })))
const TelemetryPage = lazy(() => import('./pages/settings/SettingsPages').then(m => ({ default: m.TelemetryPage })))
const TelemetrySchemaPage = lazy(() => import('./pages/settings/TelemetrySchema'))
const PrivacyCustodyPage = lazy(() => import('./pages/settings/PrivacyCustody'))
const TelemetryMySettingsPage = lazy(() => import('./pages/settings/TelemetryMySettings'))
const DebugHub = lazy(() => import('./pages/hubs/DebugHub'))
const IncidentsHub = lazy(() => import('./pages/hubs/IncidentsHub'))
const QualityHub = lazy(() => import('./pages/hubs/QualityHub'))
const OfflineEvalHub = lazy(() => import('./pages/hubs/OfflineEvalHub'))
const SafetyHub = lazy(() => import('./pages/hubs/SafetyHub'))
const AuditHub = lazy(() => import('./pages/hubs/AuditHub'))
const Coverage = lazy(() => import('./pages/Coverage'))
const PilotReport = lazy(() => import('./pages/PilotReport'))
const CostHub = lazy(() => import('./pages/hubs/CostHub'))
const OverviewHub = lazy(() => import('./pages/hubs/OverviewHub'))
const RunsHub = lazy(() => import('./pages/hubs/RunsHub'))
const ConnectHub = lazy(() => import('./pages/hubs/ConnectHub'))
const FirstAgent = lazy(() => import('./pages/connect/firstAgent/FirstAgent'))
const SettingsDictionary = lazy(() => import('./pages/hubs/SettingsDictionary'))
const ContextAnalytics = lazy(() => import('./pages/ContextAnalytics'))
const RunPage = lazy(() => import('./pages/RunPage'))
const AgentRun = lazy(() => import('./pages/AgentRun'))
const AgentHandoffs = lazy(() => import('./pages/AgentHandoffs'))
const ExecutionTrace = lazy(() => import('./pages/ExecutionTrace'))
const SpanDetail = lazy(() => import('./pages/SpanDetail'))
const DeviceApprove = lazy(() => import('./pages/DeviceApprove'))
const ContextCatalogPreview = lazy(() => import('./pages/ContextCatalogPreview'))
const Catalog = lazy(() => import('./pages/Catalog'))
const AdminAudit = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminAudit })))
const AdminBudgets = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminBudgets })))
const AdminGate = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminGate })))
const AdminGrants = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminGrants })))
const AdminHome = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminHome })))
const AdminNamespaces = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminNamespaces })))
const AdminUsers = lazy(() => import('./pages/Admin').then(m => ({ default: m.AdminUsers })))
const Explore = lazy(() => import('./pages/workspace/Explore'))
const WorkspaceSettings = lazy(() => import('./pages/workspace/WorkspaceSettings'))
const WorkspaceTools = lazy(() => import('./pages/workspace/Tools'))
const PromptsPage = lazy(() => import('./pages/Prompts'))
const WorkspaceAgents = lazy(() => import('./pages/workspace/Agents'))
const WorkspaceProjects = lazy(() => import('./pages/workspace/Projects'))
const AccountWorkspaces = lazy(() => import('./pages/account/Workspaces'))
const AccountDepartments = lazy(() => import('./pages/account/Departments'))
const AccountOrganization = lazy(() => import('./pages/account/OrganizationTree'))
const AccountWorkspaceDetail = lazy(() => import('./pages/account/WorkspaceDetail'))
const AccountUsers = lazy(() => import('./pages/account/Users'))
const AccountRoles = lazy(() => import('./pages/account/Roles'))
const AccountAccessReviews = lazy(() => import('./pages/account/AccessReviews'))
const AccountGroups = lazy(() => import('./pages/account/Groups'))
const AccountGroupDetail = lazy(() => import('./pages/account/GroupDetail'))
const AccountCatalogs = lazy(() => import('./pages/account/Catalogs'))
const AccountCatalogDetail = lazy(() => import('./pages/account/CatalogDetail'))
const AccountTokens = lazy(() => import('./pages/account/Tokens'))
const AccountIdentity = lazy(() => import('./pages/account/Identity'))
const AccountConnectors = lazy(() => import('./pages/account/Connectors'))
const AccountGateways = lazy(() => import('./pages/account/Gateways'))
const OnboardingPage = lazy(() => import('./components/ds/Onboarding'))
const AccountModelConnections = lazy(() => import('./pages/account/ModelConnections'))
const AccountDataPlane = lazy(() => import('./pages/account/DataPlane'))
const AccountReconciliation = lazy(() => import('./pages/account/Reconciliation'))
const AccountSettings = lazy(() => import('./pages/account/AccountSettings'))
const AllSettings = lazy(() => import('./pages/account/AccountSettings').then(m => ({ default: m.AllSettings })))
const AccountAudit = lazy(() => import('./pages/account/AccountAudit'))
const AccountTools = lazy(() => import('./pages/account/Tools'))
const AccountCapabilities = lazy(() => import('./pages/account/Capabilities'))
const AccountFeatures = lazy(() => import('./pages/account/Features'))
const AccountSetup = lazy(() => import('./pages/Setup'))
const IncidentDetectorPage = lazy(() => import('./pages/settings/IncidentDetectorPage'))
const AccountExtensions = lazy(() => import('./pages/account/Extensions'))
const AccountComplianceFrameworks = lazy(() => import('./pages/account/ComplianceFrameworks'))
const AccountAgenticPosture = lazy(() => import('./pages/account/AgenticPosture'))
const AccountIntegrations = lazy(() => import('./pages/account/Integrations'))
const AccountAgents = lazy(() => import('./pages/account/Agents'))
const AccountCost = lazy(() => import('./pages/account/Cost'))
const AccountCostWorkspace = lazy(() => import('./pages/account/CostWorkspace'))
const AccountControlTower = lazy(() => import('./pages/account/ControlTower'))
const AccountDepartmentMonitor = lazy(() => import('./pages/account/DepartmentMonitor'))
const WorkspaceMonitor = lazy(() => import('./pages/workspace/Monitor'))
const LocalControlTower = lazy(() => import('./pages/LocalControlTower'))
const ProfilePage = lazy(() => import('./pages/Profile'))

// ── Toast Notification System ──
let toastSeq = 0
function ToastContainer() {
  const [toasts, setToasts] = useState([])

  useEffect(() => {
    const handler = (e) => {
      const toast = normalizeToast(e.detail)
      const id = ++toastSeq
      setToasts(prev => pushToast(prev, toast, id))
      if (toast.duration) setTimeout(() => setToasts(prev => prev.filter(t => t.id !== id)), toast.duration)   // an error stays until it is dismissed
    }
    window.addEventListener('cc-toast', handler)
    return () => window.removeEventListener('cc-toast', handler)
  }, [])

  return (
    <div className="fixed top-4 right-4 z-50 space-y-2 pointer-events-none" aria-live="polite" aria-atomic="true">
      {toasts.map(t => (
        <div key={t.id} role={t.role} data-testid={`toast-${t.type}`} className="pointer-events-auto animate-slide-in px-4 py-3 rounded-lg shadow-xl border backdrop-blur-sm text-sm font-mono flex items-center gap-2 max-w-sm"
          style={{
            background: t.type === 'error' ? 'rgba(239,68,68,0.15)' : t.type === 'warning' ? 'rgba(234,179,8,0.15)' : t.type === 'success' ? 'rgba(34,197,94,0.15)' : 'rgba(6,182,212,0.15)',
            borderColor: t.type === 'error' ? 'rgba(239,68,68,0.3)' : t.type === 'warning' ? 'rgba(234,179,8,0.3)' : t.type === 'success' ? 'rgba(34,197,94,0.3)' : 'rgba(6,182,212,0.3)',
            color: t.type === 'error' ? '#fca5a5' : t.type === 'warning' ? '#fde047' : t.type === 'success' ? '#86efac' : '#67e8f9',
          }}>
          <span>{t.type === 'error' ? '✕' : t.type === 'warning' ? '⚠' : t.type === 'success' ? '✓' : 'ℹ'}</span>
          <span className="flex-1">{t.message}</span>
          {t.sticky ? <button type="button" onClick={() => setToasts(prev => prev.filter(x => x.id !== t.id))} aria-label="Dismiss this message" className="ml-2 px-1.5 rounded border border-current/30 text-xs hover:bg-white/10" data-testid="toast-dismiss">Dismiss</button> : null}
        </div>
      ))}
    </div>
  )
}

ToastContainer.modernSkip = true  // the modern frame draws its own toasts from the same cc-toast event

// Global toast helper
window.ccToast = (message, type = 'info', duration = 4000) => {
  window.dispatchEvent(new CustomEvent('cc-toast', { detail: { message, type, duration } }))
}

// Details for support are copied, never shown: the message and stack of the error (the page itself only says what happened and what to do).
function copyErrorDetails(error) {
  const text = [`page: ${window.location.pathname}`, `error: ${(error && error.message) || String(error)}`, (error && error.stack) || ''].join('\n')
  try { navigator.clipboard.writeText(text).then(() => window.ccToast('Details copied. Send them to support.', 'success'), () => window.ccToast('Could not copy. Select the details in the browser console instead.', 'warning')) } catch { window.ccToast('Could not copy. Select the details in the browser console instead.', 'warning') }
}

// ── Error Boundary ──
class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false, error: null }
  }
  static getDerivedStateFromError(error) {
    return { hasError: true, error }
  }
  componentDidCatch(error, info) {
    console.error('Dashboard error:', error, info)
    if (isStaleChunkError(error)) reloadForNewVersion()   // a new build replaced the page files: reload once
  }
  render() {
    if (this.state.hasError && isStaleChunkError(this.state.error)) {
      return (
        <div className="flex items-center justify-center h-full" role="status">
          <div className="text-center p-8 rounded-xl border border-white/10 max-w-md">
            <div className="text-sm font-mono mb-2">A new version is available</div>
            <div className="text-xs text-gray-400 mb-4">This page was opened before an update. Reloading it now.</div>
            <button type="button" onClick={() => window.location.reload()} className="px-4 py-2 text-xs font-mono border border-white/20 rounded hover:bg-white/5">Reload now</button>
          </div>
        </div>
      )
    }
    if (this.state.hasError) {
      return (
        <div className="flex items-center justify-center h-full">
          <div className="text-center p-8 rounded-xl bg-red-500/5 border border-red-500/20 max-w-md">
            <div className="text-red-400 text-2xl mb-2">⚠</div>
            <div className="text-red-300 font-mono text-sm mb-2" role="alert">This page could not be shown</div>
            <div className="text-red-300/80 text-xs font-mono mb-4" data-testid="error-boundary-words">{errorWords(this.state.error)}</div>
            <div className="flex flex-wrap items-center justify-center gap-2">
              <button type="button" onClick={() => window.location.reload()}
                className="px-4 py-2 text-xs font-mono bg-red-500/10 border border-red-500/20 rounded text-red-300 hover:bg-red-500/20">
                Reload this page
              </button>
              <a href="/" className="px-4 py-2 text-xs font-mono border border-white/20 rounded text-gray-200 hover:bg-white/5">Back to Overview</a>
              <button type="button" onClick={() => copyErrorDetails(this.state.error)}
                className="px-4 py-2 text-xs font-mono border border-white/20 rounded text-gray-200 hover:bg-white/5" data-testid="error-copy-details">Copy details</button>
            </div>
          </div>
        </div>
      )
    }
    // Pages load on demand (lazy above): hold the frame, not the whole screen, while a page's chunk arrives.
    return <Suspense fallback={<PageLoading />}>{this.props.children}</Suspense>
  }
}

function PageLoading() {
  return <div className="text-xs text-cyan-400 font-mono animate-pulse p-4" role="status">Loading…</div>
}

// `/`: the org-wide Overview, or Runs for a shared-mode user without org-wide view.
function Home() {
  const ctx = useStore(s => s.catalogContext)
  const to = homeRedirect(ctx, '/')
  return to ? <Navigate to={to} replace /> : <OverviewHub />
}

// Every page route except `/` and `/settings` (which differ between the unprefixed app and a workspace), as paths
// relative to the root or to /w/:ws.
const PAGE_ROUTES = [
  ['context-catalog-preview', <ContextCatalogPreview />],  // MOCK-UP of the planned Context catalog (sample data)
  ['system-map', <AliasRedirect />],
  ['connect/applications', <ConnectHub />],
  ['runs', <RunsHub />], ['runs/heatmap', <RunsHub />], ['runs/topology', <RunsHub />], ['runs/lineage', <RunsHub />], ['runs/traces', <RunsHub />], ['runs/explore', <RunsHub />], ['runs/compare', <RunsHub />], ['runs/other', <RunsHub />], ['topology', <AliasRedirect />], ['runs/:runId', <RunPage />], ['runs/:runId/replay', <ReplayPage />], ['runs/:runId/provenance', <ProvenancePage />], ['runs/:runId/execution', <RunExecution />],
  ['incidents', <IncidentsHub />], ['incidents/feed', <IncidentsHub />], ['incidents/agent', <IncidentsHub />], ['incidents/:incidentId', <IncidentPage />], ['guard', <SafetyHub />], ['guard/security', <SafetyHub />], ['guard/alerts', <SafetyHub />], ['guard/tools', <SafetyHub />], ['guard/attachments', <SafetyHub />], ['traces', <Traces />],
  ['cost', <CostHub />], ['cost/savings', <CostHub />], ['cost/limits', <CostHub />], ['cost/agents', <CostHub />], ['cost/models', <CostHub />], ['cost/combined', <CostHub />], ['cost/overview', <CostHub />],
  ['quality', <QualityHub />], ['quality/dashboard', <QualityHub />], ['quality/overview', <AliasRedirect />], ['quality/results', <QualityHub />], ['quality/checks', <QualityHub />], ['quality/reliability', <QualityHub />],
  ['quality/setups', <AliasRedirect />], ['quality/runs', <AliasRedirect />], ['quality/datasets', <AliasRedirect />], ['quality/review', <AliasRedirect />], ['quality/probes', <AliasRedirect />],
  ['offline-eval', <OfflineEvalHub />], ['offline-eval/overview', <OfflineEvalHub />], ['offline-eval/probes', <OfflineEvalHub />], ['offline-eval/datasets', <OfflineEvalHub />], ['offline-eval/review', <OfflineEvalHub />], ['offline-eval/setups', <OfflineEvalHub />], ['offline-eval/runs', <OfflineEvalHub />],
  ['quality/judges', <QualityHub />], ['quality/rules', <QualityHub />], ['quality/collections', <QualityHub />], ['quality/judge-log', <QualityHub />],
  ['security', <AliasRedirect />], ['budget', <AliasRedirect />], ['ab-tests', <AliasRedirect />],
  ['playground', <AliasRedirect />], ['datasets', <AliasRedirect />], ['debugger', <AliasRedirect />], ['debug', <DebugHub />], ['debug/setup', <DebugHub />], ['debug/step', <DebugHub />], ['ab-compare', <AliasRedirect />],
  ['dictionary', <AliasRedirect />], ['settings/dictionary', <SettingsDictionary />], ['lineage', <AliasRedirect />], ['compliance', <AliasRedirect />], ['changes', <AliasRedirect />],
  ['governance/coverage', <Coverage />], ['governance/coverage/:application', <Coverage />], ['governance/pilot-report', <PilotReport />],
  ['settings/audit', <AuditHub />], ['settings/audit/changes', <AuditHub />], ['settings/audit/compliance', <AuditHub />], ['settings/audit/admin', <AuditHub />],
  ['context-analytics', <LegacyRedirect />], ['analytics', <AliasRedirect />], ['agent-run', <LegacyRedirect />],
  ['handoffs', <LegacyRedirect />], ['trace', <LegacyRedirect />], ['classic/context-analytics', <ContextAnalytics />],
  ['classic/agent-run', <AgentRun />], ['classic/handoffs', <AgentHandoffs />], ['classic/trace', <ExecutionTrace />],
  ['finsecops', <AliasRedirect />], ['span/:spanId', <SpanDetail />],
  ['evaluation', <AliasRedirect />], ['compression', <AliasRedirect />], ['reliability', <AliasRedirect />],
  ['anomalies', <AliasRedirect />], ['rogue', <AliasRedirect />], ['alerts', <AliasRedirect />], ['insights', <AliasRedirect />],
  ['tool-decisions', <AliasRedirect />], ['attachments', <AliasRedirect />], ['approvals', <AliasRedirect />], ['guard/approvals', <SafetyHub />], ['connect', <ConnectHub />], ['connect/sources', <ConnectHub />], ['connect/routing', <ConnectHub />], ['connect/playground', <ConnectHub />],
  ['connect/first-agent', <FirstAgent />],
]

// Routes that gate themselves: a merged page's tabs carry their own capability ids (ds/pageTabs.js), and an old URL that now
// redirects must reach its new tab instead of the old page's gate. Everything else is gated by its path (PATH_CAPABILITY).
const SELF_GATED = new Set([
  'context-catalog-preview',
  'connect/applications',
  'incidents', 'incidents/feed', 'incidents/agent', 'debug', 'debug/setup', 'debug/step',
  'connect', 'connect/sources', 'connect/routing', 'connect/playground',
  'runs', 'runs/heatmap', 'runs/topology', 'runs/lineage', 'runs/traces', 'runs/explore', 'runs/compare', 'runs/other',
  'cost', 'cost/savings', 'cost/limits', 'cost/agents', 'cost/models', 'cost/combined', 'cost/overview',
  'settings/audit', 'settings/audit/changes', 'settings/audit/compliance', 'settings/audit/admin',
  'guard', 'guard/approvals', 'guard/security', 'guard/alerts', 'guard/tools', 'guard/attachments',
  'quality', 'quality/dashboard', 'quality/overview', 'quality/results', 'quality/checks', 'quality/reliability', 'quality/setups', 'quality/runs', 'quality/datasets', 'quality/review', 'quality/probes',
  'offline-eval', 'offline-eval/overview', 'offline-eval/probes', 'offline-eval/datasets', 'offline-eval/review', 'offline-eval/setups', 'offline-eval/runs',
  'quality/judges', 'quality/rules', 'quality/collections', 'quality/judge-log',
  ...WIRED_ALIASES.map(p => p.slice(1)),
])
const gated = (p, el) => (SELF_GATED.has(p) ? el : <PathGate path={p}>{el}</PathGate>)

const ADMIN_ROUTES = [
  ['', <AdminHome />], ['users', <AdminUsers />], ['namespaces', <AdminNamespaces />], ['grants', <AdminGrants />],
  ['budgets', <AdminBudgets />], ['audit', <AdminAudit />],
]

// The explorer's older paths (/catalog, /data-catalog, /w/:ws/catalog, /w/:ws/explore) land on /context-catalog (shell.js legacyRedirect
// owns the mapping, so the id, tab, query and hash survive).
function CatalogToExplore({ ws }) {
  const location = useLocation()
  const to = legacyRedirect(location.pathname, location.search, location.hash, { mode: 'shared', workspaces: [{ id: ws }], remembered: ws })
  return <Navigate to={to || wsPath(ws, '/context-catalog')} replace />
}
function LocalCatalogToBrowse() {
  const location = useLocation()
  return <Navigate to={legacyRedirect(location.pathname, location.search, location.hash, { mode: 'local' }) || '/context-catalog'} replace />
}

// The breadcrumb path of an explorer page: an open asset's trail (its answer's path), else the node's path in the tree.
function explorerCrumbPath(id, nodes, trail) {
  return trail && trail.id === id && Array.isArray(trail.path) ? trail.path : nodePath(id, nodes)
}

function NotFoundPanel({ title, body, action }) {
  return <EmptyState testid="workspace-not-found" title={title} body={body} action={action} />
}

// ── Local mode (and a server without workspaces): the R1 app, unchanged ──

// /w/ws_default/<p> -> /<p>; any other workspace id: "Workspace not found".
function LocalWorkspace() {
  const location = useLocation()
  const to = legacyRedirect(location.pathname, location.search, location.hash, { mode: 'local' })
  if (to) return <Navigate to={to} replace />
  return <NotFoundPanel title="Workspace not found" body="This install has one workspace." action={{ label: 'Overview', to: '/' }} />
}

// A path no page owns (a mistyped or removed URL): say so, with a way back, instead of an empty page.
function NotFound() {
  const location = useLocation()
  return <EmptyState testid="page-not-found" title="Page not found"
    body={`Nothing is served at ${location.pathname}. It may have been renamed or removed.`} action={{ label: 'Overview', to: '/' }} />
}

function AccountUnavailable() {
  const ctx = useStore(s => s.catalogContext)
  // The server says the hierarchy is switched off (CC_LOCAL_WORKSPACES=off): say so, with how to turn it on.
  if (ctx && ctx.mode === 'local' && ctx.workspace_ui === false) return <SharedOnlyNotice code="workspaces_switched_off" />
  return <EmptyState testid="account-unavailable" title="Available in shared mode"
    body={ctx && ctx.mode === 'shared' ? 'This server does not offer workspaces yet.' : 'The Admin console manages workspaces, users, tokens, cost and settings of a shared install.'} />
}

// /tools (where /w/ws_default/tools lands): tool access is decided per workspace member, which local mode has not.
function ToolsUnavailable() {
  const ctx = useStore(s => s.catalogContext)
  return <EmptyState testid="tools-unavailable" title="Available in shared mode"
    body={ctx && ctx.mode === 'shared' ? 'This server does not offer workspaces yet.' : 'The Tools page shows which registered tools each workspace member may use in a shared install.'} />
}

function LegacyApp({ scopeEpoch }) {
  return (
    <Layout>
      <ToastContainer />
      <PageViewReporter />
      <ErrorBoundary key={scopeEpoch}>
      <Routes>
        <Route path="/" element={<Home />} />
        {PAGE_ROUTES.map(([p, el]) => <Route key={p} path={`/${p}`} element={gated(p, el)} />)}
        <Route path="/profile" element={<ProfilePage />} />
        <Route path="/profile/:username" element={<ProfilePage />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/settings/configuration" element={<ConfigurationPage />} />
        <Route path="/settings/evaluation" element={<EvaluationSettingsPage />} />
        <Route path="/settings/incident-detector" element={<IncidentDetectorPage />} />
        <Route path="/settings/telemetry" element={<TelemetryPage />} />
        <Route path="/settings/telemetry/schema" element={<TelemetrySchemaPage />} />
        <Route path="/settings/privacy/custody" element={<PrivacyCustodyPage />} />
        <Route path="/settings/telemetry/me" element={<TelemetryMySettingsPage />} />
        <Route path="/settings/privacy" element={<PrivacyPage />} />
        <Route path="/context-catalog" element={<Catalog />} />
        <Route path="/context-catalog/:nodeId" element={<Catalog />} />
        <Route path="/context-catalog/:nodeId/:tab" element={<Catalog />} />
        <Route path="/catalog/*" element={<LocalCatalogToBrowse />} />
        <Route path="/data-catalog/*" element={<LocalCatalogToBrowse />} />
        <Route path="/tools" element={<ToolsUnavailable />} />
        <Route path="/prompts" element={<PromptsPage />} />
        <Route path="/control-tower" element={<LocalControlTower />} />
        {ADMIN_ROUTES.map(([p, el]) => <Route key={p} path={p ? `/admin/${p}` : '/admin'} element={<AdminGate>{el}</AdminGate>} />)}
        <Route path="/w/*" element={<LocalWorkspace />} />
        <Route path="/account/*" element={<AccountUnavailable />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
      </ErrorBoundary>
    </Layout>
  )
}

// ── Shared mode with workspaces ──

function areaTabs(ws, isAdmin, delegated = false, adminTo = '/account') {  // delegated: where a department or workspace admin's Admin tab opens (ds/delegationsView delegatedHome), or false
  return [
    ws ? { id: 'workspace', label: 'Workspace', to: wsPath(ws) } : null,
    isAdmin ? { id: 'account', label: 'Admin console', to: adminTo } : null,   // the Admin console home (it was the Account console; the tab id stays)
    !isAdmin && delegated ? { id: 'account', label: 'Admin console', to: delegated } : null,  // D-E1 delegated admin
  ].filter(Boolean)
}

// Where the Admin tab opens: the first Admin page this viewer can open (ds/adminHome), named directly so there is no redirect step.
function adminLanding(ctx, roleView) { return adminHomeTo(accountNavFor(ctx, roleView)) }

// The workspace to link to from outside one: the remembered one when it is still mine, else my first.
function homeWorkspace(workspaces) {
  const ids = (workspaces || []).map(w => w.id)
  const r = rememberedWorkspace()
  return ids.includes(r) ? r : (ids[0] || null)
}

function expiryNotices(ws, tokens) {
  const now = Date.now()
  const soon = (tokens || []).filter(t => tokenStatus(t, now) === 'expiring')
  if (!soon.length) return []
  const days = Math.max(0, Math.ceil(Math.min(...soon.map(t => Date.parse(t.expires_at) - now)) / 86_400_000))
  const n = soon.length
  return [{ id: 'tokens', to: wsPath(ws, '/settings/tokens'),
    text: `${n} token${n > 1 ? 's' : ''} expire${n > 1 ? '' : 's'} in ${days} day${days === 1 ? '' : 's'}` }]
}

// /w/:ws/*: the workspace's pages for members and org admins; "Workspace not found" for anyone else, exactly as for a
// missing id. The workspace is set (X-CC-Workspace) before any page of it renders.
function WorkspaceArea() {
  const { ws } = useParams()
  const roleView = useStore(s => s.roleView)  // role-based views: narrows the sidebar only when the server says so
  const location = useLocation()
  const navigate = useNavigate()
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const workspaces = useStore(s => s.workspaces)
  const scopeEpoch = useStore(s => s.scopeEpoch)
  const nodes = useStore(s => s.catalogNodes)
  const trail = useStore(s => s.explorerTrail)
  const summary = useStore(s => s.workspaceSummary)
  const setSummary = useStore(s => s.setWorkspaceSummary)
  const tokensVersion = useStore(s => s.tokensVersion)
  const [missing, setMissing] = useState(false)
  const [notices, setNotices] = useState([])
  const isAdmin = !!ctx && ctx.role === 'admin'
  const mine = (workspaces || []).find(w => w.id === ws)
  const allowed = validWorkspace(ws) && (!!mine || isAdmin)
  const local = localWorkspacesOn(ctx)
  const myScopes = useMyScopes(!!ctx && !isAdmin && !local)
  const delegated = administers(myScopes) ? delegatedHome(myScopes) : false  // D-E1: Account tab for a delegated admin (shared mode)
  const active = allowed && currentWorkspace() === ws

  useLayoutEffect(() => {
    setMissing(false)
    if (allowed && currentWorkspace() !== ws) setWorkspace(ws)
  }, [ws, allowed])

  useEffect(() => {
    if (!active) return undefined
    let live = true
    wsApi.summary(ws).then(d => { if (live) setSummary({ ...d, id: d.id || ws }) },
      e => { if (live && !isScopeChange(e) && (e.status === 404 || e.status === 403)) setMissing(true) })
    return () => { live = false }
  }, [ws, active, scopeEpoch])

  useEffect(() => {
    if (!active) return undefined
    let live = true
    wsApi.myTokens(ws).then(t => { if (live) setNotices(expiryNotices(ws, t)) }, () => { if (live) setNotices([]) })
    return () => { live = false }
  }, [ws, active, tokensVersion])

  const notFound = !allowed || missing
  // An org admin who is not a member waits for the summary (it answers 404 for a missing workspace).
  const ready = active && !notFound && (!!mine || (summary && summary.id === ws))
  const name = (summary && summary.id === ws && summary.name) || (mine && mine.name) || ws
  const inWs = parseWsPath(location.pathname)
  const nodeId = inWs && inWs.tail.startsWith('/context-catalog/') ? inWs.tail.slice('/context-catalog/'.length).split('/')[0] : null
  const departmentName = (summary && summary.id === ws && summary.department_name) || (mine && mine.department_name) || null
  const orgName = (useStore.getState().catalogContext || {}).org_name
  const crumbs = breadcrumbs(location.pathname, nodeId ? explorerCrumbPath(nodeId, nodes, trail) : null, { workspaceName: name, shared: !local, departmentName: local && (workspaces || []).length <= 1 ? null : departmentName, departmentTo: isAdmin ? '/account/departments' : '', organizationName: orgName })
  const topBar = (
    <TopBar mode="shared" local={local} workspace={notFound ? null : { id: ws, name }} workspaces={workspaces} canManage={isAdmin}
      onSwitch={id => navigate(switchTarget(location.pathname, id))} breadcrumbs={crumbs}
      scope={ready && !local ? 'All bound catalogs' : false} user={user} notices={notices} />
  )
  if (notFound) {
    const home = homeWorkspace(workspaces)
    return (
      <AppShell area="workspace" areas={areaTabs(home, isAdmin, delegated, adminLanding(ctx, roleView))} nav={home ? workspaceNavFor(home, ctx, roleView) : []} topBar={topBar}>
        <ToastContainer />
        <NotFoundPanel title="Workspace not found" body="It does not exist, or you are not a member."
          action={home ? { label: 'Open my workspace', to: wsPath(home) } : (isAdmin ? { label: 'Admin console', to: '/account' } : undefined)} />
      </AppShell>
    )
  }
  return (
    <AppShell area="workspace" areas={areaTabs(ws, isAdmin, delegated, adminLanding(ctx, roleView))} nav={workspaceNavFor(ws, ctx, roleView)} topBar={topBar}>
      <ToastContainer />
      {!ready ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Opening the workspace…</div> : (
        <ErrorBoundary key={wsViewKey(ws, scopeEpoch)}>
        <Routes>
          <Route index element={<RoleLanding ws={ws}><OverviewHub /></RoleLanding>} />
          {PAGE_ROUTES.map(([p, el]) => <Route key={p} path={p} element={gated(p, el)} />)}
          <Route path="context-catalog" element={<Explore />} />
          <Route path="context-catalog/:nodeId" element={<Explore />} />
          <Route path="context-catalog/:nodeId/:tab" element={<Explore />} />
          <Route path="explore/*" element={<CatalogToExplore ws={ws} />} />
          <Route path="data-catalog/*" element={<CatalogToExplore ws={ws} />} />
          <Route path="settings" element={<WorkspaceSettings />} />
          <Route path="settings/:tab" element={<WorkspaceSettings />} />
          <Route path="tools" element={<SharedOnlyGate probe="wsTools" ws={ws}><WorkspaceTools /></SharedOnlyGate>} />
          <Route path="prompts" element={<PromptsPage />} />
          <Route path="agents" element={<SharedOnlyGate probe="wsAgents" ws={ws}><WorkspaceAgents /></SharedOnlyGate>} />
          <Route path="projects" element={<SharedOnlyGate probe="wsProjects" ws={ws}><WorkspaceProjects /></SharedOnlyGate>} />
          <Route path="monitor" element={<WorkspaceMonitor />} />
          <Route path="catalog/*" element={<CatalogToExplore ws={ws} />} />
          <Route path="*" element={<Navigate to={wsPath(ws)} replace />} />
        </Routes>
        </ErrorBoundary>
      )}
    </AppShell>
  )
}

// /account/* (the Account console) and R1's /admin/* in shared mode: org-level, outside any workspace (no
// X-CC-Workspace header).
function AccountArea({ admin = false, page = null }) {
  const location = useLocation()
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const workspaces = useStore(s => s.workspaces)
  const scopeEpoch = useStore(s => s.scopeEpoch)
  const crumbName = useStore(s => s.crumbName)
  const crumbChild = useStore(s => s.crumbChild)
  const isAdmin = !!ctx && ctx.role === 'admin'
  const local = localWorkspacesOn(ctx)
  const scopes = useMyScopes(!!ctx && !isAdmin && !local)  // D-E1: a delegated admin sees only their department pages (shared mode)
  // Local install: the Account area is the administrator's. Any other account sees an explanation (the server answers 403
  // account_only), except on /control-tower, the local roll-up every local account may open. Either way they stay in the
  // workspace shell, with its navigation.
  const refused = local && !isAdmin && !page
  // The local roll-up is a workspace-level page: opened from the workspace sidebar it keeps that sidebar (an admin used to be
  // switched into the Account area by it).
  const asWorkspace = local && (!isAdmin || location.pathname === '/control-tower' || location.pathname === '/settings')   // /settings is the Workspace settings row's page
  const outside = currentWorkspace() === null
  useLayoutEffect(() => { if (currentWorkspace() !== null) setWorkspace(null) }, [])
  const home = homeWorkspace(workspaces)
  const topBar = (
    <TopBar mode="shared" breadcrumbs={breadcrumbs(location.pathname, null, { detailName: crumbName, childName: crumbChild, organizationName: useStore.getState().catalogContext && useStore.getState().catalogContext.org_name })}
      scope={admin && !local ? 'Organization' : false} user={user} />
  )
  const roleView = useStore(s => s.roleView)  // role-based views: narrows the sidebar only when the server says so
  const nav = local ? (asWorkspace ? workspaceNavFor(home, ctx, roleView) : accountNavFor(ctx, roleView)) : filterAccountSections(delegatedAccountNav(accountNav, scopes, isAdmin), roleView)
  return (
    <AppShell area={asWorkspace ? 'workspace' : 'account'} areas={areaTabs(home, isAdmin, administers(scopes) ? delegatedHome(scopes) : false, adminLanding(ctx, roleView))} nav={nav} topBar={topBar}>
      <ToastContainer />
      {refused && (
        <EmptyState testid="account-refused" title="The Admin console is for the local administrator"
          body="Your account is not an administrator on this install, so the server refuses these pages (403 account_only). Ask the administrator to change workspaces, users, roles or tokens."
          action={home ? { label: 'Open my workspace', to: wsPath(home) } : undefined} />
      )}
      {outside && !refused && page && <ErrorBoundary key={scopeEpoch}>{page}</ErrorBoundary>}
      {outside && !refused && !page && (
        <ErrorBoundary key={scopeEpoch}>
        {admin ? (
          <Routes>
            <Route path="users" element={<Navigate to="/account/users" replace />} />{/* one Users page in shared mode */}
            {ADMIN_ROUTES.filter(([p]) => p !== 'users').map(([p, el]) => (p
              ? <Route key={p} path={p} element={<AdminGate>{el}</AdminGate>} />
              : <Route key="index" index element={<AdminGate>{el}</AdminGate>} />))}
            <Route path="*" element={<Navigate to="/admin" replace />} />
          </Routes>
        ) : (
          <Routes>
            {/* the console opens on the organization tree; the old console home (Admin home) is gone: /account/home redirects to it; Get started is the first row above the groups */}
            <Route index element={<Navigate to="/account/organization" replace />} />
            <Route path="workspaces" element={<AccountWorkspaces />} />
            <Route path="home" element={<Navigate to="/account/organization" replace />} />{/* the old console home: no sidebar row; its URL opens the organization tree */}
            <Route path="departments" element={<AccountDepartments />} />
            <Route path="organization" element={<AccountOrganization />} />
            <Route path="workspaces/:ws" element={<AccountWorkspaceDetail />} />
            <Route path="workspaces/:ws/:tab" element={<AccountWorkspaceDetail />} />
            <Route path="users" element={<AccountUsers />} />
            <Route path="roles" element={<AccountRoles />} />
            <Route path="access-reviews" element={<AccountAccessReviews />} />
            <Route path="access-reviews/:reviewId" element={<AccountAccessReviews />} />
            <Route path="groups" element={<AccountGroups />} />
            <Route path="groups/:grp" element={<AccountGroupDetail />} />
            <Route path="catalogs" element={<AccountCatalogs />} />
            <Route path="catalogs/:catalogId" element={<AccountCatalogDetail />} />
            <Route path="catalogs/:catalogId/:tab" element={<AccountCatalogDetail />} />
            <Route path="catalogs/:catalogId/schemas/:namespaceId" element={<AccountCatalogDetail />} />
            <Route path="tokens" element={<AccountTokens />} />
            <Route path="identity" element={<SharedOnlyGate probe="accountIdentity"><AccountIdentity /></SharedOnlyGate>} />
            <Route path="connectors" element={<SharedOnlyGate probe="accountConnectors"><AccountConnectors /></SharedOnlyGate>} />
            <Route path="gateways" element={<SharedOnlyGate probe="accountGateways"><AccountGateways /></SharedOnlyGate>} />
            <Route path="data-plane" element={<SharedOnlyGate probe="accountDataPlane"><AccountDataPlane /></SharedOnlyGate>} />
            <Route path="reconciliation" element={<AccountReconciliation />} />
            <Route path="tools" element={<SharedOnlyGate probe="accountTools"><AccountTools /></SharedOnlyGate>} />
            <Route path="tools/:tab" element={<SharedOnlyGate probe="accountTools"><AccountTools /></SharedOnlyGate>} />
            <Route path="capabilities" element={<SharedOnlyGate probe="accountCapabilities"><AccountCapabilities /></SharedOnlyGate>} />
            <Route path="features" element={<AccountFeatures />} />
            <Route path="setup" element={<AccountSetup />} />
            <Route path="get-started" element={<OnboardingPage sections={nav} />} />
            <Route path="models" element={<AccountModelConnections />} />
            <Route path="extensions" element={<AccountExtensions />} />
            <Route path="compliance-frameworks" element={<AccountComplianceFrameworks />} />
            <Route path="agentic-posture" element={<AccountAgenticPosture />} />
            <Route path="integrations" element={<AccountIntegrations />} />
            {/* the instance Settings pages, rows of the Admin console (in a local install they keep their /settings URLs) */}
            <Route path="configuration" element={local ? <Navigate to="/settings/configuration" replace /> : <ConfigurationPage />} />
            <Route path="evaluation" element={local ? <Navigate to="/settings/evaluation" replace /> : <EvaluationSettingsPage />} />
            <Route path="incident-detector" element={local ? <Navigate to="/settings/incident-detector" replace /> : <IncidentDetectorPage />} />
            <Route path="telemetry" element={local ? <Navigate to="/settings/telemetry" replace /> : <TelemetryPage />} />
            <Route path="telemetry/schema" element={local ? <Navigate to="/settings/telemetry/schema" replace /> : <TelemetrySchemaPage />} />
            <Route path="telemetry/me" element={local ? <Navigate to="/settings/telemetry/me" replace /> : <TelemetryMySettingsPage />} />
            <Route path="privacy" element={local ? <Navigate to="/settings/privacy" replace /> : <PrivacyPage />} />
            <Route path="privacy/custody" element={local ? <Navigate to="/settings/privacy/custody" replace /> : <PrivacyCustodyPage />} />
            <Route path="agents" element={<SharedOnlyGate probe="accountAgents"><AccountAgents /></SharedOnlyGate>} />
            {/* product-word URLs of renamed pages (ds/routeAliases.js VOCAB_ALIASES) */}
            <Route path="capmesh" element={<Navigate to="/account/capabilities" replace />} />
            <Route path="collections" element={<Navigate to="/account/catalogs" replace />} />
            <Route path="data-connectors" element={<Navigate to="/account/connectors" replace />} />
            <Route path="agents/:tab" element={<SharedOnlyGate probe="accountAgents"><AccountAgents /></SharedOnlyGate>} />
            <Route path="cost" element={<AccountCost />} />
            <Route path="cost/:tab" element={<AccountCost />} />
            <Route path="cost/w/:ws" element={<AccountCostWorkspace />} />
            <Route path="cost/w/:ws/:tab" element={<AccountCostWorkspace />} />
            <Route path="settings" element={local ? <Navigate to="/settings" replace /> : <AccountSettings />} />
            <Route path="settings/all" element={local ? <Navigate to="/settings/configuration" replace /> : <AllSettings />} />
            <Route path="audit" element={<AccountAudit />} />
            <Route path="monitor" element={local ? <Navigate to="/control-tower" replace /> : <AccountControlTower />} />
            <Route path="departments/:dep/monitor" element={<AccountDepartmentMonitor />} />
            <Route path="*" element={<Navigate to="/account" replace />} />
          </Routes>
        )}
        </ErrorBoundary>
      )}
    </AppShell>
  )
}

// An unprefixed page URL in shared mode: the same page in my remembered (or first) workspace, query and hash kept;
// with no workspace, an empty state.
function LegacyToWorkspace() {
  const location = useLocation()
  const ctx = useStore(s => s.catalogContext)
  const user = useStore(s => s.user)
  const workspaces = useStore(s => s.workspaces)
  const to = legacyRedirect(location.pathname, location.search, location.hash,
    { mode: 'shared', remembered: rememberedWorkspace(), workspaces })
  if (to) return <Navigate to={to} replace />
  const isAdmin = !!ctx && ctx.role === 'admin'
  return (
    <AppShell area="workspace" areas={areaTabs(null, isAdmin, false, adminLanding(ctx, null))} nav={[]}
      topBar={<TopBar mode="shared" breadcrumbs={[{ label: 'Workspaces', to: location.pathname }]} user={user} />}>
      <EmptyState testid="no-workspace" title="You are not in a workspace yet"
        body="Ask an org admin to add you to a workspace."
        action={isAdmin ? { label: 'Open the Admin console', to: '/account' } : undefined} />
    </AppShell>
  )
}

// The pages a local install already serves at unprefixed URLs and that are not workspace pages: the local roll-up and the
// install's own settings. With the workspace shell they keep their URL and are drawn inside it (Account area; the workspace
// area for an account that is not the administrator).
const LOCAL_PAGES = [
  ['/control-tower', <LocalControlTower />], ['/settings', <Settings />], ['/settings/configuration', <ConfigurationPage />],
  ['/settings/evaluation', <EvaluationSettingsPage />], ['/settings/incident-detector', <IncidentDetectorPage />], ['/settings/telemetry', <TelemetryPage />],
  ['/settings/telemetry/schema', <TelemetrySchemaPage />], ['/settings/telemetry/me', <TelemetryMySettingsPage />],
  ['/settings/privacy', <PrivacyPage />], ['/settings/privacy/custody', <PrivacyCustodyPage />],
]

function SharedApp() {
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  return (
    <>
    <PageViewReporter />
    <RoleViewSync />
    <ViewAsBanner />
    <SampleBanner />
    <Suspense fallback={<PageLoading />}>
    <Routes>
      <Route path="/device" element={<DeviceApprove />} />
      {local && LOCAL_PAGES.map(([p, el]) => <Route key={p} path={p} element={<AccountArea page={el} />} />)}
      <Route path="/profile" element={<AccountArea page={<ProfilePage />} />} />
      <Route path="/profile/:username" element={<AccountArea page={<ProfilePage />} />} />
      <Route path="/w/:ws/*" element={<WorkspaceArea />} />
      <Route path="/account/*" element={<AccountArea />} />
      <Route path="/admin/*" element={<AccountArea admin />} />
      <Route path="*" element={<LegacyToWorkspace />} />
    </Routes>
    </Suspense>
    </>
  )
}

const STARTED_AT = typeof window !== 'undefined' ? window.location.pathname : ''

export default function App() {
  // Select only the (stable) actions App needs. A bare `useStore()` here
  // subscribed the whole app shell to every store change, so each SSE event
  // re-rendered the entire tree.
  const setConnected = useStore(s => s.setConnected)
  const ingestLiveEvents = useStore(s => s.ingestLiveEvents)
  const updateLiveAb = useStore(s => s.updateLiveAb)
  const setStoreUser = useStore(s => s.setUser)
  const setPermissions = useStore(s => s.setPermissions)
  const [user, setUser] = useState(null)
  const [authChecked, setAuthChecked] = useState(false)
  // /#/sso?code=...: taken out of the address bar before any request (see ssoSignIn.takeSsoCode)
  const [ssoCode, setSsoCode] = useState(() => takeSsoCode())
  const setCatalogContext = useStore(s => s.setCatalogContext)
  const setCatalogNodes = useStore(s => s.setCatalogNodes)
  const scopeEpoch = useStore(s => s.scopeEpoch)
  const setScopeEpoch = useStore(s => s.setScopeEpoch)
  const ctx = useStore(s => s.catalogContext)
  const workspaces = useStore(s => s.workspaces)
  const setWorkspaces = useStore(s => s.setWorkspaces)
  const workspacesVersion = useStore(s => s.workspacesVersion)
  // The shell waits for the install mode (and, in shared mode, my workspaces) before choosing the R1 app or the
  // workspace app; a server without workspaces (404, 503, unreachable) keeps the R1 app, any other failure of the first
  // read shows an error with a retry (keepsR1App).
  const [ctxDone, setCtxDone] = useState(false)
  const [wsDone, setWsDone] = useState(false)
  const [wsError, setWsError] = useState('')
  const [wsRetry, setWsRetry] = useState(0)
  const wsLoaded = useRef(false)

  // Preferences kept on the account (Profile page): applied once after sign-in; a non-default landing page opens only when the
  // dashboard was started at its front page (the path at load, before any redirect of the shell).
  const goTo = useNavigate()
  useEffect(() => {
    if (!user) return undefined
    let live = true
    syncProfilePrefs().then(p => {
      if (!live) return
      const to = landingTarget(p, STARTED_AT)
      markLandingDone()
      if (to) goTo(to, { replace: true })
    })
    return () => { live = false }
  }, [user && user.username])

  // A scope change bumps the epoch: the routed page remounts (its old requests were aborted) and the stream reconnects.
  useEffect(() => scope.subscribe((_, epoch) => setScopeEpoch(epoch)), [])

  // The shell's context (install mode, role, org-wide access); read again on a scope change, which aborts it if it is
  // still in flight.
  useEffect(() => {
    if (!user) return
    apiFetch('/api/catalog/context').then(r => (r.ok ? r.json() : null)).then(d => { if (d) setCatalogContext(d); setCtxDone(true) })
      .catch(e => { if (!isScopeChange(e)) setCtxDone(true) })
  }, [user, scopeEpoch])

  // The catalog nodes for the selector and search, once the request's workspace is known: in shared mode only after
  // my workspaces are read and the routed area has set (or cleared) X-CC-Workspace, so the tree is never answered for
  // another workspace (the server's default, ws_default) and never resets a remembered scope against it. One read per
  // epoch, shared with the explorer's (catalogApi.tree); a scope or workspace change aborts it.
  // The workspace shell: shared mode, or local mode with workspace_ui (ds/workspaceMode.js); otherwise the R1 app.
  const shellOn = workspaceShellOn(ctx)
  useEffect(() => {
    if (!user || !ctxDone || (shellOn && !wsDone)) return
    catalogApi.tree().then(n => { setCatalogNodes(n); const ok = scopeInTree(scope.scope, n); if (ok !== scope.scope) setScope(ok) }).catch(() => {})
  }, [user, scopeEpoch, ctxDone, shellOn, wsDone])

  // Shared mode: my workspaces (GET /api/workspaces). A server that does not offer them keeps the R1 app.
  useEffect(() => {
    if (!user || !shellOn) return undefined
    let live = true
    wsApi.myWorkspaces().then(list => { if (live) { wsLoaded.current = true; setWsError(''); setWorkspaces(list); setWsDone(true) } })
      .catch(e => {
        if (!live) return
        if (isScopeChange(e)) { setWsRetry(n => n + 1); return }
        if (!wsLoaded.current) {
          setWorkspaces(null)
          setWsError(keepsR1App(e) ? '' : (e.message || 'unavailable'))
        }
        setWsDone(true)
      })
    return () => { live = false }
  }, [user, shellOn, workspacesVersion, wsRetry])

  // Check the session on mount: the cookie (or a token an older version kept on disk, which this call turns into the cookie)
  useEffect(() => {
    apiFetch('/api/auth/me', { keepSession: true })
      .then(r => (r.status === 401 ? { authenticated: false } : r.json()))  // signed out: show the login screen
      .then(data => {
        if (data && data.authenticated) {
          markSignedIn()
          const u = { username: data.username, role: data.role }
          setUser(u)
          setStoreUser(u)
          loadPermissions()
        } else clearAuth()
        setAuthChecked(true)
      })
      .catch(() => setAuthChecked(true))
  }, [])

  useEffect(() => {
    const out = () => {
      setUser(null); setStoreUser(null); setPermissions(null)
      wsLoaded.current = false; setWorkspaces(null); setWsDone(false); setWsError(''); setCtxDone(false)
    }
    window.addEventListener('cc-signed-out', out)
    return () => window.removeEventListener('cc-signed-out', out)
  }, [])

  // The registered actions this role holds (the Rust core's effective_permissions); the UI draws its controls from them.
  const loadPermissions = () => {
    apiFetch('/api/auth/permissions', { keepSession: true })
      .then(r => (r.ok ? r.json() : null))
      .then(d => setPermissions(d && d.permissions))
      .catch(() => {})
  }

  const handleLogin = (u) => {
    setUser(u)
    setStoreUser(u)
    loadPermissions()
  }

  // Only connect SSE after user is authenticated
  useEffect(() => {
    if (!user) return

    let es = null
    let dead = false
    let retry = null
    // Guard toasts: at most 3 per 10 s across SSE messages (blocks first), overflow summarized once.
    const guardToasts = guardToastLimiter()

    // A browser allows 6 connections per site and each open SSE holds one for good: with several dashboard
    // tabs open, page fetches queue forever. Hidden tabs therefore close their stream and reopen it when shown.
    function disconnect() {
      clearTimeout(retry)
      retry = null
      if (es) { es.close(); es = null }
      setConnected(false)
    }

    function connect() {
      if (dead || es || document.hidden) return
      try {
        es = createEventSource()
        es.onopen = () => setConnected(true)
        es.onerror = () => {
          disconnect()
          if (!dead) retry = setTimeout(connect, 3000)
        }
        es.onmessage = (evt) => {
          try {
            const data = JSON.parse(evt.data)
            // The server coalesces a burst of pushes into ONE message
            // {type: 'batch', events: [...]}; unpack it so every consumer
            // still sees each inner event, but update the store once.
            const events = data && data.type === 'batch' && Array.isArray(data.events) ? data.events : [data]
            for (const e of events) {
              if (e && (e.type === 'ab_start' || e.type === 'ab_event' || e.type === 'ab_complete')) {
                updateLiveAb(e)
              }
            }
            for (const t of guardToasts(events)) window.dispatchEvent(new CustomEvent('cc-toast', { detail: t }))
            ingestLiveEvents(events)
          } catch (_) {}
        }
      } catch (_) {
        es = null
        if (!dead) retry = setTimeout(connect, 3000)
      }
    }

    const onVisibility = () => (document.hidden ? disconnect() : connect())
    document.addEventListener('visibilitychange', onVisibility)
    connect()
    return () => {
      dead = true
      document.removeEventListener('visibilitychange', onVisibility)
      disconnect()
    }
  }, [user, scopeEpoch])

  if (!authChecked || (user && (!ctxDone || (shellOn && !wsDone)))) {
    return (
      <PreAuth><div className="cc-pre-wait">Loading...</div></PreAuth>
    )
  }

  if (!user && ssoCode) {
    return <SsoComplete code={ssoCode} onLogin={handleLogin} onDone={() => setSsoCode('')} />
  }

  if (!user) {
    return <Login onLogin={handleLogin} />
  }

  if (shellOn && wsError) {
    return (
      <PreAuth testid="workspaces-error">
        <div className="cc-pre-card center">
          <div className="cc-pre-bad">Could not load your workspaces</div>
          <Alert>{wsError}</Alert>
          <button type="button" onClick={() => { setWsError(''); setWsDone(false); setWsRetry(n => n + 1) }} className="cc-pre-btn ghost">
            Try again
          </button>
        </div>
      </PreAuth>
    )
  }

  // Local mode without the workspace shell (flag off, or an older server), or a shared server that does not offer
  // workspaces: the R1 app exactly as before.
  if (!shellOn || !Array.isArray(workspaces)) return <LegacyApp scopeEpoch={scopeEpoch} />
  return <SharedApp />
}
