// Types for context-compiler/embedded/openai-agents: the OpenAI Agents SDK (`@openai/agents`) under the embedded runtime (C3 R5).
// The framework types are left structural (`any`) so this file needs none of the optional peers installed.
import type { Runtime, RefusedError } from './embedded'

/** The structural assumptions checked (FM27). */
export declare const REQUIRES: readonly (string | [label: string, check: () => unknown])[]

export interface GovernedModelProviderOptions {
  /** An `openai` client to send through (wrapped in place, non-retryable); else one is made from the environment on first use. */
  client?: any
}

/** A `ModelProvider` whose models are `OpenAIChatCompletionsModel`s over a governed `openai` client. Names routed to other
 * libraries (`litellm/`, `any-llm/`, `aisdk/`) are refused `unsupported_client`. With `rt` null (local mode) the client is ungoverned. */
export declare class GovernedModelProvider {
  constructor(rt: Runtime | null, options?: GovernedModelProviderOptions)
  readonly rt: Runtime | null
  /** The governed `openai` client (made on first use). */
  readonly client: any
  /** Once on, always on: a call with no person in scope is refused `acting_required`. */
  requirePerson(): void
  getModel(modelName?: string): Promise<any>
  close(): Promise<void>
}
export declare function governedModelProvider(rt: Runtime | null, options?: GovernedModelProviderOptions): GovernedModelProvider

export interface GovernAgentOptions {
  /** `'result'` (default): the model gets the refusal text and the run continues. `'raise'`: `ToolInputGuardrailTripwireTriggered`
   * (the SDK wraps it in a `ToolCallError`; the tripwire is its `.error`). */
  onToolRefused?: 'result' | 'raise'
}

/** Govern an agent and everything reachable from it (handoffs, `agentAsTool` agents): a tool input guardrail on every function
 * tool and MCP server. Idempotent; the same agent comes back. Throws RefusedError `unsupported_client` / `model_ungoverned`
 * (400, nothing changed) for what cannot be governed. With `rt` null (local mode) the agent is unchanged. */
export declare function governAgent<A>(rt: Runtime | null, agent: A, options?: GovernAgentOptions): A

/** `agent.asTool(options)`, remembered so `governAgent` can reach the agent. */
export declare function agentAsTool(agent: any, options?: any): any

export interface RunnerOptions {
  userToken?: string | null
  project?: string | null
  /** An explicit conversation id; else the digest of `session.getSessionId()` / `conversationId`. */
  conversation?: string | null
  /** The `RunConfig`; `modelProvider` is forced to this runtime's and `toolExecution.preApprovalInputGuardrails` set. */
  runConfig?: Record<string, any>
  /** Anything else is a `Runner.run` option (`context` may hold `cc: { userToken, project, conversation, thread }`). */
  [runOption: string]: any
}

/** `Runner` under the embedded runtime: each call is its own run. With `rt` null (local mode) the plain `Runner` call. */
export declare const ccRunner: {
  run(rt: Runtime | null, agent: any, input: any, options?: RunnerOptions): Promise<any>
  runStreamed(rt: Runtime | null, agent: any, input: any, options?: RunnerOptions): Promise<any>
}

/** The refusal behind an error, looking through `cause`. */
export declare function refusalOf(err: unknown): RefusedError | null
export declare function checkModelName(rt: Runtime | null, name?: string | null, client?: unknown): string
