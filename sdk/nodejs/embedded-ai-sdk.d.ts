// Types for context-compiler/embedded/ai-sdk: the Vercel AI SDK (`ai`) under the embedded runtime (C3 R5).
// The framework types are left structural (`any`) so this file needs none of the optional peers installed.
import type { Runtime } from './embedded'

/** The structural assumptions checked (FM27). */
export declare const REQUIRES: readonly (string | [label: string, check: () => unknown])[]

/** `createAnthropic` / `createOpenAI` settings; `fetch` is the function underneath the governed one. */
export interface ProviderSettings { fetch?: typeof fetch; [setting: string]: any }

/** `createAnthropic(settings)` with a governed `fetch`. A refusal throws RefusedError from `fetch` (never a 4xx/5xx
 * response), so the SDK makes one attempt and the provider gets no request. The package is ESM-only: async. With `rt`
 * null (local mode) the plain provider. */
export declare function governedAnthropic(rt: Runtime | null, settings?: ProviderSettings): Promise<any>

/** `createOpenAI(settings)` with a governed `fetch`, exposing `.chat(modelId)` and `.languageModel(modelId)` (chat
 * completions) only: the default model and `.responses(...)` are the Responses API, which cannot be governed. With `rt`
 * null (local mode) the plain provider. */
export declare function governedOpenAI(rt: Runtime | null, settings?: ProviderSettings): Promise<any>

export interface ModelBinding {
  userToken?: string | null
  project?: string | null
  /** An explicit conversation id; else the digest of `thread`. */
  conversation?: string | null
  /** A thread id of yours; only its keyed digest is ever used as the conversation. */
  thread?: string | null
  /** An explicit run id for every call of this model; else one run per generateText / streamText. */
  run?: string
  /** `providerOptions[contextKey]` of a call may hold `userToken`, `project`, `conversation`, `thread` (default `'cc'`; `null` = off). */
  contextKey?: string | null
}

/** `wrapLanguageModel` with a governing middleware (spec `v3` for ai 6, `v4` for ai 7). Refuses (RefusedError, 400,
 * nothing wrapped) a model whose provider was not built by `governedAnthropic` / `governedOpenAI` (`model_ungoverned`),
 * an `openai.responses(...)` / default OpenAI model (`unsupported_client`), and an unsupported `@ai-sdk/provider` major
 * (`unsupported_framework_version`). Apply it to the model the provider made, before any other wrapping. With `rt` null
 * (local mode) the model. */
export declare function governedModel(rt: Runtime | null, model: any, binding?: ModelBinding): Promise<any>

/** A new object with the same keys whose tools' `execute` asks the core first (refused: throws RefusedError with the
 * refusal text, which the SDK records as a `tool-error`). Tools without `execute` (client-side, provider-defined) pass
 * untouched. The person, project and conversation are those of the model call that proposed the tool call unless `binding`
 * gives its own (`experimental_context[contextKey]` per call). With `rt` null (local mode) the tools. */
export declare function governTools<T extends Record<string, any>>(rt: Runtime | null, tools: T, binding?: ModelBinding): T
