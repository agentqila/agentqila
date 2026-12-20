import PageTabs from '../../components/ds/PageTabs'
import UsedRegistry from '../../components/ds/UsedRegistry'
import CatalogHealthStrip from '../../components/ds/CatalogHealthStrip'
import LevelPicker from '../../components/ds/LevelPicker'
import RolledUp from '../../components/ds/RolledUp'
import { ActionsListView } from '../../components/actions/ActionPanels'
import Explorer from './Explorer'
import PolicyTab from './PolicyTab'
import { browseTabs, browseDefaultTab } from '../../ds/registryView'

// The Context catalog page at its own address: the level picker (?node=), the catalog health strip, "Rolled up from below", then ONE tab row (?tab= keeps the open tab in the address):
// Actions (the actions list), What my agents use (the registry the proxy fills from traffic), Policy, and the catalog explorer.
// A node or asset address (`/context-catalog/<id>`) is the explorer alone: it is rendered by the route, not by this component.
export default function BrowseHome({ base, ...explorerProps }) {
  const body = {
    'actions': <ActionsListView />,
    'agents-use': <UsedRegistry base={base} />,
    'policy': <PolicyTab />,
    'explorer': <Explorer base={base} {...explorerProps} />,
  }
  const tabs = browseTabs().map((t) => ({ id: t.id, label: t.label, element: body[t.id] }))
  return <PageTabs base={base} mode="query" tabs={tabs} defaultTab={browseDefaultTab()} testid="browse-tabs" heading={<h1 className="text-lg font-bold text-white">Context catalog</h1>} header={<div className="space-y-4"><LevelPicker /><CatalogHealthStrip base={base} /><RolledUp base={base} /></div>} />
}
