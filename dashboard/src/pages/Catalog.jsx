// The Catalog Explorer (slice 3): `/context-catalog[/:nodeId[/:tab]]` in local mode; the workspace explorer
// (pages/workspace/Explore.jsx) renders the same component under `/w/:ws/context-catalog`.
// The bare address is Browse with its tabs (What my agents use, Catalog explorer); a node or asset address is the explorer alone.
import { useParams } from 'react-router-dom'
import Explorer from './explorer/Explorer'
import BrowseHome from './explorer/BrowseHome'

export { boundNodes } from './explorer/Explorer'

export default function Catalog() {
  const { nodeId } = useParams()
  return nodeId ? <Explorer /> : <BrowseHome base="/context-catalog" />
}
