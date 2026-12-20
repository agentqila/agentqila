import { useStore } from '../../store'
import EmptyState from '../../components/ds/EmptyState'
import PageFrame from '../../components/ds/PageFrame'
import { LOCAL_BANNER, localWorkspacesOn } from '../../ds/workspaceMode'

// The Admin console is for org admins (the server answers 403 account_only to anyone else).
export function AccountGate({ children }) {
  const user = useStore(s => s.user)
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  if (user?.role !== 'admin') {
    return <EmptyState testid="account-refused" title={local ? 'The Admin console is for the local administrator' : 'The Admin console is for org admins'}
      body={local ? 'Your account is not an administrator on this install, so the server refuses these pages (403 account_only).'
        : 'Ask an org admin to change workspaces, users, groups, catalogs or tokens.'} />
  }
  return children
}

// The one line of the Account > Workspaces and Departments pages on a local install: what these levels are and are not.
export function LocalInstallBanner() {
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  if (!local) return null
  return <p className="text-xs text-sky-200 rounded border border-sky-500/30 bg-sky-500/[0.07] px-3 py-2" data-testid="local-install-banner" role="note">{LOCAL_BANNER}</p>
}

export function PageHeader({ title, children, testid, about }) {
  return <PageFrame heading={<h1 className="text-lg font-bold text-white">{title}</h1>} about={about} actions={children} testid={testid || 'page-frame'} />
}

export function principalOptions(principals, kinds = ['user', 'group']) {
  return (principals || []).filter(p => kinds.includes(p.kind) && p.status !== 'disabled')
    .map(p => ({ value: p.id, label: p.kind === 'group' ? `grp: ${p.display_name}` : p.display_name,
      hint: p.display_name !== p.id ? p.id : undefined }))
}
