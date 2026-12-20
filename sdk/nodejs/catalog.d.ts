// Types for context-compiler/catalog (cc-catalog contracts 1-4). Keys are the core's snake_case JSON keys.
//
// Failure rule: nothing here fails open. Every error is a denial (`allowed: false`, a refused request, an unforwarded
// reply, a dropped event) carrying the error code; only snapshot building, tokenMint and tokenHash throw CatalogError.
export declare const CONTRACT_VERSION: 3
export declare const WS_CONTRACT: 2
export declare const PRJ_CONTRACT: 4
export declare const ASSET_CONTRACT: 5
export declare const MCP_CONTRACT: 6
export declare const A2A_CONTRACT: 7
export declare const R1_CONTRACT: 1
export declare const UNSUPPORTED_CORE: 'unsupported_core'
export type Shape = 'anthropic_messages' | 'openai_chat' | 'openai_responses'
export declare const SHAPES: Shape[]

export interface HierarchyNode { id: string; parent?: string | null; name: string }
export interface Grant { scope: string; privilege: 'browse' | 'read' | 'content' | 'manage' }
export interface Principal2 {
  sub: string; role: string; kind?: string; groups?: string[]; grants?: Grant[]; status?: string
  memberships?: Array<{ workspace: string; ws_role?: string; via?: string | null }>; [key: string]: unknown
}
export type Chain = Principal2 | Principal2[]
export interface Registration { asset_id: string; kind: 'tool' | 'mcp_server'; name: string; namespace: string }
export interface SnapshotParts {
  workspaces?: Array<{ id: string; name: string; status: string }>
  bindings?: Array<{ workspace: string; catalog: string; access: string }>
  registry?: Registration[]
  unregistered?: 'allow' | 'withhold'
  projects?: Project[]
  assets?: AssetRef[]
}
export interface AssetRef { id: string; namespace: string }
export interface AssetDecision { allowed: boolean; reason: string; effective: unknown; chain_failed: number | null }
/** The target agent's gateway state for agentDecide (contract 7): its asset id, status and depth limit (1-7, default 3). */
export interface AgentState { asset: string; status: 'pending' | 'approved' | 'quarantined' | 'disabled'; max_depth?: number }
export interface AgentDecision { allowed: boolean; reason: string; chain_failed: number | null; depth: number; effective: unknown }
export interface AssetsVisible { all: boolean; assets: string[]; error?: string }
export interface Project {
  id: string; workspace: string; name: string; kind: 'team' | 'personal'; members?: string[]; catalogs?: string[]
  status?: string; [key: string]: unknown
}
export interface ProjectEnter { allowed: boolean; reason: string; chain_failed: number | null }
export interface ProjectDecision extends ProjectEnter { effective: unknown }
export interface ProjectSummary { id: string; name: string; kind: string; workspace: string }
export interface Answer { ok: boolean; error?: string; [key: string]: unknown }
export interface Withheld { key: string; reason: string; asset_id: string | null; chain_failed: number | null }
export interface ToolFilter { allowed: string[]; withheld: Withheld[]; unregistered: string[]; error?: string }
export interface Minted { token: string; token_id: string; prefix: string; hash: string }
export interface TokenFacts {
  hash: string; workspace: string; expires_at: number; revoked: boolean; principal_status: string
  workspace_status: string; memberships?: Array<{ workspace: string; ws_role?: string; via?: string | null }>
}
export interface TokenCheck { allowed: boolean; reason: string; token_id: string | null }
export interface FilterAnswer {
  ok: boolean; error?: string; changed: boolean; set: Record<string, unknown>; remove: string[]; refuse: string | null
  report: { allowed: number; withheld: Withheld[]; unregistered: string[] }
}
export interface ReplyAnswer { ok: boolean; error?: string; changed: boolean; body: string | null; withheld: Withheld[] }
export interface EventAnswer {
  ok: boolean; error?: string; action: 'pass' | 'replace' | 'drop'; events: Array<{ event?: string; data: string }>
  withheld: Withheld[]
}
export interface FinishAnswer { ok?: boolean; error?: string; withheld: Withheld[]; replaced: number }

export declare class CatalogError extends Error { code: string }
export declare class CatalogUnavailable extends Error { cause: unknown }

export declare class Snapshot {
  readonly version: number
  readonly mode: 'local' | 'shared'
  handle(request: Record<string, unknown>): Answer
}
/**
 * The tool gate of one request. ALWAYS CHECK `ok` FIRST: `ok: false` forwards NOTHING for that step (not the original
 * bytes, not `body`, which is null); a `refuse` that is not null forwards nothing either. A failed `reply` says
 * `changed: true` and `body: null`; a failed `event` drops. Only `ok: true, changed: false` forwards the original reply.
 */
export declare class ToolGate {
  readonly error: string | null
  filterRequest(fields: Record<string, unknown> | string): FilterAnswer
  reply(body: string | Uint8Array | Record<string, unknown>): ReplyAnswer
  event(payload: string | Uint8Array | Record<string, unknown>): EventAnswer
  finish(): FinishAnswer
}
export interface McpGateAnswer { ok: boolean; error?: string }
export interface McpRecord { key: string; reason: string; asset_id: string | null; chain_failed: unknown; phase: 'mcp_list' | 'mcp_call'; outcome: 'withheld' | 'refused' }
export interface McpClientAnswer extends McpGateAnswer {
  action: 'forward' | 'answer' | 'list' | 'drop'
  /** JSON text to send upstream (action `forward`). */
  message: string | null
  /** JSON text to send to the client (action `answer`). */
  answer: string | null
  method: string | null
  id: unknown
  records: McpRecord[]
  allowed: string | null
}
export interface McpListAnswer extends McpGateAnswer {
  answer: string
  records: McpRecord[]
  quarantine: { digest: string } | null
}
export interface McpServerAnswer extends McpGateAnswer {
  action: 'pass' | 'drop'
  message: string | null
  reprobe: boolean
  reason: string | null
}
export interface McpState {
  status: 'approved' | 'pending' | 'quarantined'
  approved: { digest: string; tools: string[]; prompts: string[]; instructions?: string | null } | null
  observed_digest: string | null
}
/** A probe's canonical snapshot, parsed and digested once. `error` is set (and `digest` null) when it could not be built. */
export declare class McpProbe {
  readonly error: string | null
  readonly digest: string | null
}
/**
 * The MCP gate of one gateway HTTP request. ALWAYS CHECK `ok` FIRST: `ok: false` forwards nothing either way; `client`
 * and `list` then carry an `answer` (a JSON-RPC error) for the client, `server` drops.
 */
export declare class McpGate {
  readonly error: string | null
  client(message: string | Uint8Array): McpClientAnswer
  list(id: string | number, method: 'tools/list' | 'prompts/list', snapshot: McpProbe | Record<string, unknown> | string): McpListAnswer
  server(message: string | Uint8Array): McpServerAnswer
}
export declare class FailureLimiter {
  blocked(addr: string, now: number): boolean
  fail(addr: string, now: number): void
}
export declare class Catalog {
  readonly contracts: number[]
  readonly supported: boolean
  readonly assetsSupported: boolean
  handle(request: Record<string, unknown>): Answer
  snapshot(mode: string, nodes: HierarchyNode[], version: number, parts?: SnapshotParts): Promise<Snapshot>
  tokenMint(): Minted
  tokenParse(token: unknown): string | null
  tokenHash(token: string): string
  tokenCheck(token: unknown, facts: TokenFacts | null, now: number): TokenCheck
  failureLimiter(opts?: { perMinute?: number; blockS?: number; capacity?: number }): FailureLimiter
  toolFilter(snap: Snapshot, chain: Chain, workspace: string, keys: Iterable<string> | string): ToolFilter
  serverFilter(snap: Snapshot, chain: Chain, workspace: string, servers: Iterable<string> | string): ToolFilter
  skipped(snap: Snapshot): string[]
  prjEnter(snap: Snapshot, chain: Chain, project: string, within?: string): ProjectEnter
  prjDecide(snap: Snapshot, chain: Chain, project: string, scope: string, need: string, within?: string): ProjectDecision
  projectsOf(snap: Snapshot, who: Principal2): ProjectSummary[]
  assetDecide(snap: Snapshot, chain: Chain, workspace: string, asset: string, need: string): AssetDecision
  assetsVisible(snap: Snapshot, chain: Chain, workspace: string, namespace: string, need: string): AssetsVisible
  toolGate(snap: Snapshot, chain: Chain, workspace: string, shape: Shape | string): ToolGate
  readonly a2aSupported: boolean
  agentDecide(snap: Snapshot, chain: Chain, workspace: string, agentState: AgentState): AgentDecision
  namespaceReadFor(snap: Snapshot, agent: Principal2, workspace: string, namespace: string): AssetDecision
  /** Every hop of a delegated chain decided again; `agents`: one gateway state (or null) per link. */
  chainDecide(snap: Snapshot, chain: Principal2[], workspace: string,
              agents: Array<{ status: AgentState['status'], max_depth?: number } | null>):
    AgentDecision & { hop: number | null }
  readonly mcpSupported: boolean
  mcpProbe(snapshot: Record<string, unknown> | string): McpProbe
  mcpGate(snap: Snapshot, chain: Chain, workspace: string, server: string, state: McpState | string): McpGate
  /** The four-argument access decision, JSON-shaped; see crates/cc-catalog/src/decide.rs. */
  decide(request: Record<string, unknown>): Answer
  mcpSnapshot(instructions: string | null, tools: unknown[], prompts: unknown[]): Answer
  mcpDiff(old: Record<string, unknown> | null, next: Record<string, unknown>): Answer
  /** Tests and fixtures only. */
  toolGateFromVerdicts(shape: Shape | string, verdicts: Record<string, unknown> | string): ToolGate
}
export declare function loadCatalog(opts?: { loadNative?: () => unknown }): Catalog
export declare function loadNative(loader?: () => unknown): unknown
