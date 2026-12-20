// Types for context-compiler/embedded-frameworks: the shared glue of the framework middleware (C3 R5). It decides
// nothing; verdicts and conversation ids are the Rust core's (through `Runtime.toolCall` / `Runtime.conversationId`).
import type { Runtime, RefusedError, ToolVerdict } from './embedded'

/** `AgentQila refused this tool call ({code}).`: the template of every tool refusal text (code only). */
export declare const REFUSAL_TEXT: string

export interface VersionWindow { min: string | null; latest: string | null }
/** Per integration (`langchain-js`, `openai-agents-js`, `claude-agent-ts`, `ai-sdk`), per package: the tested window. */
export declare const SUPPORTED: Record<string, Record<string, VersionWindow>>

export interface BindingFields { userToken?: string | null; project?: string | null; conversation?: string | null; thread?: string | null }
export interface BindingOptions extends BindingFields {
  /** Given the framework's per-run context, answers binding fields (per-run values win) or null. Never uploaded. */
  contextSource?: ((context: any) => BindingFields | null | undefined) | null
}

/** Who one framework run acts for. A bad value is a TypeError. */
export declare class Binding {
  constructor(options?: BindingOptions)
  readonly userToken: string | null
  readonly project: string | null
  readonly conversation: string | null
  readonly thread: string | null
  readonly contextSource: BindingOptions['contextSource']
  /** A person (or a per-run source) was bound: the helpers pass `requireActing: true`. */
  readonly requiresPerson: boolean
  resolve(context?: any): Binding
  /** Runs `fn` inside `rt.actingAs` for this binding and run, with the conversation (explicit, else the thread's
   * digest, else none). */
  scope<T>(rt: Runtime, framework: string, run: string | null | undefined, fn: () => T | Promise<T>): Promise<T>
}

/** `fw_` + 32 hex. */
export declare function newRunId(): string
/** The core's keyed digest of a thread id (`fw` + 30 hex); RangeError for an empty or over-1-KiB thread. */
export declare function conversationFor(rt: Runtime, framework: string, thread: string): Promise<string>
/** `name`, or `mcp__<server>__<name>`. */
export declare function toolKey(name: string, server?: string | null): string
export declare function refusalFor(what: string | { code: string }): string

export interface ToolCheck {
  allowed: boolean
  /** The core's reason, or the refusal code when no verdict could be had (`switched_off` with the G11 switch). */
  code: string
  /** The refusal text (null when allowed). */
  text: string | null
  verdict: ToolVerdict | null
  /** The refusal when no verdict could be had (FM8). */
  error: RefusedError | null
}
/** May the tool run now? Never allowed without a verdict. */
export declare function checkTool(rt: Runtime, key: string, options?: { requireActing?: boolean }): Promise<ToolCheck>

export declare function refuse(rt: Runtime | null, code: string, status?: number, message?: string | null, attrs?: Record<string, unknown>): RefusedError
/** The refusal as the status error of `client`'s SDK (`openai` / `@anthropic-ai/sdk`), also a RefusedError; the refusal itself when no
 * such error can be built. */
export declare function asSdkError(r: RefusedError, family: 'openai' | 'anthropic', client: unknown): RefusedError
/** Throws RefusedError `model_ungoverned` unless `client` (a wrapped SDK client or a governed fetch) is governed by
 * `rt`; answers `client`. */
export declare function ensureGoverned<C>(rt: Runtime, client: C): C
export declare function wrapClient<C extends object>(rt: Runtime, client: C, options?: { requireActing?: boolean; nonRetryable?: boolean }): C

export type Requirement = string | [label: string, check: () => unknown] | { label: string; check: () => unknown }
/** Throws RefusedError `unsupported_framework_version` (`.missing` names the item) unless every requirement holds;
 * answers the installed versions of the integration's packages. */
export declare function checkRequires(name: string, requires: readonly Requirement[], modules?: Record<string, unknown>): Record<string, string | null>
export declare function localPassthrough<T>(obj: T, what: string): T
export declare function toolHooksEnabled(): boolean
export declare function wrapModelsEnabled(): boolean
