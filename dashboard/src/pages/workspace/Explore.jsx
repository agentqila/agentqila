import { useParams } from 'react-router-dom'
import Explorer from '../explorer/Explorer'
import BrowseHome from '../explorer/BrowseHome'
import { useStore } from '../../store'
import { wsPath } from '../../shell'

// The Catalog Explorer inside a workspace (slice 3 spec 6.1): only the bound catalogs (the server limits the tree;
// the bindings from the summary limit it here too, and mark a read-only binding), "Schema" for a namespace.
export default function Explore() {
  const { ws, nodeId } = useParams()
  const summary = useStore(s => s.workspaceSummary)
  const bindings = summary && summary.id === ws && Array.isArray(summary.bindings) ? summary.bindings : undefined
  const bound = bindings ? bindings.map(b => b.catalog) : undefined
  const props = { base: wsPath(ws, '/context-catalog'), bound, bindings, ws }
  return nodeId ? <Explorer key={ws} {...props} /> : <BrowseHome key={ws} {...props} />
}
