/** The A2A gateway decisions (cc-a2a contract 1 and the gate) over the native addon. Decides nothing in JS. */

/** Every answer: `ok: false` with `error` is a refusal (engine error, unsupported core, a call out of order). */
export interface A2aAnswer {
  ok: boolean
  error?: string
  [key: string]: unknown
}

/** The gate of one gateway request: `message`, `answer`, `data`, `before[]` and `events[]` stay JSON text. */
export declare class A2aGate {
  readonly error: string | null
  prepare(message: string | object, headers?: Record<string, string>): A2aAnswer
  decide(lookups?: object | string, counters?: object | string | null): A2aAnswer
  applyPackages(results: object[] | string): A2aAnswer
  listTasks(rows: object[] | string): A2aAnswer
  pushConfig(lookups: object | string): A2aAnswer
  extendedCard(snapshot: object | string, gatewayUrl: string): A2aAnswer
  server(message: string | object): A2aAnswer
  event(data: string | object): A2aAnswer
  finish(): A2aAnswer
}

export declare class A2a {
  /** Whether the loaded core answers cc-a2a contract 1. */
  readonly supported: boolean
  /** One contract 1 request object -> its answer object. */
  handle(request: object | string): A2aAnswer
  /** A gate over `state`; a refused state gives a gate whose every call answers its error (`invalid_state`). */
  gate(state: object | string): A2aGate
}

export declare const A2A_CORE_CONTRACT: 1
export declare function loadA2a(loader?: () => unknown): A2a
