import LiveUpdates from './ds/LiveUpdates'
import Breadcrumbs from './ds/Breadcrumbs'
import ScopeSelector from './ScopeSelector'
import WorkspaceSwitcher from './WorkspaceSwitcher'
import TopBarRight from './TopBarRight'
import { wsPath } from '../shell'

// The shared-mode top bar (spec 8): workspace switcher, breadcrumbs, scope, search, user menu with notices. In local
// mode the switcher and the scope are hidden. `local`: a local install with workspaces (always shows the current workspace; admins get New workspace). scope: false (none) or the label of the top of the scope tree.
// One row that never wraps: the breadcrumbs are the only part that shrinks (they truncate); everything else is a fixed
// icon-size control with its text in a tooltip and accessible name. Search is a field from 1400 px, an icon below.
export default function TopBar({ mode, local = false, workspace, workspaces, onSwitch, breadcrumbs, scope, user, notices, canManage }) {
  const shared = mode === 'shared'
  return (
    <header className="h-12 bg-[#0a0e17]/80 backdrop-blur-md border-b border-white/5 flex flex-nowrap items-center gap-3 px-5 sticky top-0 z-40 whitespace-nowrap" data-testid="top-bar">
      <div className="flex flex-nowrap items-center gap-3 min-w-0 flex-1">
        {shared && workspace && <div className="shrink-0"><WorkspaceSwitcher current={workspace} workspaces={workspaces} onSelect={onSwitch} canManage={canManage} canCreate={local && canManage} local={local} /></div>}
        <Breadcrumbs items={breadcrumbs} />
      </div>
      <TopBarRight user={user} notices={notices} sourcesTo={shared && workspace ? wsPath(workspace.id, '/connect/sources') : '/connect/sources'}
        leading={shared && scope ? <ScopeSelector orgLabel={scope} compact /> : null}>
        <LiveUpdates glow compact />
      </TopBarRight>
    </header>
  )
}
