// Types for context-compiler/embedded/claude-agent: the Claude Agent SDK (`@anthropic-ai/claude-agent-sdk`) under the embedded
// runtime (C3 R5). The SDK's own types are left structural (`any`) so this file needs no optional peer installed.
import type { Runtime, RefusedError } from './embedded'
import type { Relay } from './embedded-relay'

/** The structural assumptions checked (FM27). */
export declare const REQUIRES: readonly (string | [label: string, check: () => unknown])[]
/** The SUPPORTED / REQUIRES integration name. */
export declare const NAME: 'claude-agent-ts'

/** Mutable knobs (tests). `settleMs`: how long a finished turn waits for the relay to have counted the last call. */
export declare const settings: { settleMs: number }

export interface GovernOptionsOptions {
  /** The person (`ccwt_` token) the calls and tool checks act for. */
  userToken?: string | null
  project?: string | null
  /** An explicit conversation id; else the digest of the CLI session id. */
  conversation?: string | null
  /** `'deny'` (default): the model gets the refusal text and the run continues. `'raise'`: the turn ends with the RefusedError. */
  onToolRefused?: 'deny' | 'raise'
}

/** The SDK's `Options` governed by a runtime: `.options` goes to the SDK's `query`. One turn at a time. */
export declare class GovernedOptions {
  readonly rt: Runtime
  /** A governed copy of the application's options (`env` with the relay's URL, `PreToolUse` hook last). */
  options: any
  /** The loopback relay in front of the application's Anthropic base URL. */
  readonly relay: Relay
  /** The run id of the turn in progress. */
  readonly run: string
  /** The no-matcher `PreToolUse` hook: `{}` (no decision) or a denial naming the code only. Never throws. */
  preToolUse(input: any): Promise<any>
  setSession(session: string): void
  /** A new run for the turn about to start. */
  beginTurn(): string
  /** At a result message: throws `ungoverned_calls_detected`, the turn's model refusals, or (`onToolRefused: 'raise'`) a tool refusal. */
  finishTurn(result: any): Promise<void>
  /** Stop the relay. Idempotent. */
  close(): Promise<void>
}

/** `options` governed by `rt` (starts the relay; `await go.close()` when done). Local mode (`rt` null): `options` unchanged.
 * Throws RefusedError `model_ungoverned` (a base URL, provider switch or `apiKeyHelper` in `env` / inline `settings`),
 * `unsupported_client` (a custom `spawnClaudeCodeProcess`), `embedded_behind_proxy`, `unsupported_framework_version`. */
export declare function governOptions(rt: Runtime | null, options?: any, opts?: GovernOptionsOptions): Promise<GovernedOptions | any>

export interface GovernedQueryOptions extends GovernOptionsOptions {
  prompt: string | AsyncIterable<any>
  /** The SDK's `Options`, or a `GovernedOptions` of yours (which stays open). */
  options?: any | GovernedOptions
}

/** The SDK's `query` governed by `rt`: an async iterator of its messages that throws RefusedError instead of a result message
 * that went around the relay (`ungoverned_calls_detected`) or whose model call the runtime refused. The relay is closed
 * and the CLI stopped when the iterator ends, fails or is closed early. Local mode: the plain `query`. */
export declare function governedQuery(rt: Runtime | null, options: GovernedQueryOptions): AsyncGenerator<any, void, undefined>

/** Input + output tokens of a result's `usage`. */
export declare function usageTokens(usage: any): number
