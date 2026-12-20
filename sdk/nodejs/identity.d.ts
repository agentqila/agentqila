// Types for context-compiler/identity (cc-identity). Keys are the core's snake_case JSON keys.
//
// Failure rule: `handle` / `handleMirror` answer `{ok: false, error}`; `ucTranslateGrants` and `mirrorDiff` answer
// null (write nothing). Only `loadIdentity()` throws, IdentityUnavailable, when the addon is missing.
export declare const IDENTITY_CONTRACT: 1
export declare const MIRROR_CONTRACT: 2
export declare const UNSUPPORTED_CORE: 'unsupported_core'

export type CcPrivilege = 'browse' | 'read' | 'content' | 'manage'
export interface UcGrant { principal: string; privileges: string[] }
export interface UcTag { key: string; value?: string | null }
export interface Securable {
  full_name: string; type: string; owner?: string | null; grants?: UcGrant[]; tags?: UcTag[]
}
export interface MirrorGrant { principal: string; full_name: string; privilege: CcPrivilege }
export interface MirrorLabel { full_name: string; label: string }
export interface Unmatched { principal: string; grant_count: number }
/** The translation never gives more than read, only on 2- and 3-part full names (AQ nodes), read only on 3-part. */
export type TranslatedPrivilege = 'browse' | 'read'
export interface TranslatedGrant extends MirrorGrant { privilege: TranslatedPrivilege }
/** Grants sorted by (full_name, principal), labels by (full_name, label), unmatched by principal. */
export interface Translation { grants: TranslatedGrant[]; labels: MirrorLabel[]; unmatched: Unmatched[] }
export interface MirrorNode { source_full_name: string; [field: string]: unknown }
/** Rows keyed by: nodes source_full_name; grants (full_name, principal); labels (full_name, label). */
export interface MirrorState { nodes: MirrorNode[]; grants: MirrorGrant[]; labels: MirrorLabel[] }
export interface ChangedGrant extends MirrorGrant { previous: CcPrivilege }
/** Every list sorted by its key (see MirrorState). */
export interface MirrorDiff {
  add: MirrorState
  change: { nodes: MirrorNode[]; grants: ChangedGrant[]; labels: MirrorLabel[] }
  remove: MirrorState
  withdraw: boolean
}
export type Answer = { ok: true; [key: string]: unknown } | { ok: false; error: string }

/** A contract 5 answer: a core refusal as given (`reason` + `status` for tickets, `refuse` otherwise), or an error. */
export type DelegationAnswer = { ok: true; [key: string]: unknown } | { ok: false; error?: string; reason?: string; refuse?: string; status?: number }
export interface TicketRow {
  ticket_hash: string; task_id: string; workspace_id: string; chain: string[]; depth: number; audience: string
  expires_at: number; ended_at: number | null; epoch: number
}
export interface TicketFacts {
  presented: string; credential: { principal: string; workspace: string }; row: TicketRow | null; epoch: number; now: number
}
export interface AssertionClaimsIn {
  seed: string; pairwise_key: string; iss: string; agent: string; task: string; chain: string[]; subject: 'pairwise' | 'principal_id'
  iat: number; ttl_s: number; jti?: string
}
export interface PublicKeyIn { kid: string; public: string }

export type GatewayAnswer = { ok: true; [key: string]: unknown } | { ok: false; error?: string; refuse: string; status: number; reason?: string }

export declare class IdentityUnavailable extends Error { cause: unknown }
export declare class Identity {
  readonly supported: boolean
  readonly supportedMirror: boolean
  readonly supportedGateway: boolean
  /** A failure answers `{ok: false, refuse, status}`, never an allow. */
  handleGateway(op: string, fields?: Record<string, unknown>): GatewayAnswer
  outbound(fields: Record<string, unknown>): GatewayAnswer
  replyHeaders(fields: Record<string, unknown>): GatewayAnswer
  inbound(fields: Record<string, unknown>): GatewayAnswer
  assertSign(fields: Record<string, unknown>): GatewayAnswer
  assertVerify(fields: Record<string, unknown>): GatewayAnswer
  hopSign(fields: Record<string, unknown>): GatewayAnswer
  hopVerify(fields: Record<string, unknown>): GatewayAnswer
  readonly supportedDelegation: boolean
  /** A failure answers `ok: false`, never an allow. */
  handleDelegation(op: string, fields?: Record<string, unknown>): DelegationAnswer
  ticketNew(): DelegationAnswer
  ticketHash(ticket: string): string | null
  ticketAdmit(facts: TicketFacts): DelegationAnswer
  pairwise(key: string, agent: string, principal: string): string | null
  assertion(claims: AssertionClaimsIn): DelegationAnswer
  verifyAssertion(assertion: string, keys: PublicKeyIn[], expect: { iss: string; aud: string; now: number }): DelegationAnswer
  cardSign(seed: string, kid: string, card: Record<string, unknown>): Record<string, unknown> | null
  cardVerify(card: Record<string, unknown>, keys: PublicKeyIn[]): DelegationAnswer
  a2aJwk(seed: string): Record<string, unknown> | null
  handle(op: string, fields?: Record<string, unknown>): Answer
  handleMirror(op: string, fields?: Record<string, unknown>): Answer
  ucTranslateGrants(securables: Securable[], principals: Record<string, string>): Translation | null
  mirrorDiff(current: MirrorState, desired: MirrorState): MirrorDiff | null
}
export declare const GATEWAY_CONTRACT: 3
export declare const GATEWAY_OPS: string[]
export declare const DELEGATION_CONTRACT: 5
export declare const DELEGATION_OPS: string[]
export declare function loadIdentity(opts?: { loadNative?: () => unknown }): Identity
