// Types for context-compiler/rules. Keys are the engine's snake_case JSON keys, the same in every host.
//
// Failure rule: an engine call that panics inside the native addon surfaces as a thrown Error whose message starts
// with "cc-rules engine panic:". The engine stays usable, but failing open (let the request through, log the error)
// is the CALLER's job: a rule engine fault must never block traffic. The action runner does this.
export type Trigger = 'before_request' | 'after_response' | 'tool_call' | 'tool_result' | 'tick'
export type Scope = 'request' | 'subagent' | 'session' | 'day' | 'global'
export interface Leaf { metric: string; op: string; value: unknown }
export type Condition = Leaf | { all: Condition[] } | { any: Condition[] } | { not: Condition }
export interface Action { action: string; [param: string]: unknown }
/** How often a warning speaks again: on crossing (double or "+N" steps), once per turn, or every request (the
 *  default; the built-in spend warnings default to crossing / double). Never holds back a block, stop or edit. */
export type Repeat = 'crossing' | 'per_turn' | 'every_request'
  | { mode: 'crossing'; step?: 'double' | `+${number}` } | { mode: 'per_turn' } | { mode: 'every_request' }
export interface RepeatView {
  repeat: { mode: 'crossing' | 'per_turn' | 'every_request'; step?: string }; applies: boolean
  metric: string | null; limit: number | null; level: number; next_at: number | null
}
export interface Rule {
  id: string; name?: string; enabled?: boolean; mode?: 'enforce' | 'shadow'; on: Trigger; scope?: Scope
  filters?: { client?: string[]; model?: string[]; subagent_type?: string[] }
  when: Condition; then: Action[]; cooldown_s?: number; once?: boolean; repeat?: Repeat; priority?: number
}
export interface RuleError { rule_id: string; field: string; message: string }
export interface Validation { ok: boolean; errors: RuleError[]; count: number }
export interface Summary { total: number; builtin: number; user: number; enabled: number; shadow: number }
export interface Firing {
  rule_id: string; rule_version: number; mode: 'enforce' | 'shadow'; trigger: Trigger; scope_key: string
  matched: Record<string, unknown>; actions: Action[]; action_outcomes: string[]; outcome: string
}
export interface Edit { action: string; field: string; value: unknown; rule_id: string; outcome: string; action_index: number }
export interface HostAction { action: string; params: Record<string, unknown>; rule_id: string }
export interface Finding { kind: string; action: 'warn' | 'block'; message: string; usd: number; key: string }
export interface Throttle { wait_ms: number; slot_wait: boolean; notes: Array<{ rule_id: string; action: string; wait_ms: number; outcome: string }> }
export interface Outcome {
  block: Firing | null; edits: Edit[]; actions: HostAction[]; firings: Firing[]; throttle?: Throttle
  guard?: { findings: Finding[]; events: unknown[]; block: Finding | null; cache: unknown; runaway: unknown; at: number }
}
export interface RequestOutcome extends Outcome {
  /** The edited body, or null when unchanged (always null while the request is queued for a subagent slot). */
  request: Record<string, unknown> | null; request_id: string; turn_seq: number; starts_turn: boolean
  /** One outcome per tool_result block of the trailing user messages, noted before the check. */
  tool_results: Outcome[]
}
/** after_response: the outcome plus one outcome per tool_use block of the response content. */
export interface ResponseOutcome extends Outcome { tool_calls: Outcome[] }
export interface RequestContext {
  run_id: string; root_run_id?: string; turn_seq?: number; starts_turn?: boolean; conv?: string; model?: string
  client?: string; subagent_type?: string; request_id?: string; tool_use_id?: string; now?: number
  note_tool_results?: boolean; advisory?: boolean
}
export interface UsageContext { run_id: string; root_run_id?: string; request_id?: string; model?: string; client?: string; usage: Record<string, unknown>; content?: unknown[] | null; now?: number }
export interface GuardEvent { run_id: string; root_run_id: string; request_id: string; kind: string; action: 'warn' | 'block'; message: string; usd: number }
export interface SlotPoll {
  state: 'go' | 'wait' | 'over'; wait_ms: number; over?: 'warn' | 'block'; rule_id?: string; message?: string
  /** Set once the wait is over (state go/over). */
  timed_out?: boolean; block?: string | null; events?: GuardEvent[]; outcome?: RequestOutcome | null
}
export interface Base { root_run_id: string; family_cost?: number; turns?: number; runs?: Record<string, number> }
export interface Template { id: string; title: string; blurb: string; rule: Rule }
export interface NotifyInput {
  rule_id: string; rule_name?: string; matched?: Record<string, unknown>; run_id?: string; root_run_id?: string
  message?: string; template?: string | null; format?: 'slack' | 'teams' | 'json' | string; run_url?: string | null; at?: number
}
export interface NotifyMessage { text: string; payload: Record<string, unknown> }
export interface EngineOptions { maxTracked?: number; prices?: unknown; loadNative?: () => unknown }
type RuleSet = Rule[] | { rules: Rule[] } | string

export declare class RulesError extends Error { errors: RuleError[] }
export declare class RulesUnavailable extends Error {}
export declare function loadNative(loader?: () => unknown): unknown
export declare class RuleEngine {
  constructor(rules?: RuleSet | null, options?: EngineOptions)
  loadRules(rules: RuleSet): Summary
  rules(): Rule[]
  setPrices(prices: unknown): void
  setStops(ids: Iterable<string>): void
  setBase(base: Base): void
  setDayBase(dayKey: string, cost: number): void
  setDayOffset(seconds: number): void
  beforeRequest(ctx: RequestContext, body: Record<string, unknown> | string): RequestOutcome
  afterResponse(ctx: UsageContext): ResponseOutcome
  toolCall(runId: string, toolUseId: string, name: string, input: unknown, now?: number): Outcome
  toolResult(runId: string, toolUseId: string, isError: boolean, now?: number): Outcome
  tick(now?: number): Outcome
  /** Indirect-injection hits withheld from a reply of the run (a count): the run's fact `request.indirect_injection`. */
  noteIndirectInjection(runId: string, count: number): void
  requestDone(runId: string, rootRunId: string | null, requestId: string): void
  /** The notification rate gate: true to send now; false means the outcome is "skipped: rate" (one send per rule,
   *  channel and scope instance per 60 s). */
  notifyTake(ruleId: string, channel: string, scopeKey: string, now?: number): boolean
  /** The send notifyTake allowed at `at` failed: its slot re-opens after 10 s. */
  notifyFailed(ruleId: string, channel: string, scopeKey: string, at: number): void
  slotWait(runId: string, rootRunId: string | null, requestId: string, now?: number): SlotPoll
  status(session?: string | null, now?: number): unknown
  activeConversations(now?: number): unknown[]
  static validate(rules: RuleSet | Rule, options?: EngineOptions): Validation
  static describe(rule: Rule, options?: EngineOptions): string
  static repeatView(rule: Rule, value: number, options?: EngineOptions): RepeatView
  static catalogue(options?: EngineOptions): unknown
  static templates(options?: EngineOptions): Template[]
  static notifyMessage(input: NotifyInput, options?: EngineOptions): NotifyMessage
  /** Wraps a raw engine with the JSON-string methods (the WASM build's RuleEngine class). */
  static fromRaw(raw: unknown, helpers?: { notifyMessage?: (inputJson: string) => string; create?: () => unknown; maxTracked?: number }): RuleEngine
  /** One notify action's text and webhook body, formatted by this engine's build. */
  notifyMessage(input: NotifyInput): NotifyMessage
  /** A fresh raw engine with every setter replayed (after a WASM trap); RuleHost calls it. */
  revive(): void
}

export interface Channel {
  kind: 'webhook' | 'statusline' | 'desktop'; url?: string; format?: 'slack' | 'teams' | 'json'; headers?: Record<string, string>
  /** The dashboard's stored shape: {kind, config: {url, format, headers}}. */
  config?: { url?: string; format?: 'slack' | 'teams' | 'json'; headers?: Record<string, string> }
}
interface RecordBase { run_id: string | null; root_run_id: string | null; request_id: string | null }
export type HostRecord =
  | (RecordBase & { type: 'firing'; firing: Firing })
  | (RecordBase & { type: 'tag' | 'advisor_note' | 'audit' | 'stop_session'; rule_id: string; params: Record<string, unknown> })
  | (RecordBase & { type: 'notify'; rule_id: string; channel: string; outcome: string })
  | (RecordBase & { type: 'guard_event'; event: GuardEvent })
  | (RecordBase & { type: 'throttle'; wait_ms: number; slot_wait: boolean; notes: Throttle['notes'] })
export interface HostOptions {
  rules?: RuleSet; engine?: RuleEngine; channels?: Record<string, Channel>; runUrl?: string; client?: string
  onWarn?: (message: string) => void; onRecord?: (record: HostRecord) => void; onError?: (error: unknown) => void
  sleep?: (ms: number) => Promise<void>; now?: () => number; fetch?: typeof fetch; webhookBackoffMs?: number[]
  throttle?: 'wait' | 'advisory'; loadNative?: () => unknown
}
export interface Guarded<B> { body: B; outcome: RequestOutcome | null; requestId: string | null; warnings: string[] }
export declare class GuardBlocked extends Error { outcome: RequestOutcome | null }
export interface DoneContext { run_id: string; root_run_id?: string; request_id: string | null }
export declare class RuleHost {
  /** Throws RulesError when `options.rules` is invalid; a missing or failing engine fails open (onError). */
  constructor(options?: HostOptions)
  engine: RuleEngine | null
  /** Status-line notices, newest first (at most 5). */
  notices: Array<{ rule: string; message: string; at: number }>
  loadRules(rules: RuleSet): Summary | null
  /** Throws only GuardBlocked; any engine failure lets the body through unchanged (onError hears about it). */
  before<B extends Record<string, unknown>>(ctx: RequestContext, body: B): Promise<Guarded<B>>
  after(ctx: DoneContext & { model?: string; usage: Record<string, unknown>; content?: unknown[]; now?: number }): ResponseOutcome | null
  done(ctx: DoneContext): void
  startTick(intervalMs?: number): void
  stop(): void
  flush(): Promise<void>
}
/**
 * guardFetch / wrapAnthropic: a non-streamed response reports its usage and tool calls (after()). A streamed request
 * (`stream: true`) gets the check only: its usage is NOT counted (no SSE parsing in JS), and its request (subagent
 * slot) is released when the stream ends, fails, is cancelled or aborted. Webhook notifications go through the
 * engine's rate gate (notify outcome "skipped: rate").
 */
export declare function guardFetch(host: RuleHost, options: { runId: string; rootRunId?: string; fetch?: typeof fetch }): typeof fetch
export declare function wrapAnthropic<C extends { messages: { create: (...args: any[]) => any } }>(client: C, host: RuleHost, options: { runId: string; rootRunId?: string }): C

// ---- Workspace budgets (C3 R2 slice 4): the budget book in Rust (cc-rules budget.rs); every method below never throws.
export type BudgetAction = 'allow' | 'warn' | 'block' | 'unavailable'
export type BudgetReason = 'no_budget' | 'within' | 'budget_unknown' | 'budget_warning' | 'budget_exceeded' | 'budget_exhausted' | 'budget_unavailable'
export type BudgetFailMode = 'open' | 'closed'
export interface BudgetPeriod { key: string; start_s: number; end_s: number }
export interface BudgetVerdict {
  action: BudgetAction; reason: BudgetReason; workspace: string; period: string; spent_micros: number; limit_micros: number
  /** Percent of the limit (0-100+). */
  pct: number; resets_at_s: number; stale_s: number | null
  /** The first answer with this reason for this (workspace, period): the host reports it once. */
  first: boolean
}
/** A verdict plus the page fields; the numbers are null when the binding failed (the fail-mode answer). */
export interface BudgetStatus extends BudgetVerdict {
  forecast_micros: number | null; unpriced_requests: number | null; unflushed_micros: number | null
  enforce: 'warn' | 'block' | null; warn_pct: number | null
}
export interface BudgetDef { workspace: string; limit_usd: string; warn_pct?: number; enforce?: 'warn' | 'block' }
export interface BudgetBookDoc { version?: number; fail?: BudgetFailMode; budgets: BudgetDef[] }
export interface BudgetDelta { workspace: string; period: string; micros: number; requests: number }
export interface BudgetShared { periods: string[]; totals: Array<{ workspace: string; period: string; micros: number }> }
export type BudgetError = { ok: false; error: 'invalid' | 'engine_error' }
export interface BudgetOptions { loadNative?: () => unknown }
export declare class BudgetBook {
  /** Throws RulesUnavailable when the native addon does not load; no method throws after that. */
  constructor(options?: BudgetOptions)
  /** The fail mode of the last successful load ('open' before any). */
  readonly fail: BudgetFailMode
  /** The binding answered engine_error: the book is poisoned, build a new one. */
  broken: boolean
  /** Take over the `first` answers `old` (the book this one replaces) already gave. */
  carryReported(old: BudgetBook): void
  load(book: BudgetBookDoc | string): { ok: true; count: number } | BudgetError
  setPrices(prices: unknown): { ok: true } | BudgetError
  /** `family` (RA32): `anthropic` | `openai_chat` | `openai_responses`, or empty to detect the usage shape. */
  charge(workspace: string, model: string, usage: Record<string, unknown> | string, now: number, family?: string): { ok: true; micros: number } | BudgetError
  takeDeltas(): BudgetDelta[]
  restoreDeltas(deltas: BudgetDelta[] | string): { ok: true } | BudgetError
  setShared(shared: BudgetShared | string, now: number): { ok: true } | BudgetError
  /** Always well-formed: on a binding failure, the last loaded fail mode (known exhaustion stays blocked). */
  check(workspace: string, now: number): BudgetVerdict
  status(workspace: string, now: number): BudgetStatus
}
export declare function budgetPeriodOf(now: number, options?: BudgetOptions): BudgetPeriod
export declare function budgetStatusOf(budget: BudgetDef | null, spentMicros: number, now: number, fail?: BudgetFailMode, stale?: boolean, options?: BudgetOptions): BudgetStatus
export declare function budgetForecastOf(spentMicros: number, now: number, options?: BudgetOptions): number | null
export declare function budgetRefusalMessage(verdict: BudgetVerdict | Record<string, unknown>, workspaceName: string, options?: BudgetOptions): string
export declare function budgetUsdToMicros(value: unknown, options?: BudgetOptions): number | null

export interface GatewayReconcile {
  replyFacts(kind: 'litellm' | 'portkey', headers: [string, string][], opts?: EngineOptions): { gateway_call_id: string | null; provisional_cost_micros: number | null; gateway_cache_hit: boolean; cache_status: string | null; error?: string }
  /** `opts.ccKeys`: AQ's own gateway key values; each row then carries `cc_key` (hashed in Rust, never returned). */
  parseLogs(kind: 'litellm' | 'portkey', page: unknown, opts?: EngineOptions & { ccKeys?: string[] }): { rows: Record<string, unknown>[]; rejected: Record<string, number>; page: number | null; total_pages: number | null; error?: string }
  /** A failure answers `{verdict: 'unknown', error}`. */
  reconcile(ccRows: unknown[], gwRows: unknown[], prices: unknown, params?: Record<string, unknown>, opts?: EngineOptions): { verdict: string; error?: string; [key: string]: unknown }
}
export declare const gatewayReconcile: GatewayReconcile
