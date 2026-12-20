// Compile-only check of rules.d.ts (npm run typecheck).
import { RuleEngine, RulesError, type Rule, type RequestOutcome, type Validation, type NotifyMessage } from '../rules'

const rule: Rule = { id: 'x', on: 'before_request', when: { all: [{ metric: 'session.cost_usd', op: '>', value: 1 }] }, then: [{ action: 'warn' }] }
const engine = new RuleEngine([rule], { maxTracked: 100 })
const out: RequestOutcome = engine.beforeRequest({ run_id: 'r' }, { model: 'm', messages: [] })
const first: string | undefined = out.firings[0]?.rule_id
const v: Validation = RuleEngine.validate([rule])
const err: RulesError | null = null
const note: NotifyMessage = RuleEngine.notifyMessage({ rule_id: 'x', format: 'slack' })
void first; void v; void err; void note

import { RuleHost, GuardBlocked, guardFetch, wrapAnthropic, type HostRecord } from '../rules'
const host = new RuleHost({ rules: [rule], onWarn: (m: string) => void m, onRecord: (r: HostRecord) => { if (r.type === 'notify') void r.outcome }, throttle: 'advisory' })
const guarded: typeof fetch = guardFetch(host, { runId: 'r' })
host.before({ run_id: 'r' }, { model: 'm', messages: [] }).then((g) => { const id: string | null = g.requestId; void id }).catch((e) => { if (e instanceof GuardBlocked) void e.outcome })
const wasmLike = RuleEngine.fromRaw({}, { notifyMessage: (j: string) => j, create: () => ({}) })
const client = wrapAnthropic({ messages: { create: async (p: { model: string }) => p } }, new RuleHost({ engine: wasmLike }), { runId: 'r' })
const calls = engine.afterResponse({ run_id: 'r', usage: {}, content: [] }).tool_calls
void guarded; void client; void calls
const open: boolean = engine.notifyTake('x', 'ops', '', 1); engine.notifyFailed('x', 'ops', '', 1); void open

import { loadCatalog, CatalogError, type ToolFilter, type FilterAnswer, type TokenCheck } from '../catalog'
const cat = loadCatalog()
cat.snapshot('shared', [{ id: 'org_default', name: 'Acme' }], 1, { registry: [], unregistered: 'withhold' }).then((snap) => {
  const f: ToolFilter = cat.toolFilter(snap, [], 'ws_fin', ['x'])
  const gate = cat.toolGate(snap, { sub: 'ana', role: 'user' }, 'ws_fin', 'anthropic_messages')
  const fr: FilterAnswer = gate.filterRequest({ tools: [] })
  const body: string | null = gate.reply('{}').body
  const n: number = gate.finish().replaced
  void f; void fr; void body; void n
}).catch((e) => { if (e instanceof CatalogError) void e.code })
const tc: TokenCheck = cat.tokenCheck('t', null, 1)
const blocked: boolean = cat.failureLimiter({ perMinute: 20 }).blocked('a', 1)
void tc; void blocked

import { loadHandoff, HandoffRefused, type Decision, type PolicyRef } from '../handoff'
const ho = loadHandoff().ephemeral('p', { deployment: 'local', roles: { analyst: ['finance'] } })
const pkg: string = ho.seal('a', ['b'], [{ id: 'i1', source_type: 'tool', source_name: 'crm', content: 'x' }], { ttlS: 60 })
const dec: Decision = ho.importPackage(pkg, 'b')
const verdict: 'allow' | 'redact' | 'block' = dec.verdict
const pol: PolicyRef = ho.policy
try { ho.seal('a', [], []) } catch (e) { if (e instanceof HandoffRefused) void e.code }
void verdict; void pol

import { loadTelemetry, type Classification, type Dropped } from '../telemetry'
const tel = loadTelemetry({ facts: { components: [], actions: [] } })
const eg = tel.exportGuard('info', new Uint8Array(32))
const attrs: Record<string, unknown> = eg.filter('span', { 'cc.client': 'claude_code' })
const dropped: Dropped[] = eg.takeDropped()
const cls: Classification = tel.classify({ messages: [] })
const entry: string | null = tel.allowEntry('Bash', 'ls')
const gap: number | null = tel.decisionTracker().lookup('c', 1)[0]
void attrs; void dropped; void cls; void entry; void gap

import { BudgetBook, budgetPeriodOf, budgetStatusOf, budgetForecastOf, budgetRefusalMessage, budgetUsdToMicros, type BudgetVerdict, type BudgetStatus } from '../rules'
const book = new BudgetBook()
const loaded = book.load({ fail: 'closed', budgets: [{ workspace: 'ws', limit_usd: '10.00', enforce: 'block' }] })
if (loaded.ok) { const c: number = loaded.count; void c } else { const code: 'invalid' | 'engine_error' = loaded.error; void code }
const bverdict: BudgetVerdict = book.check('ws', 1)
const bst: BudgetStatus = book.status('ws', 1)
const fc: number | null = budgetForecastOf(1, 1) ?? bst.forecast_micros
const charged = book.charge('ws', 'm', { input_tokens: 1 }, 1)
book.setShared({ periods: [budgetPeriodOf(1).key], totals: book.takeDeltas() }, 1)
const msg: string = budgetRefusalMessage(bverdict, 'Finance')
void budgetStatusOf(null, 0, 1, 'open', false); void budgetUsdToMicros('1.00'); void fc; void charged; void msg

import { Runtime as EmbeddedRuntime, RefusedError, CoreRuntime, loadEmbedded, okId, type GovernedCall, type RuntimeStatus, type ToolVerdict } from '../embedded'
import {
  Binding, newRunId, conversationFor, toolKey, refusalFor, checkTool, refuse, ensureGoverned, wrapClient, checkRequires,
  localPassthrough, toolHooksEnabled, wrapModelsEnabled, REFUSAL_TEXT, SUPPORTED, type ToolCheck, type BindingFields,
} from '../embedded-frameworks'
import { governAgent, governedModelProvider, agentAsTool, ccRunner, refusalOf as agentsRefusalOf, REQUIRES as AGENTS_REQUIRES, type GovernAgentOptions } from '../embedded-openai-agents'
import { Relay, BIND_HOST, MAX_IN_FLIGHT, type RelayOptions } from '../embedded-relay'
import { governOptions, governedQuery, GovernedOptions, usageTokens, REQUIRES as CLAUDE_AGENT_REQUIRES, type GovernOptionsOptions } from '../embedded-claude-agent'
import { governChatModel, governedMiddleware, governTools, refusalOf, REQUIRES as LANGCHAIN_REQUIRES, type GovernanceOptions } from '../embedded-langchain'
import { governedAnthropic, governedOpenAI, governedModel, governTools as aiGovernTools, REQUIRES as AI_SDK_REQUIRES, type ModelBinding } from '../embedded-ai-sdk'
async function embeddedTypes(): Promise<void> {
  const rt: EmbeddedRuntime | null = await EmbeddedRuntime.fromEnv()
  if (rt === null) return
  const mb: ModelBinding = { userToken: null, thread: 't', run: 'r1', contextKey: null }
  const aiModel: any = await governedModel(rt, (await governedAnthropic(rt, { apiKey: 'k' }))('m'), mb)
  const aiTools: { t: { execute(): void } } = aiGovernTools(rt, { t: { execute() {} } }, mb)
  void aiModel; void aiTools; void governedOpenAI; void AI_SDK_REQUIRES
  const caOpts: GovernOptionsOptions = { userToken: null, onToolRefused: 'raise' }
  const go: GovernedOptions = await governOptions(rt, { cwd: '.' }, caOpts)
  const turn: string = go.beginTurn()
  const lastStatus: number | null = go.relay.lastRefusalStatus
  void turn; void lastStatus; void governedQuery(rt, { prompt: 'x', options: go }); void usageTokens({}); void CLAUDE_AGENT_REQUIRES
  const client = rt.wrap({ messages: { create: async (p: { model: string }) => p } })
  const out: Promise<{ model: string }> = rt.actingAs({ userToken: null, project: 'prj_x' }, () => client.messages.create({ model: 'm' }))
  const run = rt.governed(async (n: number) => n + 1, { project: 'prj_x' })
  const n: number = await run(1)
  try {
    const call: GovernedCall = await rt.begin('/v1/messages', { 'content-type': 'application/json' }, '{}', { target: 'https://api.anthropic.com' })
    const frames = call.event('{}', 'message_start')
    const closed = call.close('forwarded', { partial: true })
    void frames; void closed.decision_summary
  } catch (e) {
    if (e instanceof RefusedError) { const code: string = e.code; const status: number = e.status; void code; void status; void e.body }
  }
  const bound = rt.wrap(client, { requireActing: true })
  const scoped: Promise<{ model: string }> = rt.actingAs({ userToken: 'ccut_x', run: 'run_1', conversation: 'conv_1' }, () => bound.messages.create({ model: 'm' }))
  const verdict: ToolVerdict = await rt.toolCall('search_docs', { server: null })
  const governedFetch: typeof fetch = rt.fetch('anthropic', { requireActing: true })
  void scoped; void verdict.allowed; void verdict.code; void governedFetch; void okId('x')
  const conv: string = await rt.conversationId('langgraph', 't-1')
  const binding = new Binding({ userToken: null, thread: 't-1', contextSource: (ctx: { cc?: BindingFields }) => ctx.cc ?? null })
  const inScope: number = await binding.resolve({ cc: { project: 'prj_x' } }).scope(rt, 'langgraph', newRunId(), async () => 1)
  const check: ToolCheck = await checkTool(rt, toolKey('read', 'files'), { requireActing: binding.requiresPerson })
  const text: string = check.text ?? refusalFor(check.code) + REFUSAL_TEXT
  const versions: Record<string, string | null> = checkRequires('ai-sdk', ['ai:wrapLanguageModel', ['label', () => true], { label: 'l', check: () => 1 }], { ai: {} })
  const same = ensureGoverned(rt, wrapClient(rt, client, { requireActing: true }))
  const local: { a: number } = localPassthrough({ a: 1 }, 'x')
  const off: boolean = toolHooksEnabled() && wrapModelsEnabled() && SUPPORTED['ai-sdk'].ai.latest !== null
  const c2: Promise<string> = conversationFor(rt, 'x', 'y')
  void conv; void inScope; void text; void versions; void same; void local; void off; void c2; void refuse(null, 'model_ungoverned')
  const gopts: GovernanceOptions = { userToken: null, contextKey: 'cc', onToolRefused: 'raise' }
  const gm: { a: number } = governChatModel(rt, { a: 1 }, { requireActing: true })
  const gt: { name: string }[] = governTools(rt, [{ name: 't' }], gopts)
  const wrapped: RefusedError | null = refusalOf(new Error('x'))
  const aopts: GovernAgentOptions = { onToolRefused: 'result' }
  const ga: { a: number } = governAgent(rt, { a: 1 }, aopts)
  const prov = governedModelProvider(null)
  const rr: Promise<unknown> = ccRunner.run(rt, ga, 'hi', { userToken: null, runConfig: { tracingDisabled: true }, context: { cc: {} } })
  void agentAsTool; void ccRunner.runStreamed; void prov.getModel('gpt-4o'); void rr; void agentsRefusalOf(null); void AGENTS_REQUIRES.length
  void governedMiddleware(null, gopts); void gm; void gt; void wrapped; void LANGCHAIN_REQUIRES.length
  const relay: Relay = await Relay.start(rt, binding, 'https://api.anthropic.com', { logger: (l: string) => void l } as RelayOptions)
  const rurl: string = relay.url
  const rtok: number = relay.governedTokens + relay.refusals + relay.tokensFor('s') + relay.port + MAX_IN_FLIGHT
  const lr: string | null = relay.lastRefusal
  relay.bind({ run: newRunId() })
  const bh: '127.0.0.1' = BIND_HOST
  await relay.close()
  void rurl; void rtok; void lr; void bh
  await rt.connect("researcher")
  const st: RuntimeStatus = rt.status()
  const urls: string[] | null = await rt.proxyUrls()
  const ok: boolean = loadEmbedded().supported
  const core: CoreRuntime | null = null
  void out; void n; void st.queues.usage; void urls; void ok; void core
  await rt.close()
}
void embeddedTypes
