'use strict'
/**
 * C3 catalog for Node.js: `require('context-compiler/catalog')`.
 *
 * The Rust decisions (cc-catalog contracts 1-7: scopes, workspaces, workspace access tokens, the tool registry,
 * the tool gate, projects, asset grants, the MCP gateway and the A2A gateway's agent access decision) through the same native addon as the rule engine; this file only builds the JSON requests and reads
 * the answers. It decides nothing.
 *
 * Every failure is a denial: an error answer, an engine error or an unreadable answer gives `allowed: false`, a
 * refused request, an unforwarded reply or a dropped event; never an exception the caller could mistake for "no check
 * ran". The loaded addon must answer contracts 3 and 4 (`catalogContracts()`); otherwise every call answers a denial with
 * `unsupported_core`. A missing addon throws `CatalogUnavailable` from `loadCatalog()`.
 */
const path = require('node:path')

/** The contract version the loaded core must answer. */
const CONTRACT_VERSION = 3
const WS_CONTRACT = 2
/** The contract version of the project requests (prjEnter, prjDecide, projectsOf). */
const PRJ_CONTRACT = 4
/** The contract version of the asset requests (assetDecide, assetsVisible) and of the proxy tool gate's verdicts. */
const ASSET_CONTRACT = 5
const R1_CONTRACT = 1
/** The contract version of the MCP gateway decisions (mcpGate, mcpSnapshot, mcpDiff). */
const MCP_CONTRACT = 6
/** The contract version of the A2A gateway decisions (agentDecide, namespaceReadFor). */
const A2A_CONTRACT = 7
const UNSUPPORTED_CORE = 'unsupported_core'
/** The provider request shapes the gate rewrites. */
const SHAPES = ['anthropic_messages', 'openai_chat', 'openai_responses']

class CatalogUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler catalog: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'CatalogUnavailable'
    this.cause = cause
  }
}

class CatalogError extends Error {
  constructor(code) {
    super(code)
    this.name = 'CatalogError'
    this.code = code
  }
}

let native = null
function loadNative(loader) {
  if (loader) return loader()
  if (!native) native = require(path.join(__dirname, 'native', `cc_rules.${process.platform}-${process.arch}.node`))
  return native
}

const text = (v) => (Buffer.isBuffer(v) || v instanceof Uint8Array ? Buffer.from(v).toString('utf8') : typeof v === 'string' ? v : JSON.stringify(v))
const chainList = (chain) => (Array.isArray(chain) ? chain : [chain])
/** `extra` plus `within` when one is given. */
const withWithin = (extra, within) => (within == null ? extra : { ...extra, within })
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

function parse(raw) {
  try {
    const v = JSON.parse(raw)
    return isObj(v) ? v : { ok: false, error: 'unreadable_answer' }
  } catch {
    return { ok: false, error: 'unreadable_answer' }
  }
}

/** The fail-closed answer of a gate method: refuse the request, forward no reply, drop the event. */
function closed(method, code) {
  if (method === 'filterRequest') {
    return { ok: false, error: code, changed: false, set: {}, remove: [], refuse: 'gate_error', report: { allowed: 0, withheld: [], unregistered: [] } }
  }
  // changed: true as the core's own gate_error answer: "unchanged, forward yours" must never be read here.
  if (method === 'reply') return { ok: false, error: code, changed: true, body: null, withheld: [] }
  if (method === 'event') return { ok: false, error: code, action: 'drop', events: [], withheld: [] }
  return { ok: false, error: code, withheld: [], replaced: 0 }
}

const isList = Array.isArray

/** Whether a core answer has the fields its method promises (a structural check only; the core decided). */
function wellFormed(method, out) {
  if (method === 'finish') return isList(out.withheld) && Number.isInteger(out.replaced)
  if (out.ok !== true) return false
  if (method === 'filterRequest') {
    return typeof out.changed === 'boolean' && isObj(out.set) && isList(out.remove) &&
      (out.refuse === null || out.refuse === undefined || typeof out.refuse === 'string') && isObj(out.report)
  }
  if (method === 'reply') {
    return typeof out.changed === 'boolean' && isList(out.withheld) &&
      (out.changed ? typeof out.body === 'string' : out.body === null || out.body === undefined)
  }
  return ['pass', 'replace', 'drop'].includes(out.action) && isList(out.events) && isList(out.withheld)
}

/**
 * The tool gate of one request: every method returns an object (spec 5.4) and never throws.
 *
 * ALWAYS CHECK `ok` FIRST. `ok: false` means forward NOTHING for that step: not the original bytes, not `body` (which
 * is null). A gate that could not be built (`error` set), a core without contract 3, an engine error, a panic or an
 * unreadable or malformed answer gives the fail-closed answer: `filterRequest` refuses (`refuse: 'gate_error'`),
 * `reply` has `body: null` (send an error to the client, never the upstream reply), `event` drops, `finish` reports
 * nothing; each with `ok: false` and `error`. With `ok: true` a `refuse` that is not null still means forward nothing.
 * `body` and `events[].data` stay JSON text (the bytes the host sends).
 */
class ToolGate {
  constructor(inner, error = null) {
    this._inner = inner
    this.error = inner ? error : error || 'engine_error'
  }
  _call(method, ...args) {
    if (this.error) return closed(method, this.error)
    let out
    try { out = parse(this._inner[method](...args.map(text))) } catch { return closed(method, 'engine_error') }
    if (wellFormed(method, out)) return out
    return closed(method, typeof out.error === 'string' ? out.error : 'unreadable_answer')
  }
  /**
   * The request's tool fields (an object or its JSON text) -> {ok, changed, set, remove, refuse, report}. Check `ok`
   * and `refuse` first: `ok: false` or a `refuse` code forwards nothing; otherwise `changed: false` forwards the body
   * unchanged and `changed: true` applies `set` and `remove`.
   */
  filterRequest(fields) { return this._call('filterRequest', fields) }
  /**
   * A non-streamed reply body (JSON text, Buffer or object) -> {ok, changed, body, withheld}.
   * - `ok: false`: forward NOTHING (`body` is null; the reply may carry a withheld tool call).
   * - `ok: true, changed: false`: forward the original reply bytes unchanged (`body` is null).
   * - `ok: true, changed: true`: forward `body` (JSON text) instead of the original.
   * Never forward `body` when it is null, and never fall back to the original unless `ok` is true.
   */
  reply(body) { return this._call('reply', body) }
  /** One SSE event's data -> {ok, action, events, withheld}. `drop` (always when `ok` is false): send nothing. */
  event(payload) { return this._call('event', payload) }
  /** The end of the request or stream -> {withheld, replaced}. */
  finish() { return this._call('finish') }
}

const rpcRefusal = (code) => JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32003, message: code } })

/** The fail-closed answer of an MCP gate method: answer the client with a refusal (nothing reaches the upstream), drop what the server sent. */
function mcpClosed(method, code) {
  if (method === 'client') return { ok: false, error: code, action: 'answer', message: null, answer: rpcRefusal(code), method: null, id: null, records: [], allowed: null }
  if (method === 'list' || method === 'listProbe') return { ok: false, error: code, answer: rpcRefusal(code), records: [], quarantine: null }
  return { ok: false, error: code, action: 'drop', message: null, reprobe: false, reason: code }
}

const strOrNull = (v) => v === null || v === undefined || typeof v === 'string'

/** Whether a core answer has the fields its method promises (a structural check only; the core decided). */
function mcpWellFormed(method, out) {
  if (out.ok !== true) return false
  if (method === 'client') {
    return ['forward', 'answer', 'list', 'drop'].includes(out.action) && isList(out.records) && strOrNull(out.message) && strOrNull(out.answer) &&
      (out.action !== 'forward' || typeof out.message === 'string') && (out.action !== 'answer' || typeof out.answer === 'string')
  }
  if (method === 'list' || method === 'listProbe') return typeof out.answer === 'string' && isList(out.records)
  return ['pass', 'drop'].includes(out.action) && typeof out.reprobe === 'boolean' && strOrNull(out.message) &&
    (out.action !== 'pass' || typeof out.message === 'string')
}

/**
 * A probe's canonical snapshot, parsed and digested once, for `McpGate.list`: answering many client `tools/list` calls
 * of one probe then does not parse the probe again. `error` is set (and `digest` null) when it could not be built.
 */
class McpProbe {
  constructor(inner, error = null) {
    this._inner = inner
    this.error = inner ? error : error || 'engine_error'
  }
  get digest() { return this._inner ? this._inner.digest : null }
}

/**
 * The MCP gate of one gateway HTTP request: every method returns an object and never throws.
 *
 * ALWAYS CHECK `ok` FIRST. `ok: false` means nothing reaches the upstream and nothing reaches the client from the
 * upstream: `client` and `list` carry an `answer` (JSON text, a JSON-RPC error) to send to the client; `server` drops.
 * A gate that could not be built (`error` set), a core without contract 6, an engine error, a panic or an unreadable
 * answer gives that closed shape with `error`. With `ok: true`, `action` says what to do: `client`: `forward` (send
 * `message` upstream), `answer` (send `answer` to the client), `list` (answer with `list` from the probe) or `drop`;
 * `server`: `pass` (send `message` to the client) or `drop`. `message` and `answer` stay JSON text.
 */
class McpGate {
  constructor(inner, error = null) {
    this._inner = inner
    this.error = inner ? error : error || 'engine_error'
  }
  _call(method, ...args) {
    if (this.error) return mcpClosed(method, this.error)
    let out
    try { out = parse(this._inner[method](...args)) } catch { return mcpClosed(method, 'engine_error') }
    if (mcpWellFormed(method, out)) return out
    return mcpClosed(method, typeof out.error === 'string' ? out.error : 'unreadable_answer')
  }
  /** One client->server message (JSON text or Buffer) -> {ok, action, message, answer, method, id, records, allowed}. */
  client(message) { return this._call('client', text(message)) }
  /**
   * Answer the client's `tools/list` or `prompts/list` (`method`, JSON-RPC id `id`) from the probe: `snapshot` is a
   * McpProbe (parsed once, preferred) or a snapshot object / its JSON text (parsed on this call).
   * -> {ok, answer, records, quarantine}: send `answer`; a `quarantine` {digest} means the probe differs from the
   * approved snapshot, which the host records.
   */
  list(id, method, snapshot) {
    if (snapshot instanceof McpProbe) {
      if (!snapshot._inner) return mcpClosed('list', snapshot.error || 'engine_error')
      return this._call('listProbe', JSON.stringify(id), String(method), snapshot._inner)
    }
    return this._call('list', JSON.stringify(id), String(method), text(snapshot))
  }
  /** One server->client message (JSON text or Buffer) -> {ok, action, message, reprobe, reason}. */
  server(message) { return this._call('server', text(message)) }
}

/** Authentication failures per client address. Fails closed: any error, or an unsupported core, answers blocked. */
class FailureLimiter {
  constructor(inner) { this._inner = inner }
  blocked(addr, now) {
    try { return !this._inner || this._inner.blocked(String(addr), Math.trunc(now)) === true } catch { return true }
  }
  fail(addr, now) {
    try { if (this._inner) this._inner.fail(String(addr), Math.trunc(now)) } catch { /* never raised into a request */ }
  }
}

class Snapshot {
  constructor(inner) { this._inner = inner }
  get version() { return this._inner.version() }
  get mode() { return this._inner.mode() }
  /** One request object against this snapshot; the answer object (`{ok: false, error}` on any failure). */
  handle(request) {
    try { return parse(this._inner.handle(JSON.stringify(request))) } catch { return { ok: false, error: 'engine_error' } }
  }
}

class Catalog {
  constructor(raw) {
    this.native = raw
    let contracts = []
    try { contracts = Array.from(raw.catalogContracts(), Number) } catch { contracts = [] }
    this.contracts = contracts
    this.supported = contracts.includes(CONTRACT_VERSION) && contracts.includes(PRJ_CONTRACT)
    /** Whether the core answers contract 5 (asset-scoped grants); asset calls deny (unsupported_core) when it does not. */
    this.assetsSupported = contracts.includes(ASSET_CONTRACT)
  }

  /** One stateless request object (`{v, op, ...}`, the whole hierarchy with it); the answer object. */
  handle(request) {
    if (!this.supported && request && request.v !== R1_CONTRACT) return { ok: false, error: UNSUPPORTED_CORE }
    try { return parse(this.native.catalogHandle(JSON.stringify(request))) } catch { return { ok: false, error: 'engine_error' } }
  }

  /** The four-argument access decision (`{op: 'decide' | 'explain' | 'effective_permissions' | 'actions', subject, action, resource, context, nodes}`); the answer object. No logic here: the core decides. */
  decide(request) {
    try { return parse(this.native.catalogDecide(JSON.stringify(request))) } catch { return { ok: false, error: 'engine_error' } }
  }

  /**
   * A snapshot (a Promise) of `nodes` [{id, parent, name}], with `workspaces` / `bindings` (contract 2) and the tool
   * `registry` / `unregistered` policy (contract 3) and `projects` (contract 4) and `assets` [{id, namespace}] (contract 5). Rejects with a CatalogError carrying the Rust code.
   */
  async snapshot(mode, nodes, version, { workspaces, bindings, registry, unregistered = 'allow', projects, assets } = {}) {
    const tools = registry !== undefined || unregistered !== 'allow'
    if ((workspaces !== undefined || bindings !== undefined || tools || projects !== undefined || assets !== undefined) && !this.supported) throw new CatalogError(UNSUPPORTED_CORE)
    if (assets !== undefined && !this.assetsSupported) throw new CatalogError(UNSUPPORTED_CORE)
    const parts = JSON.stringify({ workspaces: workspaces || [], bindings: bindings || [] })
    const reg = tools ? JSON.stringify({ registry: registry || [], unregistered }) : undefined
    const prj = projects !== undefined ? JSON.stringify({ projects }) : undefined
    const ast = assets !== undefined ? JSON.stringify({ assets }) : undefined
    try {
      return new Snapshot(await this.native.CatalogSnapshot.build(String(mode), JSON.stringify(nodes), Number(version), parts, reg, prj, ast))
    } catch (e) {
      throw new CatalogError(e && typeof e.message === 'string' && /^[a-z_]+$/.test(e.message) ? e.message : 'engine_error')
    }
  }

  /** A new token {token, token_id, prefix, hash}: store prefix and hash, show token once. Throws CatalogError. */
  tokenMint() {
    if (!this.supported) throw new CatalogError(UNSUPPORTED_CORE)
    try { return JSON.parse(this.native.tokenMint()) } catch (e) {
      throw new CatalogError(e && e.message === 'rng_unavailable' ? 'rng_unavailable' : 'engine_error')
    }
  }

  /** The token id of a well-formed token, else null. Never echoes the input. */
  tokenParse(token) {
    if (!this.supported || typeof token !== 'string') return null
    try { return this.native.tokenParse(token) ?? null } catch { return null }
  }

  /** SHA-256 hex of the whole token. Throws CatalogError. */
  tokenHash(token) {
    if (!this.supported) throw new CatalogError(UNSUPPORTED_CORE)
    if (typeof token !== 'string') throw new CatalogError('invalid_request')
    try { return this.native.tokenHash(token) } catch { throw new CatalogError('engine_error') }
  }

  /** Check `token` against the facts read for its id (null when unknown) at `now` (unix s): {allowed, reason, token_id}. */
  tokenCheck(token, facts, now) {
    if (!this.supported) return { allowed: false, reason: UNSUPPORTED_CORE, token_id: null }
    if (typeof token !== 'string') return { allowed: false, reason: 'invalid_credential', token_id: null }
    let out
    try { out = parse(this.native.tokenCheck(token, facts == null ? null : JSON.stringify(facts), Math.trunc(now))) } catch { out = { ok: false, error: 'engine_error' } }
    if (out.ok !== true) return { allowed: false, reason: String(out.error || 'invalid_request'), token_id: null }
    return { allowed: out.allowed === true, reason: out.reason, token_id: typeof out.token_id === 'string' ? out.token_id : null }
  }

  /** A failure limiter (perMinute = 20, blockS = 60, capacity = 65536). */
  failureLimiter({ perMinute = 20, blockS = 60, capacity = 65536 } = {}) {
    if (!this.supported) return new FailureLimiter(null)
    try { return new FailureLimiter(new this.native.FailureLimiter(perMinute, blockS, capacity)) } catch { return new FailureLimiter(null) }
  }

  /** One tool_filter / server_filter request over `keys`; fail closed (every key withheld with the code). */
  _filter(op, field, snap, chain, workspace, keys) {
    try { keys = typeof keys === 'string' ? [keys] : Array.from(keys) } catch { keys = [] }
    let out = { ok: false, error: UNSUPPORTED_CORE }
    if (this.supported && this.assetsSupported) {
      try {
        // Contract 5 verdicts, as the proxy's tool gate decides (an asset grant on a registration counts).
        out = snap.handle({ v: ASSET_CONTRACT, op, chain: chainList(chain), workspace, [field]: keys })
      } catch { out = { ok: false, error: 'engine_error' } }
    }
    if (out.ok === true && Array.isArray(out.allowed) && Array.isArray(out.withheld) && Array.isArray(out.unregistered)) {
      return { allowed: out.allowed, withheld: out.withheld, unregistered: out.unregistered }
    }
    const code = out.ok !== true && typeof out.error === 'string' ? out.error : 'unreadable_answer'
    const seen = [...new Set(keys.map((k) => (typeof k === 'string' ? k : '-')))]
    return { allowed: [], withheld: seen.map((key) => ({ key, reason: code, asset_id: null, chain_failed: null })), unregistered: [], error: code }
  }

  /**
   * Which tool `keys` the chain (a principal, or a list origin first; [] unattributed) may use in `workspace`:
   * {allowed, withheld, unregistered}. Any error withholds every key with the error code as the reason.
   */
  toolFilter(snap, chain, workspace, keys) { return this._filter('tool_filter', 'tools', snap, chain, workspace, keys) }

  /**
   * As toolFilter, for MCP servers attached whole (no tool list), keyed by server name: allowed iff every tool the
   * server could serve would be. Any error withholds every server with the error code as the reason.
   */
  serverFilter(snap, chain, workspace, servers) { return this._filter('server_filter', 'servers', snap, chain, workspace, servers) }

  /**
   * The asset ids the snapshot's registry left out because their name is invalid for their kind (Rust's
   * Registry::skipped): they govern nothing. Throws CatalogError when it cannot be read.
   */
  skipped(snap) {
    if (!this.supported) throw new CatalogError(UNSUPPORTED_CORE)
    let out
    try { out = snap._inner.skipped() } catch { throw new CatalogError('engine_error') }
    if (!Array.isArray(out) || !out.every((a) => typeof a === 'string')) throw new CatalogError('unreadable_answer')
    return out
  }

  /** One contract 4 request; `{ok: false, error}` on any failure (a core without contract 4 included). */
  _ask4(op, snap, chain, extra) {
    if (!this.supported) return { ok: false, error: UNSUPPORTED_CORE }
    try {
      const out = snap.handle({ v: PRJ_CONTRACT, op, chain: chainList(chain), ...extra })
      return isObj(out) ? out : { ok: false, error: 'unreadable_answer' }
    } catch { return { ok: false, error: 'engine_error' } }
  }

  /** May `chain` (a principal, or a list, origin first) work inside `project` (`within`: a workspace id; a project of any other workspace is unknown_project)? {allowed, reason, chain_failed}; any error is a denial. */
  prjEnter(snap, chain, project, within) {
    const out = this._ask4('prj_enter', snap, chain, withWithin({ project }, within))
    if (out.ok !== true) return { allowed: false, reason: String(out.error || 'invalid_request'), chain_failed: null }
    return { allowed: out.allowed === true, reason: out.reason, chain_failed: out.chain_failed ?? null }
  }

  /** prjEnter, the workspace decision and the project's bindings for `need` on `scope`: {allowed, reason, effective, chain_failed}. */
  prjDecide(snap, chain, project, scope, need, within) {
    const out = this._ask4('prj_decide', snap, chain, withWithin({ project, scope, need }, within))
    if (out.ok !== true) return { allowed: false, reason: String(out.error || 'invalid_request'), effective: null, chain_failed: null }
    return { allowed: out.allowed === true, reason: out.reason, effective: out.effective ?? null, chain_failed: out.chain_failed ?? null }
  }

  /** The projects `who` may enter, [{id, name, kind, workspace}]; [] on any error. */
  projectsOf(snap, who) {
    const out = this._ask4('projects_of', snap, [who], {})
    return out.ok === true && Array.isArray(out.projects) ? out.projects : []
  }

  /** One contract 5 request; `{ok: false, error}` on any failure (a core without contract 5 included). */
  _ask5(op, snap, chain, extra) {
    if (!this.assetsSupported) return { ok: false, error: UNSUPPORTED_CORE }
    try {
      const out = snap.handle({ v: ASSET_CONTRACT, op, chain: chainList(chain), ...extra })
      return isObj(out) ? out : { ok: false, error: 'unreadable_answer' }
    } catch { return { ok: false, error: 'engine_error' } }
  }

  /** May `chain` do `need` on `asset` in `workspace`? A grant on the asset itself counts, never beyond that asset. {allowed, reason, effective, chain_failed}; any error is a denial. */
  assetDecide(snap, chain, workspace, asset, need) {
    const out = this._ask5('asset_decide', snap, chain, { workspace, asset, need })
    if (out.ok !== true) return { allowed: false, reason: String(out.error || 'invalid_request'), effective: null, chain_failed: null }
    return { allowed: out.allowed === true, reason: out.reason, effective: out.effective ?? null, chain_failed: out.chain_failed ?? null }
  }

  /** The assets of `namespace` where every link of `chain` may `need` in `workspace`: {all, assets}; any error is {all: false, assets: [], error}. */
  assetsVisible(snap, chain, workspace, namespace, need) {
    const out = this._ask5('assets_visible', snap, chain, { workspace, scope: namespace, need })
    if (out.ok !== true) return { all: false, assets: [], error: String(out.error || 'invalid_request') }
    return { all: out.all === true, assets: Array.isArray(out.assets) ? out.assets : [] }
  }

  /** Whether the core answers contract 7 (the A2A gateway); agentDecide and namespaceReadFor deny (unsupported_core) when it does not. */
  get a2aSupported() { return this.contracts.includes(A2A_CONTRACT) }

  /** One contract 7 request; `{ok: false, error}` on any failure (a core without contract 7 included). */
  _ask7(op, snap, chain, extra) {
    if (!this.a2aSupported) return { ok: false, error: UNSUPPORTED_CORE }
    try {
      const who = isObj(chain) ? { principal: chain } : { chain: Array.from(chain) }
      const out = snap.handle({ v: A2A_CONTRACT, op, ...who, ...extra })
      return isObj(out) ? out : { ok: false, error: 'unreadable_answer' }
    } catch { return { ok: false, error: 'engine_error' } }
  }

  /**
   * May `chain` (a principal, or principals origin first and the caller last) call the agent described by `agentState`
   * ({asset, status, max_depth?}) in `workspace`? Every link needs read on the agent asset, then the cycle, depth and
   * status rules apply. {allowed, reason, chain_failed, depth, effective}; never throws: any error is the closed answer
   * {allowed: false, reason: <code>, chain_failed: null, depth: 0, effective: null}.
   */
  agentDecide(snap, chain, workspace, agentState) {
    const closed = (code) => ({ allowed: false, reason: code, chain_failed: null, depth: 0, effective: null })
    if (!this.a2aSupported) return closed(UNSUPPORTED_CORE)
    if (!isObj(agentState)) return closed('invalid_agent_state')
    const { asset, ...state } = agentState
    if (typeof asset !== 'string') return closed('missing_asset')
    const out = this._ask7('agent_decide', snap, chain, { workspace, asset, agent_state: state })
    if (out.ok !== true) return closed(String(out.error || 'invalid_request'))
    return {
      allowed: out.allowed === true, reason: out.reason, chain_failed: out.chain_failed ?? null,
      depth: Number.isInteger(out.depth) ? out.depth : 0, effective: out.effective ?? null,
    }
  }

  /**
   * Decide every hop of a delegated chain again (a ticket's chain after the auth epoch moved): `chain` the principal of
   * every link (origin first, the audience last), `agents` one entry per link, the link's gateway state {status,
   * max_depth} when it is a registered agent, else null. {allowed, reason, chain_failed, depth, effective, hop}; never
   * throws: any error is the closed answer.
   */
  chainDecide(snap, chain, workspace, agents) {
    const closed = (code) => ({ allowed: false, reason: code, chain_failed: null, depth: 0, effective: null, hop: null })
    if (!this.a2aSupported) return closed(UNSUPPORTED_CORE)
    if (!Array.isArray(chain) || !Array.isArray(agents)) return closed('invalid_request')
    const out = this._ask7('chain_decide', snap, chain, { workspace, agents })
    if (out.ok !== true) return closed(String(out.error || 'invalid_request'))
    return {
      allowed: out.allowed === true, reason: out.reason, chain_failed: out.chain_failed ?? null,
      depth: Number.isInteger(out.depth) ? out.depth : 0, effective: out.effective ?? null,
      hop: Number.isInteger(out.hop) ? out.hop : null,
    }
  }

  /** May the `agent` principal (kind agent) read `namespace` in `workspace`? Asset grants never count. {allowed, reason, effective, chain_failed}; any error is a denial. */
  namespaceReadFor(snap, agent, workspace, namespace) {
    const out = this._ask7('namespace_read_for', snap, agent, { workspace, scope: namespace })
    if (out.ok !== true) return { allowed: false, reason: String(out.error || 'invalid_request'), effective: null, chain_failed: null }
    return { allowed: out.allowed === true, reason: out.reason, effective: out.effective ?? null, chain_failed: out.chain_failed ?? null }
  }

  /** Whether the core answers contract 6 (the MCP gateway); MCP calls answer the closed shape (unsupported_core) when it does not. */
  get mcpSupported() { return this.contracts.includes(MCP_CONTRACT) }

  /** Parse a probe snapshot (an object as mcpSnapshot returns it, or its JSON text) once. Never throws. */
  mcpProbe(snapshot) {
    if (!this.mcpSupported) return new McpProbe(null, UNSUPPORTED_CORE)
    try { return new McpProbe(new this.native.McpProbe(text(snapshot))) } catch (e) {
      const code = e && e.message
      return new McpProbe(null, code === 'invalid_snapshot' || code === 'snapshot_too_large' ? code : 'engine_error')
    }
  }

  /** A gate for one request to the MCP server `server` in `state` ({status, approved, observed_digest}, an object or JSON text). Never throws. */
  mcpGate(snap, chain, workspace, server, state) {
    if (!this.mcpSupported) return new McpGate(null, UNSUPPORTED_CORE)
    try {
      return new McpGate(new this.native.McpGate(snap._inner, String(workspace), JSON.stringify(chainList(chain)), String(server), text(state)))
    } catch (e) {
      const code = e && e.message
      return new McpGate(null, ['invalid_chain', 'invalid_server', 'invalid_state'].includes(code) ? code : 'engine_error')
    }
  }

  _ask6(op, fields) {
    if (!this.mcpSupported) return { ok: false, error: UNSUPPORTED_CORE }
    try { return parse(this.native.catalogHandle(JSON.stringify({ v: MCP_CONTRACT, op, ...fields }))) } catch { return { ok: false, error: 'engine_error' } }
  }

  /** Canonicalise a probe and digest it: {ok, digest, snapshot, tools, prompts} or {ok: false, error}. */
  mcpSnapshot(instructions, tools, prompts) {
    return this._ask6('mcp_snapshot', { instructions: instructions ?? null, tools: tools ?? [], prompts: prompts ?? [] })
  }

  /** What changed from `old` (null: the first observation) to `next`, by name only: {ok, tools, prompts, instructions_changed} or {ok: false, error}. */
  mcpDiff(old, next) {
    return this._ask6('mcp_diff', { old: old ?? null, new: next })
  }

  /** A gate for one request of `shape` (SHAPES). Never throws: a gate that cannot be built answers fail-closed. */
  toolGate(snap, chain, workspace, shape) {
    if (!this.supported) return new ToolGate(null, UNSUPPORTED_CORE)
    try {
      return new ToolGate(new this.native.ToolGate(snap._inner, String(workspace), JSON.stringify(chainList(chain)), String(shape)))
    } catch (e) {
      const code = e && e.message
      return new ToolGate(null, code === 'invalid_chain' || code === 'invalid_shape' ? code : 'engine_error')
    }
  }

  /** Tests and fixtures only: a gate over fixed verdicts {verdicts: {key: {allowed, ...}}, default?}. */
  toolGateFromVerdicts(shape, verdicts) {
    if (!this.supported) return new ToolGate(null, UNSUPPORTED_CORE)
    try { return new ToolGate(this.native.ToolGate.fromVerdicts(String(shape), text(verdicts))) } catch (e) {
      const code = e && e.message
      return new ToolGate(null, code === 'invalid_verdicts' || code === 'invalid_shape' ? code : 'engine_error')
    }
  }
}

/** The catalog over the native addon (`{loadNative}` replaces the loader, for tests). Throws CatalogUnavailable. */
function loadCatalog({ loadNative: loader } = {}) {
  let n
  try { n = loadNative(loader) } catch (e) { throw new CatalogUnavailable(e) }
  return new Catalog(n)
}

module.exports = {
  loadCatalog, loadNative, Catalog, Snapshot, ToolGate, McpGate, McpProbe, FailureLimiter, CatalogError, CatalogUnavailable,
  CONTRACT_VERSION, WS_CONTRACT, PRJ_CONTRACT, ASSET_CONTRACT, MCP_CONTRACT, A2A_CONTRACT, R1_CONTRACT, UNSUPPORTED_CORE, SHAPES,
}
