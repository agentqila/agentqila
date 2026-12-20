// Types for context-compiler/handoff (cc-handoff-gov). Keys are the core's snake_case JSON keys.
//
// Failure rule: nothing is released on a failure. A bad package is a block decision (never thrown); an engine error
// in an import is a block with reason `engine_error` and poisons the governor. Seal throws HandoffRefused; the other
// calls throw HandoffError with the Rust code.
export declare const KEY_ENV: 'CC_HANDOFF_KEY_PATH'
export declare const MODE_ENV: 'CC_HANDOFF_MODE'
export declare const RECORDS_KEPT: number

export type Deployment = 'local' | 'shared'
export type Verdict = 'allow' | 'redact' | 'block'
export interface Item {
  id: string; source_type: string; source_name: string; content: string
  restrictions?: { labels?: string[]; [key: string]: unknown }; [key: string]: unknown
}
export interface Reason { code: string; effect?: string; rule_id?: string; rule_version?: number | string; [key: string]: unknown }
export interface DecisionRecord {
  decision_id: string; verdict: Verdict; verified: boolean; recipient: string; reasons: Reason[]
  items: Array<{ labels: string[]; [key: string]: unknown }>; [key: string]: unknown
}
export interface Decision { verdict: Verdict; record: DecisionRecord; items: Item[]; vault_entries: unknown[] }
export interface PolicyRef { id: string; version: number | string; digest: string }
export interface ReplayEntry { package_id: string; recipient: string; expires_at: number }
export interface Logger { warn(msg: string): void; error(msg: string): void }
export interface HandoffSink {
  emitHandoffDecision?(record: DecisionRecord): void | Promise<void>
  emitHandoffOperatorEvent?(record: Record<string, unknown>): void
  /** Synchronous: `[recordsJson, totalCount]` of the decisions stored for the project. */
  handoffRecords?(project: string, opts: { now: number }): [string | unknown[], number]
}
export interface GovernanceOptions {
  deployment?: Deployment; key?: Uint8Array; keyPath?: string; roles?: Record<string, string[]>; policyJson?: string | null
  client?: string; provider?: string; vaultKey?: Uint8Array; sink?: HandoffSink | null; clock?: () => number; logger?: Logger
}

export declare class HandoffUnavailable extends Error { cause: unknown }
export declare class HandoffError extends Error { code: string }
export declare class HandoffRefused extends HandoffError {}

export declare class HandoffGovernance {
  readonly project: string
  readonly deployment: Deployment
  readonly records: DecisionRecord[]
  readonly policy: PolicyRef
  seal(sender: string, recipients: Iterable<string>, items: Iterable<Item>, opts?: { ttlS?: number; packageId?: string }): string
  importPackage(pkg: string | Uint8Array | Record<string, unknown>, recipient: string): Decision
  compressItem(item: Item, level?: 'O0' | 'O1' | 'O2' | 'O3' | 'Os' | string): Item
  blocked(): unknown[]
  restoreBlocked(entries: unknown[]): void
  replayed(): ReplayEntry[]
  restoreReplayed(entries: ReplayEntry[]): void
  clearBlocked(actor: string, reason: string): void
}
export declare class Handoff {
  governance(project?: string, opts?: GovernanceOptions): HandoffGovernance
  ephemeral(project?: string, opts?: Omit<GovernanceOptions, 'key' | 'keyPath'>): HandoffGovernance
}
export declare function loadHandoff(opts?: { loadNative?: () => unknown }): Handoff
export declare function loadNative(loader?: () => unknown): unknown
export declare function deploymentFromEnv(): Deployment
export declare function defaultKeyPath(): string
