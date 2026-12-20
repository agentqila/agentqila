// Types for context-compiler/embedded: the embedded runtime (C3 R3, EM22) and the decisions it carries
// (context-compiler/embedded-core, re-exported here; its bundle runtime is `CoreRuntime`). Byte values are Node
// Buffers, typed as their Uint8Array base.
//
// Failure rule: in shared mode nothing is forwarded ungoverned. `Runtime.begin` and every wrapped client call throw a
// `RefusedError` (for wrapped clients, the SDK's own status error, also `instanceof RefusedError`) before any byte
// reaches the provider.
export {
  RUNTIME_CONTRACT, EMBED_CONTRACT, UNSUPPORTED_CORE, RUNTIME_OPS, EMBED_OPS, Answer, RuntimeConfig, Lease, Step, Refusal,
  Admission, ReplyAnswer, Frame, FramesAnswer, UsageAnswer, Closed, Headers, Call, Started, OpenArgs, EmbeddedUnavailable,
  Embedded, loadEmbedded,
} from './embedded-core'
export { Runtime as CoreRuntime } from './embedded-core'
import type { Embedded, Frame, ReplyAnswer, UsageAnswer, Closed } from './embedded-core'

/** A governed call the runtime will not let through (codes: the proxy's, plus `policy_unavailable`,
 * `embedded_not_permitted`, `records_backpressure`, `runtime_shared_only`, `invalid_bundle`, `embedded_behind_proxy`,
 * `acting_required`). */
export declare class RefusedError extends Error {
  constructor(code: string, status?: number, body?: unknown, headers?: [string, string][] | null, component?: string)
  readonly code: string
  readonly status: number
  /** The client-shaped body the proxy would answer. */
  body: unknown
  /** Extra headers as [name, value] pairs (on an SDK error: `refusalHeaders`; its `headers` stay the SDK's). */
  headers: [string, string][]
  component: string
  /** False: an outage (a held bundle that has not expired stays in use). */
  definite: boolean
  /** True while `body` is the generic one (not a core answer); the client adapters shape it per family. */
  defaultBody: boolean
}

export declare class ControlError extends Error {
  readonly code: string
  readonly status: number
  readonly retryAfter: number | null
  readonly refused: boolean
}

export interface TransportAnswer { status: number; headers: Record<string, string>; body: Uint8Array | string }
/** `(method, url, headers, body) -> {status, headers, body}`; the default is `fetch` with `redirect: 'manual'`. */
export type Transport = (method: string, url: string, headers: Record<string, string>, body: Uint8Array | null) => Promise<TransportAnswer>
export declare function fetchTransport(method: string, url: string, headers: Record<string, string>, body: Uint8Array | null): Promise<TransportAnswer>
/** The default transport with other timeouts: `headersMs` until the answer's headers, `readMs` for its body. */
export declare function fetchTransportWith(opts?: { headersMs?: number, readMs?: number }): (method: string, url: string, headers: Record<string, string>, body: Uint8Array | null) => Promise<TransportAnswer>
/** Known provider token endpoints (credential-profile token fetches) that pass through ungoverned. */
export declare const AUTH_ENDPOINTS: ReadonlyArray<readonly [family: string, method: string, domain: string, path: string, exactPath: boolean]>
export declare function authEndpoint(family: string, method: string, url: string): boolean

export interface Credential { readonly key: string; current(client: ControlClient, now: number): Promise<string>; refreshDue(now: number): boolean }
export declare class TokenCredential implements Credential {
  constructor(token: string)
  readonly key: string
  current(): Promise<string>
  refreshDue(): boolean
}
export declare class ServicePrincipalCredential implements Credential {
  constructor(clientId: string, clientSecret: string, workspace: string)
  readonly key: string
  readonly clientId: string
  readonly workspace: string
  current(client: ControlClient, now: number): Promise<string>
  refreshDue(now: number): boolean
}
export declare class WorkloadCredential extends ServicePrincipalCredential {
  constructor(workspace: string, proof: () => string | Record<string, string> | Promise<string | Record<string, string>>, options?: { provider?: 'oidc' | 'aws_iam' })
}

export interface ApplicationConfig {
  application_id: string
  workspace_id: string
  principal_id: string
  client_profile: string
  version: number
  workspace_config_version: number
  agent_id: string | null
  effective_config: Record<string, unknown>
  agents: Record<string, unknown>
}
export interface ApplicationEvaluationResult {
  status: string
  evaluation_id?: string
  replayed?: boolean
  scored: number
  unscored: number
  spend_usd?: number
  scores?: { item_id: string; metric: string; score: number | null; pass: boolean | null; unscored_code: string | null; rubric_id: string; rubric_version: number }[]
}

export type CredentialInput = string | Credential | { clientId: string; clientSecret: string; workspace: string }

export declare class ControlClient {
  agentHeartbeat(token: string, body: Record<string, unknown>): Promise<Record<string, unknown>>
  application(token: string, agent?: string | null): Promise<ApplicationConfig>
  evaluateApplication(token: string, body: Record<string, unknown>): Promise<ApplicationEvaluationResult>
  workloadCredentials(fields: Record<string, string>): Promise<Record<string, unknown>>

  constructor(base: string, transport?: Transport | null, sdk?: string, coreBuild?: string)
  readonly base: string
  keys(): Promise<Record<string, unknown>>
  policy(token: string, userToken?: string | null, workspace?: string | null, host?: Record<string, string> | null): Promise<Record<string, unknown>>
  epoch(token: string, hostId?: string | null): Promise<Record<string, unknown>>
}

export interface RuntimeOptions {
  url: string
  credential: CredentialInput
  workspace?: string | null
  diskCache?: boolean
  /** Seconds, at most 300. */
  ttlCap?: number
  keys?: { kid: string; public: string }[] | null
  iss?: string | null
  transport?: Transport | null
  /** Monotonic seconds (default `process.hrtime`). */
  clock?: (() => number) | null
  /** Wall-clock seconds. */
  wall?: (() => number) | null
  background?: boolean
  diskCacheDir?: string | null
  environ?: Record<string, string | undefined>
  embedded?: Embedded | null
  /** The runs' client label (wins over the wrapping adapter's id; an invalid label is recorded as empty). */
  client?: string | null
}
export interface FromEnvOptions extends Partial<RuntimeOptions> {
  environ?: Record<string, string | undefined>
  /** Claude Code settings written by `context-compiler login` (default `~/.claude/settings.json`). */
  settings?: string | null
  /** cc.config.json (default `~/.cc.config.json`). */
  config?: string | null
}
/** The scope of `actingAs`. `run` (1..128 of `[A-Za-z0-9_.:-]`) is one run for every call in scope; `conversation`
 * (1..64 of the same) is sent as `X-CC-Conversation`. A bad value is a `TypeError`. The inner scope wins field by
 * field; `userToken` and its id always travel together. */
export interface ActingAs { userToken?: string | null; project?: string | null; run?: string | null; conversation?: string | null }

/** The verdict for running one tool: a tool that is not `allowed` must not run. `code` is the core's reason (`grant`,
 * `no_grant`, `not_bound`, `invalid_tool`, ...). */
export interface ToolVerdict { allowed: boolean; code: string; outcome: 'allowed' | 'withheld'; requestId: string }
export interface WrapOptions {
  /** Refuse `acting_required` (403) any call with no user token in scope (see `Runtime.wrap`). */
  requireActing?: boolean
  /** `wrap` only: answer a refusal with a status no retrying caller re-asks (408, 429 and 5xx become 403, the real one in
   * `x-cc-refused-status`), as `Runtime.fetch` does. For frameworks that retry on their own (LangChain.js). */
  nonRetryable?: boolean
}
export interface FetchOptions extends WrapOptions {
  /** The function underneath (default the global `fetch`). */
  fetch?: typeof fetch | null
}

export interface LeaseStatus { micros: number; exhausted: boolean; ttl_left_s: number; state: 'active' | 'expired' }
export interface BundleStatus {
  workspace: string; acting_as: boolean; age_s: number; ttl_left_s: number; auth_epoch: number; policy_version: number
  budgeted: boolean; lease: LeaseStatus | null
}
export interface RuntimeStatus {
  pid: number
  closed: boolean
  bundles: BundleStatus[]
  queues: { usage: number; telemetry: number; retry_batches: number }
  records_dropped: number
  records_refused: number
  records_uploaded: number
  errors: Record<string, number>
  epoch: [number, number] | null
}

/** One admitted call: send `body` (after `waitMs`), then `reply` or `event` + `finish`, and always `close`. */
export declare class GovernedCall {
  readonly body: Uint8Array
  readonly waitMs: number
  readonly requestId: string
  reply(status: number, body: Uint8Array | string): ReplyAnswer
  event(data: string, event?: string | null): Frame[]
  finish(): Frame[]
  /** C3 R3 CT13: the stream was ended with the guard's marker; stop reading upstream. */
  readonly ended: boolean
  usage(usage: Record<string, unknown>): UsageAnswer
  close(outcome?: string, opts?: { partial?: boolean }): Closed
}

export type HeadersInit = Record<string, string> | [string, string][] | { forEach(cb: (value: string, key: string) => void): void; get(name: string): string | null }

export declare class Runtime {
  constructor(options: RuntimeOptions)
  /** A runtime with its keys fetched; rejects `runtime_shared_only` against a local-mode dashboard. */
  static open(options: RuntimeOptions): Promise<Runtime>
  /** null in local mode (no CC_URL / runtime.url and no credential); rejects when only one of the two is set. */
  static fromEnv(options?: FromEnvOptions): Promise<Runtime | null>
  readonly workspace: string | null
  ready(): Promise<void>
  actingAs<T>(acting: ActingAs, fn: () => T): T
  governed<F extends (...args: any[]) => any>(fn: F, options?: ActingAs): F
  /** Govern an `@anthropic-ai/sdk` or `openai` client in place; the same object comes back. `requireActing`: a call
   * with no person in scope is refused `acting_required` (403), and the client keeps that for good. */
  wrap<C extends object>(client: C, options?: WrapOptions): C
  /** A governed `fetch` for a provider's `fetch` option. A refusal is the provider-shaped refusal Response with a status no client retries (408, 429, 5xx become 403; the real one in `x-cc-refused-status`) and `x-should-retry: false`. */
  fetch(family: 'anthropic' | 'openai', options?: FetchOptions): typeof fetch
  /** May the tool run now? The core's verdict from the bundle held now; throws `RefusedError` when none can be had. */
  toolCall(name: string, options?: { server?: string | null; requireActing?: boolean; agent?: string | null }): Promise<ToolVerdict>
  /** The conversation id (`fw` + 30 hex, keyed digest) of a framework's thread id; RangeError for an empty or over-1-KiB
   * thread. */
  conversationId(framework: string, thread: string): Promise<string>
  proxyUrls(): Promise<string[] | null>
  begin(path: string, headers: HeadersInit | null | undefined, body: Uint8Array | ArrayBuffer | string, options?: { target?: string | null; adapter?: string | null }): Promise<GovernedCall>
  tick(): Promise<void>
  /** Register presence and retrieve effective configuration; background heartbeats stop when close() is called. */
  connect(agent?: string | null): Promise<ApplicationConfig>
  applicationConfig(agent?: string | null): Promise<ApplicationConfig>
  /** The skills the application's use list delivers (enforce: allowed only; observe: all, would-deny flagged). */
  skills(agent?: string | null): Promise<{ mode: 'observe' | 'enforce'; versions: { use_list: number; grants: number }; skills: Array<{ name: string; verdict: 'allow' | 'would_deny'; reason: string | null; explanation: string; delivered: boolean; asset_id?: string; description?: string }>; withheld: number; would_deny: number }>
  evaluate(runId: string, items: Record<string, unknown>[], outputs: Record<string, Record<string, unknown>>, agent?: string | null): Promise<ApplicationEvaluationResult>
  status(): RuntimeStatus
  close(): Promise<void>
}

export declare function wrap<C extends object>(rt: Runtime, client: C, options?: WrapOptions): C
/** A run / request id as the core takes it: 1..128 of `[A-Za-z0-9_.:-]`. */
export declare function okId(value: unknown): boolean
/** A conversation id as the core takes `X-CC-Conversation`: 1..64 of `[A-Za-z0-9_.:-]`. */
export declare function conversationValid(value: unknown): boolean
export declare function governedBy(client: object): Runtime | null
/** The refusal (a RefusedError) a governed `fetch` answered `response` with, or undefined. */
export declare function refusalOfResponse(response: Response): RefusedError | undefined
export declare function behindProxy(url: string, proxyUrls: readonly string[] | null | undefined): boolean
export declare function checkUrl(url: string, environ?: Record<string, string | undefined>): string
export declare function credentialFromEnv(environ?: Record<string, string | undefined>, settings?: string | null): Credential | null
export declare function asCredential(credential: CredentialInput): Credential
export declare function loginToken(settings?: string | null): string | null
export declare function runtimeConfig(config?: string | null): Record<string, unknown>
export declare function tokenId(token: unknown): string | null
