// Types for context-compiler/embedded/langchain: LangChain.js v1 + LangGraph.js under the embedded runtime (C3 R5).
// The framework types are left structural (`any`) so this file needs none of the optional peers installed.
import type { Runtime, RefusedError } from './embedded'

/** The structural assumptions checked (FM27); provider ones are checked per model. */
export declare const REQUIRES: readonly string[]

export interface GovernModelOptions {
  /** A call with no person in scope is refused `acting_required` (403). Once on, always on. */
  requireActing?: boolean
}

/** Govern a `ChatAnthropic` / `ChatOpenAI` (chat completions): its SDK clients are wrapped in place, so a refused call
 * raises the provider SDK's status error, also `instanceof RefusedError`. Another class, or the Responses API, throws
 * RefusedError `unsupported_client`. The same model comes back; with `rt` null (local mode) it is unchanged. */
export declare function governChatModel<M>(rt: Runtime | null, model: M, options?: GovernModelOptions): M

export interface GovernanceOptions {
  userToken?: string | null
  project?: string | null
  conversation?: string | null
  /** The conversation's source (digested by the core); `configurable.thread_id` when absent. */
  thread?: string | null
  /** The per-run `runtime.context[contextKey]` object may hold `userToken`, `project`, `conversation`, `thread`.
   * Default `'cc'`; `null` turns it off. */
  contextKey?: string | null
  /** `'result'` (default): a refused tool answers a `ToolMessage` with `status: 'error'`. `'raise'`: throws RefusedError. */
  onToolRefused?: 'result' | 'raise'
}

/** The `createAgent` middleware (`beforeAgent`, `wrapModelCall`, `wrapToolCall`). Put it LAST in `middleware`. With
 * `rt` null (local mode) a no-op middleware. */
export declare function governedMiddleware(rt: Runtime | null, options?: GovernanceOptions): any

/** Each tool's `invoke` asks the core before the tool runs (a raw `StateGraph` / `ToolNode`). Changes the tools in
 * place; the same array comes back. */
export declare function governTools<T extends readonly any[]>(rt: Runtime | null, tools: T, options?: GovernanceOptions): T

/** The refusal behind an error, looking through `cause` (`createAgent` wraps what a middleware throws). */
export declare function refusalOf(err: unknown): RefusedError | null
