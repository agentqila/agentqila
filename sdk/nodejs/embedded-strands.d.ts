// Types for context-compiler/embedded/strands: Strands Agents for TypeScript (`@strands-agents/sdk`) under the embedded runtime (C3 R5b).
// The framework types are left structural (`any`) so this file needs none of the optional peers installed.
import type { Runtime, RefusedError } from './embedded'

/** The structural assumptions checked (FM27). */
export declare const REQUIRES: readonly (string | [label: string, check: () => unknown])[]

export interface BindingOptions {
  /** The person's `ccwt_` token this agent acts for (model calls and tool checks then require one in scope). */
  userToken?: string | null
  project?: string | null
  /** An explicit conversation id; else the digest of the session manager's session id when one is attached. */
  conversation?: string | null
}

export interface GovernAgentOptions extends BindingOptions {
  /** `'cancel'` (default): the model gets the refusal text as an error tool result and the run continues. `'raise'`: the refusal is thrown out of the invocation. */
  onToolRefused?: 'cancel' | 'raise'
  /** `Map<McpClient, server name>` (or an array of pairs): the tools of that client are keyed `mcp__<server>__<tool>`. */
  mcpServers?: Map<any, string> | Array<[any, string]> | null
}

/** Govern a Strands `Agent` and the agents reachable from it as tools. Only `AnthropicModel` and `OpenAIModel` are
 * governed; any other model class, a model router, a Graph or a Swarm is refused (`RefusedError` `unsupported_client`, 400,
 * nothing changed). Per-invocation identity: `agent.invoke(prompt, { invocationState: { cc: { userToken, project, conversation, thread } } })`.
 * Idempotent; resolves the same agent. With `rt` null (local mode) the agent is unchanged. */
export declare function governAgent<A>(rt: Runtime | null, agent: A, options?: GovernAgentOptions): Promise<A>

/** Govern a Strands model on its own (for a model that is not `agent.model` / `agent.auxModel`): its client is wrapped in
 * place and a governed proxy comes back. With `rt` null (local mode) the model is unchanged. */
export declare function governModel<M>(rt: Runtime | null, model: M, options?: BindingOptions): Promise<M>

/** The refusal behind an error, looking through `cause`. */
export declare function refusalOf(err: unknown): RefusedError | null
