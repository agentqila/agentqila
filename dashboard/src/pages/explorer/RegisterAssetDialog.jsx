import CreateDialog from '../../components/ds/CreateDialog'
import { ASSET_KIND_LABELS } from '../../ds/explorer'
import { toolKeyValid } from '../../ds/toolAccess'
import { accountApi, r1Api, replicasMessage } from '../../workspaceApi'

// "Register asset" on a schema page (slice 3 spec 5.3), for org admins. The kind decides the route: a `tool` or
// `mcp_server` in shared mode goes through slice 2's POST /api/account/tools (its answer says when every proxy has
// withheld the newly governed tool); every other kind (and local mode) through R1's POST /api/admin/catalog/assets.
// onClose({..., message}) after a registration, onClose() on cancel.

const TOOL_KINDS = new Set(['tool', 'mcp_server'])
const DONE = 'Withheld on all proxies'

export default function RegisterAssetDialog({ schemaId, schemaLabel, shared = false, onClose }) {
  return (
    <CreateDialog title="Register asset" submitLabel="Register" note={schemaLabel ? `In ${schemaLabel}` : undefined} fields={[
      { name: 'kind', label: 'Kind', type: 'select', required: true, default: 'prompt',
        options: Object.entries(ASSET_KIND_LABELS).map(([value, label]) => ({ value, label })) },
      { name: 'name', label: 'Name', type: 'text', required: true,
        help: 'A tool as the model names it; an MCP server as in mcp__<server>__<tool>; any other kind 1-128 characters.',
        validate: (v, vals) => {
          if (!TOOL_KINDS.has(vals.kind)) return null
          if (toolKeyValid(String(v).trim(), vals.kind)) return null
          return vals.kind === 'mcp_server' ? 'An MCP server name is 1-64 of A-Z a-z 0-9 _ -' : 'A tool name is 1-128 of A-Z a-z 0-9 _ . : -'
        } },
      { name: 'description', label: 'Description', type: 'textarea' }]}
      onSubmit={async v => {
        const body = { namespace_id: schemaId, kind: v.kind, name: String(v.name).trim(), description: v.description || '' }
        if (TOOL_KINDS.has(v.kind)) {
          const out = shared ? await accountApi.registerTool(body) : await r1Api.createAsset(body)
          return { ...out, message: shared || (out && out.replicas) ? replicasMessage(out, DONE) : 'Registered' }
        }
        const out = await r1Api.createAsset(body)
        return { ...out, message: 'Registered' }
      }}
      onClose={onClose} />
  )
}
