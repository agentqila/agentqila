import { useStore } from '../store'
import LiveUpdates from './ds/LiveUpdates'
import { useLocation } from 'react-router-dom'
import { breadcrumbs, nodePath } from '../shell'
import ScopeSelector from './ScopeSelector'
import Breadcrumbs from './ds/Breadcrumbs'
import TopBarRight from './TopBarRight'

export default function Header() {
  const user = useStore(s => s.user)
  const location = useLocation()

  const catalogNodes = useStore(s => s.catalogNodes)
  const trail = useStore(s => s.explorerTrail)
  // /catalog/<id>[/<tab>]: the node's path in the tree, or an open asset's trail; the tab is not a crumb.
  const nodeId = location.pathname.startsWith('/context-catalog/') ? location.pathname.slice('/context-catalog/'.length).split('/')[0] : null
  const crumbs = breadcrumbs(location.pathname, nodeId ? (trail && trail.id === nodeId ? trail.path : nodePath(nodeId, catalogNodes)) : null)

  // One non-wrapping row: the breadcrumbs shrink (they truncate); the right cluster is shared with the shared-mode TopBar.
  return (
    <header className="h-12 bg-[#0a0e17]/80 backdrop-blur-md border-b border-white/5 flex flex-nowrap items-center gap-3 px-5 sticky top-0 z-40 whitespace-nowrap" data-testid="header">
      <div className="flex flex-nowrap items-center gap-3 min-w-0 flex-1">
        <Breadcrumbs items={crumbs} />
        <div className="shrink-0"><ScopeSelector /></div>
      </div>
      <TopBarRight user={user} clock sourcesTo="/connect/sources">
        <LiveUpdates glow compact />
      </TopBarRight>
    </header>
  )
}
