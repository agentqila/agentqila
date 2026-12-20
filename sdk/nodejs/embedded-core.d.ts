// Types for context-compiler/embedded-core (cc-identity contract 4, cc-embed). Keys are the core's snake_case JSON keys.
//
// Failure rule: nothing throws but `loadEmbedded()` (EmbeddedUnavailable, when the addon is missing). A `Call` method
// that cannot be answered gives a refusal (never `action: 'forward'`); a reply that cannot be answered is withheld.
export declare const RUNTIME_CONTRACT: 4
export declare const EMBED_CONTRACT: 1
export declare const UNSUPPORTED_CORE: 'unsupported_core'
export declare const RUNTIME_OPS: string[]
export declare const EMBED_OPS: string[]

/** `{ok: true, ...}`, or the closed answer `{ok: false, error, refuse, status}`. */
export type Answer = { ok: true; [key: string]: unknown } | { ok: false; error?: string; refuse?: string; status?: number; [key: string]: unknown }

export interface RuntimeConfig {
  /** 64 hex characters (32 bytes); vault tokens live for one call, so any secret random key will do. */
  vault_key: string
  workspace_name?: string
  /** Extra moderation lexicon lines (`category<TAB>pattern<TAB>exclude`). */
  lexicon?: string
  max_tracked?: number
}
export interface Lease {
  workspace: string; period: string; micros: number; spent_snapshot_micros: number; limit_micros: number
  warn_pct: number; enforce: 'block' | 'warn'; exhausted: boolean
}
export interface Step { component: string; action: string }
export interface Refusal {
  status: number; code: string | null; component: string; body: unknown; headers: [string, string][]
}
export interface Admission {
  ok: boolean
  action: 'forward' | 'refuse'
  /** The bytes to send on when the runtime changed them, else null. */
  body: Uint8Array | null
  refuse: Refusal | null
  wait_ms: number
  steps: Step[]
  code?: string
  error?: string
}
export interface ReplyAnswer { ok: boolean; body: Uint8Array | null; refuse: Refusal | null; error?: string }
export interface Frame { event: string | null; data: string }
export interface FramesAnswer { ok: boolean; frames: Frame[]; error?: string }
export interface UsageAnswer { ok: boolean; debit_micros: number; verdict: unknown; recorded: boolean; error?: string }
export interface Closed { ok: boolean; decision_summary: string | null; records: Record<string, unknown>[]; steps: Step[]; error?: string }
export type Headers = Record<string, string> | [string, string][] | Map<string, string> | null | undefined

export interface ToolExecution {
  ok: boolean
  outcome: 'allowed' | 'withheld'
  reason: string
  records: Record<string, unknown>[]
  error?: string
}
export declare class Call {
  pre(path: string, headers: Headers, body: Uint8Array | string): Admission
  admit(body: Uint8Array | string): Admission
  reply(status: number, body: Uint8Array | string): ReplyAnswer
  event(data: string, event?: string | null): FramesAnswer
  finish(): FramesAnswer
  /** C3 R3 CT13: an OpenAI chat stream was ended with the guard's marker after a failure; stop reading upstream. */
  readonly ended: boolean
  usage(usage: Record<string, unknown>, now: number): UsageAnswer
  close(): Closed
}
export declare class Runtime {
  /** The verified token's lifetime in seconds (null when built from a payload). */
  readonly ttlS: number | null
  facts(): Record<string, unknown> | null
  setLease(lease: Lease | null): Answer
  /** Take over `other`'s lease (a newer bundle replacing `other`; one lease book, its debits carried over). */
  adoptLease(other: Runtime): Answer
  leaseStatus(now: number): Answer
  /** The verdict for running one tool now (never an allow on any failure). */
  toolExecute(requestId: string, now: number, key: string, runId?: string | null, server?: string | null): ToolExecution
  /** A framework thread id's conversation id under the runtime's vault key, or null. */
  conversationId(framework: string, thread: string): string | null
  call(requestId: string, now: number, runId?: string | null): Call
}
export interface Started { runtime: Runtime | null; answer: Answer }
export interface OpenArgs {
  token: string
  keys: { kid: string; public: string }[]
  iss: string
  aud: string[]
  config: RuntimeConfig
  lease?: Lease | null
  nowServer?: number | null
}

export declare class EmbeddedUnavailable extends Error { cause: unknown }
export declare class Embedded {
  readonly supported: boolean
  runtimeHandle(op: string, fields?: Record<string, unknown>): Answer
  runtimeKeygen(seed: string): Answer
  runtimeSign(fields: Record<string, unknown>): Answer
  runtimeVerify(fields: Record<string, unknown>): Answer
  handle(op: string, fields?: Record<string, unknown>): Answer
  openRuntime(args: OpenArgs & { turns?: unknown }): Started
  runtimeFromPayload(payload: string, config: RuntimeConfig, lease?: Lease | null, turns?: unknown): Started
  /** A turn book for a host runtime (see `openRuntime`'s `turns`); null when the core lacks it. */
  newTurns(cap?: number): unknown
}
export declare function loadEmbedded(opts?: { loadNative?: () => unknown }): Embedded
