// Types for context-compiler/embedded-relay: the loopback relay of the Claude Agent SDK integration (C3 R5, FM16 / FM17).
import type { Runtime } from './embedded'
import type { Binding } from './embedded-frameworks'

/** The only address the relay ever listens on. */
export declare const BIND_HOST: '127.0.0.1'
/** A request body over this many bytes is answered 413 before any of it is read (32 MiB). */
export declare const MAX_BODY: number
/** More requests than this in flight are answered 503 `relay_busy`. */
export declare const MAX_IN_FLIGHT: number
/** `close()` lets in-flight requests finish for this long (ms). */
export declare const CLOSE_WAIT_MS: number
/** The only paths forwarded (after the capability): `POST /v1/messages` and `POST /v1/messages/count_tokens`. */
export declare const GOVERNED_PATHS: ReadonlySet<string>

export interface RelayOptions {
  /** Only `'anthropic'`. */
  family?: 'anthropic'
  /** Receives one content-free line per request (method, governed path, status, duration); default `NODE_DEBUG=context-compiler`. */
  logger?: (line: string) => void
}

/** A loopback HTTP relay in front of `upstream` (the application's Anthropic base URL) for one Claude Agent SDK session. */
export declare class Relay {
  /** Create the relay and wait until it listens. `binding`: who the calls act for (null: the runtime's own principal). */
  static start(rt: Runtime, binding: Binding | null, upstream: string, options?: RelayOptions): Promise<Relay>
  /** Use `Relay.start`. */
  constructor(rt: Runtime, binding: Binding | null, upstream: string, options?: RelayOptions)
  readonly ready: Promise<Relay>
  /** `http://127.0.0.1:<port>/<capability>`: the CLI's `ANTHROPIC_BASE_URL`. A secret. */
  readonly url: string
  readonly port: number
  /** Input + output tokens of every call the runtime governed through this relay (for the FM17 comparison). */
  readonly governedTokens: number
  /** `governedTokens` of the calls that carried the CLI's session id (`x-claude-code-session-id`). */
  tokensFor(session: string): number
  /** Calls the runtime refused. */
  readonly refusals: number
  readonly lastRefusal: string | null
  /** The status of the last runtime refusal (the runtime's own, e.g. 429). */
  readonly lastRefusalStatus: number | null
  /** Change who later requests act for (a field left out keeps its value). */
  bind(update?: { binding?: Binding | null; run?: string | null; framework?: string | null }): void
  /** Stop accepting, let in-flight requests finish (5 s), then close the socket. Idempotent. */
  close(): Promise<void>
}
