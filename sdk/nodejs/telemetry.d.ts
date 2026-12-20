// Types for context-compiler/telemetry (cc-telemetry). Keys are the core's snake_case JSON keys.
//
// Failure rule: every failure exports nothing (`{}`, empty records, `[]`, the empty classification, null, 'other');
// only the constructors, the catalog renderers and unreadable request facts throw TelemetryError.
export declare const KEY_ENV: 'CC_TELEMETRY_KEY_PATH'
export interface Facts { components: string[]; actions: string[] }
export declare const EMPTY_FACTS: Readonly<Facts>
export type Level = 'error' | 'warn' | 'info' | 'debug' | string
export type Dropped = [signal: string, field: string, reason: string, count: number]
export interface Records { spans: unknown[]; metrics: unknown[]; logs: unknown[] }
export interface ToolDecision { tool_use_id: string; tool: string; command_class: string; outcome: string; interrupted: boolean }
export interface Classification {
  decisions: ToolDecision[]; unclassified_errors: number; interrupted: boolean; unclassified: Array<[string, string]>
}
export type Headers = Iterable<[string, string]> | Record<string, string> | { entries(): Iterable<[string, string]> } | null | undefined

export declare class TelemetryUnavailable extends Error { cause: unknown }
export declare class TelemetryError extends Error { code: string }

export declare class ExportGuard {
  readonly level: string
  readonly pseudonymsEnabled: boolean
  readonly droppedTotal: number
  allowsLevel(level: Level): boolean
  filter(signal: string, attrs: Record<string, unknown>): Record<string, unknown>
  pseudonym(value: unknown): string | null
  takeDropped(): Dropped[]
  conforms(signal: string, name: string, value: unknown): boolean
  buildRequest(facts: Record<string, unknown>): Records
  buildFirings(firings: unknown[], at: number, ids?: Record<string, unknown> | null): Records
}
export declare class DecisionTracker {
  responseDone(conv: string, requestId: string, at: number): void
  lookup(conv: string, arrival: number): [number | null, string | null]
  seen(conv: string, toolUseId: string): boolean
}
export declare class Telemetry {
  exportGuard(level?: Level, key?: Uint8Array | null): ExportGuard
  pseudonym(key: Uint8Array, value: unknown): string
  catalog(): Record<string, unknown>
  datasheet(fmt?: 'md' | 'json'): string
  modelName(name: string): string
  boundedTool(name: string): string
  commandClass(command: unknown): string
  clientVersion(headers: Headers): string
  classify(body: unknown, client?: string, version?: string, keepUnclassified?: boolean): Classification
  /** The canonical decision JSON text of a request's steps, or null on malformed input or a binding failure. */
  decisionSummary(steps: unknown): string | null
  /** The decision-summary input of one request (identity + trace steps), or null on malformed input or a failure. */
  decisionSteps(identity: unknown, steps: unknown): Array<{ component: string, action: unknown, detail?: Record<string, unknown> }> | null
  allowEntry(tool: string, cls: string): string | null
  safetyLists(): Record<string, string[]>
  bindingPanics(): number
  decisionTracker(opts?: { maxConversations?: number; maxIds?: number }): DecisionTracker
}
export declare function loadTelemetry(opts?: { loadNative?: () => unknown; facts?: Facts }): Telemetry
export declare function loadNative(loader?: () => unknown): unknown
export declare function loadOrCreateKey(path?: string): Uint8Array | null
export declare function defaultKeyPath(): string
