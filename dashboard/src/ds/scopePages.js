// View models of the scoped Overview, FinSecOps, Budget and Compliance pages (docs/handoff/c3-ui-scope-b4/apply.md).
// The numbers are the server's: GET /api/scope/summary, /api/budget-scope and /api/compliance-scope sum rows that carry a
// run id (spend through the existing spend code). Nothing is computed or priced here; this file only shapes, orders and
// words them. A part with no per-run record is listed in OVERALL_PARTS with the reason, never given a made-up split.
const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const n = (x) => (fin(x) ? x : 0)
const arr = (x) => (Array.isArray(x) ? x : [])

/** The scope kinds these pages read per run. Anything else (overall, namespace, agent) is the unchanged overall page. */
export const COUNTED = ['run', 'runs', 'session']
export const isCounted = (scope) => !!scope && COUNTED.includes(scope.kind)

/** The shared scope bar takes a view id from ds/scope VIEWS. The four pages offer exactly what the Compression view does
    (run, runs, session, overall); until their own entries are in VIEWS this existing id stands for it. */
export const PAGE_SCOPE_VIEW = 'compression'

/** Runs listed behind a figure; the server caps at 50 and sends the total. */
export const RUNS_LISTED = 50

/** The sentence under a runs table: how many are listed and how many the figures include. */
export function runsNote(shown, total, order = 'the costliest first') {
  const s = n(shown); const t = n(total)
  if (!t) return ''
  return s >= t ? `All ${t} run${t === 1 ? '' : 's'} behind these figures.` : `Showing the ${s} runs (${order}) of ${t}; the figures above include all ${t}.`
}

/** Why a scoped read has no figures: 404 means no run or Session ID of that id is visible to this user. */
export function missText(kind, err, what) {
  const k = kind === 'session' ? 'Session ID' : kind === 'runs' ? 'selected runs' : 'run'
  if (/not found|404/i.test(String(err || ''))) return `No ${k} with this id was found. It may not exist, or you may not have access to it.`
  return `Could not load ${what} for this ${k}: ${err}`
}

const runRow = (r) => ({
  id: r.run_id, to: `/runs/${r.run_id}`, title: r.title || '', client: r.client || '', started: r.started_at || '', subagents: n(r.subagents),
  cost: n(r.cost_usd), approx: !!r.cost_approximate, requests: n(r.requests), misses: n(r.cache_misses), warned: n(r.warned), blocked: n(r.blocked),
  errors: n(r.errors), guard: n(r.guard_events), decisions: n(r.decisions), pii: n(r.pii), secrets: n(r.secrets), packets: n(r.packets),
  saved: n(r.tokens_saved), usdSaved: n(r.usd_saved),
})

/** GET /api/scope/summary -> the tiles and the runs behind them (costliest first, as the server sent them). */
export function summaryView(d) {
  const x = d || {}
  const sp = x.spend || {}; const c = x.cache || {}; const s = x.safety || {}; const g = x.guard || {}; const dec = x.decisions || {}
  const t = x.telemetry || {}; const comp = x.compression || {}
  const runs = arr(x.runs).map(runRow)
  return {
    spend: { cost: n(sp.cost), approx: !!sp.approximate, requests: n(sp.requests), saved: n(sp.cache_savings), unpriced: n(sp.unpriced_requests) },
    cache: { rate: n(c.hit_rate), misses: n(c.misses), missCost: n(c.miss_cost_usd) },
    compression: { tokens: n(comp.tokens_saved), added: n(comp.tokens_added), usd: n(comp.usd_saved), pct: n(comp.pct_of_input), approx: n(comp.approx_requests) > 0 },
    safety: { warned: n(s.warned), blocked: n(s.blocked), errors: n(s.errors) },
    guard: { total: n(g.total), kinds: arr(g.by_kind).map((k) => ({ label: `${k.kind} ${k.action}`, events: n(k.events), usd: n(k.usd), usdLabel: k.usd_label || 'predicted loss or threshold' })) },
    decisions: { total: n(dec.total), outcomes: arr(dec.by_outcome).map((o) => ({ label: o.outcome, count: n(o.decisions) })) },
    findings: { packets: n(t.packets), pii: n(t.pii_detections), secrets: n(t.secret_detections), blocked: n(t.blocked_packets),
      quality: fin(t.avg_quality) ? t.avg_quality : null },
    runs, runCount: fin(x.run_count) ? x.run_count : runs.length, total: fin(x.runs_total) ? x.runs_total : runs.length,
    family: n(x.family_count), sessions: arr(x.sessions), withoutSession: n(x.without_session),
  }
}

/** GET /api/budget-scope -> source bar, slot table, runs and spans. */
export function budgetView(d) {
  const x = d || {}
  const slots = Object.values(x.slots || {}).map((s) => ({ key: `${s.agent_id}/${s.source_type}`, agent: s.agent_id || '(no agent id)', source: s.source_type,
    raw: n(s.raw_tokens), compressed: n(s.compressed_tokens), saved: n(s.savings), calls: n(s.count) }))
    .sort((a, b) => b.compressed - a.compressed || a.key.localeCompare(b.key))
  const runs = arr(x.runs).map((r) => ({ id: r.run_id, to: `/runs/${r.run_id}`, title: r.title || '', client: r.client || '', started: r.started_at || '',
    subagents: n(r.subagents), packets: n(r.packets), raw: n(r.raw), compressed: n(r.compressed) }))
  return {
    totals: { raw: n(x.total_raw), compressed: n(x.total_compressed), saved: n(x.total_savings) },
    sources: arr(x.by_source).map((s) => ({ source_type: s.source_type, tokens: n(s.tokens), pct: n(s.pct) })),
    slots, runs, spans: arr(x.spans), runCount: fin(x.run_count) ? x.run_count : runs.length, total: fin(x.runs_total) ? x.runs_total : runs.length,
  }
}

/** GET /api/compliance-scope -> tiles, proofs and runs. */
export function complianceView(d) {
  const x = d || {}
  const p = x.by_protection || {}
  const runs = arr(x.runs).map((r) => ({ id: r.run_id, to: `/runs/${r.run_id}`, title: r.title || '', client: r.client || '', started: r.started_at || '',
    subagents: n(r.subagents), stored: n(r.stored), restorable: n(r.restorable), restores: n(r.restores), refused: n(r.refused), pii: n(r.pii),
    secrets: n(r.secrets), blocked: n(r.blocked), packets: n(r.packets) }))
  return {
    stored: n(x.stored), protection: { redacted: n(p.redacted), tokenized: n(p.tokenized), legacy: n(p.legacy) }, restorable: n(x.restorable),
    restores: n(x.restores), refused: n(x.restores_refused), vaultKey: x.vault_key !== false,
    findings: { packets: n(x.packets_with_run), pii: n(x.pii_detections), secrets: n(x.secret_detections), blocked: n(x.blocked_packets) },
    proofs: arr(x.proofs), runs, runCount: fin(x.run_count) ? x.run_count : runs.length, total: fin(x.runs_total) ? x.runs_total : runs.length,
  }
}

/** Parts of each page that stay an overall total under a scope, with the reason. The page shows each as "overall total". */
export const OVERALL_PARTS = {
  overview: [
    { id: 'budget', label: 'Budget · this month', reason: 'A monthly budget belongs to a workspace, not to a run.' },
    { id: 'evaluation', label: 'Evaluation and Observability', reason: 'These two tiles are scored over a time window across all runs; they are not split by run here.' },
    { id: 'unattributed', label: 'Unattributed', reason: 'Calls that belong to no run cannot be part of a run, runs or Session ID scope.' },
    { id: 'guard-week', label: 'Guard, this week', reason: 'The weekly warnings and blocks are across all runs; the guard events of this scope are listed on this page.' },
    { id: 'spend-hourly', label: 'Spend by hour, top fixes, trends', reason: 'Windowed series across all runs; this page shows the scope over its whole life instead.' },
  ],
  finsecops: [
    { id: 'health', label: 'Health score', reason: 'A composite of the 30-day overall figures; it is not computed for a scope, so no split is invented.' },
    { id: 'agents-cost', label: 'Top agents by LLM cost', reason: 'Cost is not split by agent for a scope; the runs table shows the cost of each run.' },
    { id: 'pii-type', label: 'PII by type, savings versus quality timeline', reason: 'Overall breakdowns; a scope shows its detection counts per run.' },
    { id: 'saving-mix', label: 'What is saving tokens (technique mix)', reason: 'The overall mix is an illustration, not a record; the stage table on Compression shows what each stage saved.' },
  ],
  budget: [
    { id: 'money', label: 'Monthly money budget and forecast', reason: 'Budgets belong to a workspace or namespace, not to a run. They stay on the overall page and the Overview.' },
    { id: 'limits', label: 'Per-agent limits and context pressure', reason: 'Limits are configured per agent, not per run, and the 24-hour pressure figure is overall.' },
  ],
  compliance: [
    { id: 'verify', label: 'Verify all and Export JSON', reason: 'They act on the newest stored rows overall; verifying never narrows to a run.' },
    { id: 'posture', label: 'Retention, coverage, approvals, evidence pack', reason: 'Policies and evidence are organization-wide, not recorded per run.' },
    { id: 'audit', label: 'Audit trail search', reason: 'Audit rows carry an actor and a resource, not a run: only restores of stored packets trace back to a run, and they are counted above.' },
  ],
}
