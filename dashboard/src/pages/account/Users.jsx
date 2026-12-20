import { AccountGate } from './common'
import UsersConsole from './UsersConsole'

// The role and deactivate controls live in UserControls; they stay importable from here for the pieces that took them from this file.
export { RoleCell, ActiveCell, ResetCell } from './UserControls'

// /account/users (shared mode): the one Users page. /admin/users (local mode) renders the same component.
export default function Users() {
  return <AccountGate><UsersConsole /></AccountGate>
}
