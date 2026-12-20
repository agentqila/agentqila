import { Link } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import Alert from '../../components/ds/Alert'
import { accessApi } from '../../workspaceApi'
import { AccountGate, PageHeader } from './common'
import { RolesMatrix } from './AccessParts'
import CustomRolesSection from './CustomRoles'
import RolesWorkbench from './RolesWorkbench'
import { useStore } from '../../store'
import LevelChip from '../../components/ds/LevelChip'

function RolesPage() {
  const [{ data, loading, error }] = useLoad(() => accessApi.roles(), [])
  return (
    <div className="space-y-4" data-testid="account-roles">
      <PageHeader title="Roles"><LevelChip level="organization" /></PageHeader>
      <p className="text-xs text-gray-500">What each built-in role may do, read from the same action registry the server enforces (read-only). Build and assign custom roles below; assign built-in roles on <Link className="text-cyan-300" to="/account/users">Users</Link>.</p>
      {error ? <Alert>{error}</Alert> : null}
      {loading && !data ? <p className="text-xs text-gray-500" role="status">Loading…</p> : null}
      <CustomRolesSection />
      {data ? <RolesMatrix data={data} /> : null}
    </div>
  )
}

// Role-based views on (the server's catalog context `role_views`): the one merged page, the list, matrix and editor together. Off: the
// page as it was (Classic retained).  (The builder was never a route of its own: it was a section of this page, so there is no old URL to redirect.)
function WorkbenchPage() {
  return (
    <div className="space-y-4" data-testid="account-roles">
      <PageHeader title="Roles"><LevelChip level="organization" /></PageHeader>
      <RolesWorkbench />
      <RolesMatrixSection />
    </div>
  )
}

function RolesMatrixSection() {
  const [{ data }] = useLoad(() => accessApi.roles(), [])
  return data ? <details data-testid="builtin-matrix"><summary className="text-xs text-gray-400 cursor-pointer">What each built-in role may do (actions)</summary><RolesMatrix data={data} /></details> : null
}

export default function Roles() {
  const on = useStore(s => s.catalogContext && s.catalogContext.role_views === true)
  return <AccountGate>{on ? <WorkbenchPage /> : <RolesPage />}</AccountGate>
}
