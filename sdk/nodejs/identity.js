'use strict'
/**
 * Identity decisions for Node.js: `require('context-compiler/identity')`.
 *
 * The Rust decisions (cc-identity) through the same native addon as the rule engine; this file builds the request
 * and turns JSON text into objects. It decides nothing. The Python counterpart is context_compiler.idp.
 *
 * Contract 1 carries the identity ops (`handle`, sent at version 1); contract 2 adds the Databricks mirror's
 * decisions (`ucTranslateGrants`, `mirrorDiff`, sent at version 2). Contract 3 adds the gateway ops (`handleGateway`, `outbound`, `inbound`, ...), which answer
 * `{ok: false, error, refuse, status}` on any failure. Contract 5 adds the A2A gateway's identity artefacts
 * (`handleDelegation`, `ticketNew`, `ticketHash`, `ticketAdmit`, `pairwise`, `assertion`, `verifyAssertion`,
 * `cardSign`, `cardVerify`, `a2aJwk`); a contract 5 error answers `{ok: false, error, reason, refuse, status}` and a
 * core refusal passes as the core gave it (`ok` false). A core that does not answer a contract refuses
 * its ops (`unsupported_core`). Every failure is a refusal, never an exception: `handle` answers
 * `{ok: false, error}`, `ucTranslateGrants` and `mirrorDiff` answer null (the caller writes nothing). A missing addon
 * throws IdentityUnavailable from `loadIdentity()`.
 */
const { loadNative } = require('./catalog')

const IDENTITY_CONTRACT = 1
const MIRROR_CONTRACT = 2
const GATEWAY_CONTRACT = 3
const DELEGATION_CONTRACT = 5
const DELEGATION_OPS = ['ticket_new', 'ticket_hash', 'ticket_admit', 'pairwise', 'assertion', 'verify_assertion', 'card_sign', 'card_verify', 'a2a_jwk']
const UNSUPPORTED_CORE = 'unsupported_core'
const GATEWAY_OPS = ['gateway_outbound', 'gateway_reply_headers', 'gateway_inbound', 'gateway_assert_sign', 'gateway_assert_verify', 'gateway_hop_sign', 'gateway_hop_verify']

/** The refusal a gateway call answers when it cannot be decided: `ok` is false, so a host that checks only `ok` refuses. */
const gatewayClosed = (error, status = 503) => ({ ok: false, error, refuse: error, status })
/** The refusal a delegation call answers when it cannot be decided (ticket admission reads `reason`). */
const delegationClosed = (error, status = 503) => ({ ok: false, error, reason: error, refuse: error, status })

class IdentityUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler identity: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'IdentityUnavailable'
    this.cause = cause
  }
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
const isList = (v) => Array.isArray(v)

class Identity {
  constructor(native) {
    this.native = native
    let contracts = []
    try { contracts = Array.from(native.identityContracts(), Number) } catch { contracts = [] }
    this.supported = contracts.includes(IDENTITY_CONTRACT)
    this.supportedMirror = contracts.includes(MIRROR_CONTRACT)
    this.supportedGateway = contracts.includes(GATEWAY_CONTRACT)
    this.supportedDelegation = contracts.includes(DELEGATION_CONTRACT)
  }

  _call(v, supported, op, fields, closed = (error) => ({ ok: false, error })) {
    if (!supported) return closed(UNSUPPORTED_CORE)
    let raw
    try {
      raw = this.native.identityHandle(JSON.stringify({ ...(isObj(fields) ? fields : {}), v, op }))
    } catch (e) {
      return closed(e instanceof TypeError || e instanceof RangeError ? 'invalid_request' : 'engine_error', 500)
    }
    try {
      const out = JSON.parse(raw)
      return isObj(out) ? out : closed('unreadable_answer', 500)
    } catch {
      return closed('unreadable_answer', 500)
    }
  }

  /** One contract 1 request (`{ok: false, error}` on any failure). */
  handle(op, fields = {}) { return this._call(IDENTITY_CONTRACT, this.supported, op, fields) }

  /** One contract 2 (Databricks mirror) request (`{ok: false, error}` on any failure). */
  handleMirror(op, fields = {}) { return this._call(MIRROR_CONTRACT, this.supportedMirror, op, fields) }

  /** One contract 3 (gateway) request. Any failure answers `{ok: false, error, refuse, status}` (never an allow). */
  handleGateway(op, fields = {}) {
    if (!GATEWAY_OPS.includes(op)) return gatewayClosed('unknown_op', 400)
    return this._call(GATEWAY_CONTRACT, this.supportedGateway, op, fields, gatewayClosed)
  }
  outbound(fields) { return this.handleGateway('gateway_outbound', fields) }
  replyHeaders(fields) { return this.handleGateway('gateway_reply_headers', fields) }
  inbound(fields) { return this.handleGateway('gateway_inbound', fields) }
  assertSign(fields) { return this.handleGateway('gateway_assert_sign', fields) }
  assertVerify(fields) { return this.handleGateway('gateway_assert_verify', fields) }
  hopSign(fields) { return this.handleGateway('gateway_hop_sign', fields) }
  hopVerify(fields) { return this.handleGateway('gateway_hop_verify', fields) }

  /** One contract 5 (A2A delegation) request. A core refusal passes as given (`ok` false); any error answers
   * `{ok: false, error, reason, refuse, status}` (never an allow). */
  handleDelegation(op, fields = {}) {
    if (!DELEGATION_OPS.includes(op)) return delegationClosed('unknown_op', 400)
    const out = this._call(DELEGATION_CONTRACT, this.supportedDelegation, op, fields, delegationClosed)
    if (out.ok !== true && typeof out.error === 'string' && !('reason' in out)) {
      return delegationClosed(out.error, out.error === UNSUPPORTED_CORE ? 503 : 500)
    }
    return out
  }
  /** `{ok: true, ticket, hash}`: a fresh `cca2a_` ticket (only `hash` is stored). */
  ticketNew() { return this.handleDelegation('ticket_new') }
  /** The stored form (SHA-256 hex) of a presented ticket; null when it is not a ticket's shape or on any error. */
  ticketHash(ticket) {
    const out = this.handleDelegation('ticket_hash', { ticket })
    return out.ok === true && typeof out.hash === 'string' ? out.hash : null
  }
  /** `{ok: true, chain, depth, task, workspace}` or `{ok: false, reason, status}` (AG8). */
  ticketAdmit(facts) { return this.handleDelegation('ticket_admit', facts) }
  /** The `ccp_` pairwise id of `principal` at `agent` under the install's pairwise key (CC_A2A_PAIRWISE_KEY); null on any error. */
  pairwise(key, agent, principal) {
    const out = this.handleDelegation('pairwise', { key, agent, principal })
    return out.ok === true && typeof out.id === 'string' ? out.id : null
  }
  /** `{ok: true, assertion, jti, exp, kid}` (AG9). */
  assertion(claims) { return this.handleDelegation('assertion', claims) }
  /** `{ok: true, claims, chain, ttl_s, kid}` or `{ok: false, refuse}`. */
  verifyAssertion(assertion, keys, expect) { return this.handleDelegation('verify_assertion', { assertion, keys, expect }) }
  /** The card with its signatures replaced by the install's (AG16); null on any error. */
  cardSign(seed, kid, card) {
    const out = this.handleDelegation('card_sign', { seed, kid, card })
    return out.ok === true && isObj(out.card) ? out.card : null
  }
  /** `{ok: true, kid}` or `{ok: false, refuse}`. */
  cardVerify(card, keys) { return this.handleDelegation('card_verify', { card, keys }) }
  /** The public JWK of the install's A2A signing key; null on any error. */
  a2aJwk(seed) {
    const out = this.handleDelegation('a2a_jwk', { seed })
    return out.ok === true && isObj(out.jwk) ? out.jwk : null
  }

  /** `{grants, labels, unmatched}` the Unity Catalog securables give (browse or read only, on 2- and 3-part full
   * names only, read only on 3-part ones; grants sorted by (full_name, principal)); null on any error. */
  ucTranslateGrants(securables, principals) {
    const out = this.handleMirror('uc_translate_grants', { securables, principals })
    if (out.ok === true && isList(out.grants) && isList(out.labels) && isList(out.unmatched)) {
      return { grants: out.grants, labels: out.labels, unmatched: out.unmatched }
    }
    return null
  }

  /** `{add, change, remove, withdraw}` from the current rows to the desired ones (grants keyed by (full_name,
   * principal)); null on any error. */
  mirrorDiff(current, desired) {
    const out = this.handleMirror('mirror_diff', { current, desired })
    const rows = (r) => isObj(r) && isList(r.nodes) && isList(r.grants) && isList(r.labels)
    if (out.ok === true && typeof out.withdraw === 'boolean' && rows(out.add) && rows(out.change) && rows(out.remove)) {
      return { add: out.add, change: out.change, remove: out.remove, withdraw: out.withdraw }
    }
    return null
  }
}

/** Identity decisions over the native addon (`{loadNative}` replaces the loader, for tests). Throws IdentityUnavailable. */
function loadIdentity({ loadNative: loader } = {}) {
  let n
  try { n = loadNative(loader) } catch (e) { throw new IdentityUnavailable(e) }
  return new Identity(n)
}

module.exports = { loadIdentity, Identity, IdentityUnavailable, IDENTITY_CONTRACT, MIRROR_CONTRACT, GATEWAY_CONTRACT, GATEWAY_OPS, DELEGATION_CONTRACT, DELEGATION_OPS, UNSUPPORTED_CORE }
