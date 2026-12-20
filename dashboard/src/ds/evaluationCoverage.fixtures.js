// Fixtures of the coverage settings, pipeline status and run jobs bodies (what the E8 routes answer). Shared by the node tests
// and by the screenshot harness mocks; they are data, never imported by the app.
const NAMES = [
  ['coverage_mode', 'choice', 'sample'], ['coverage_sample_rate', 'decimal', '2'], ['min_per_agent', 'int', '1'], ['always_include_failed', 'choice', 'on'],
  ['budget_daily_usd', 'decimal', '1.00'], ['budget_monthly_usd', 'decimal', ''], ['budget_priority', 'choice', 'newest_first'],
  ['no_ceiling_confirmed', 'choice', 'off'], ['no_ceiling_ack_usd', 'decimal', ''], ['coverage_metrics', 'multi', 'answer_relevancy,completeness,plan_adherence'],
  ['metric_overrides', 'overrides', '{}'], ['worker_concurrency', 'int', '2'], ['rate_limit_per_min', 'int', '60'], ['queue_max_age_s', 'int', '900'],
]
export const METRICS = [
  ['faithfulness', 'Faithfulness', ['response', 'retrieval_context'], 6, 'Claims in the answer that the retrieved context supports.'],
  ['groundedness', 'Groundedness', ['response', 'retrieval_context'], 6, 'Same scorer as faithfulness; one pass feeds both.'],
  ['answer_relevancy', 'Answer relevancy', ['input', 'response'], 1, 'Does the answer address the question.'],
  ['completeness', 'Completeness', ['input', 'response'], 2, 'Task completion, and conversation completeness when the run has several turns.'],
  ['context_relevance', 'Context relevance', ['input', 'retrieval_context'], 1, 'Is the retrieved context relevant to the question.'],
  ['hallucination_judged', 'Hallucination (judged)', ['response', 'retrieval_context'], 1, 'Statements the context does not support.'],
  ['plan_adherence', 'Plan adherence', ['plan', 'tool_calls'], 1, 'Did tool execution follow the plan.'],
]

export function coverageView(over = {}, extra = {}) {
  const values = Object.fromEntries(NAMES.map(([n, , d]) => [n, d]))
  Object.assign(values, over)
  const selected = values.coverage_metrics.split(',')
  return {
    workspace_id: 'ws_default',
    items: NAMES.map(([n, kind, d]) => ({ name: n, label: n, env: 'CC_EVAL_' + n.toUpperCase(), kind, options: [], default: d, value: values[n], source: values[n] === d ? 'default' : 'ui', locked: false })),
    values, modes: ['off', 'sample', 'budget', 'all'], priorities: ['newest_first', 'failures_first', 'stratified'], override_modes: ['inherit', 'off', 'sample', 'budget', 'all'],
    metrics: METRICS.map(([id, label, needs, calls, note]) => ({ id, label, needs, calls, note, unit: id, enabled: selected.includes(id), override: 'inherit', effective_coverage: selected.includes(id) ? values.coverage_mode : 'off' })),
    estimate: { headline: 'About $0.42 per day at current traffic.', usd_per_day: 0.42, usd_per_day_capped: 0.42, capped: false, jobs_per_day: 38, lines: [] },
    traffic: { runs_per_day: 190, basis: 'recent runs', runs_sampled: 200 }, errors: [],
    judging: { wanted: 'content', effective: 'content', reasons: [] }, price: { known: true, in_per_mtok: 0.1, out_per_mtok: 0.5, model: 'claude-haiku-5-5' },
    not_running_because: null, max_prompt_tokens: 100000, can_edit: true, ...extra,
  }
}

export const statusHealthy = {
  workspace_id: 'ws_default', coverage_mode: 'sample', judging_effective: 'content', not_running_because: null,
  queue: { depth: 3, claimed: 2, oldest_age_s: 14, max_age_s: 900 },
  time_to_score_s: { p50: 27.4, p95: 71.2, n: 214, target_p50_s: 60 },
  counts_24h: { done: 214, failed: 0, dead: 0, skipped: 31, skipped_budget: 0, skipped_by_state: { skipped_not_measurable: 22, skipped_no_content: 9 } },
  reasons_24h: [{ state: 'skipped_not_measurable', reason: 'not_measurable_no_context', n: 22 }, { state: 'skipped_no_content', reason: 'The client profile does not store content, so there is nothing to judge.', n: 9 }],
  spend: { today_usd: 0.1832, month_usd: 3.41, daily_cap_usd: 1.0, monthly_cap_usd: 20, day: '2026-11-19', day_basis: 'UTC' },
  workers: { running: true, paused: false, concurrency: 2, rate_limit_per_min: 60, outages_in_a_row: 0 }, pause_reason: null, retryable: 0,
}
export const statusOutage = {
  ...statusHealthy, queue: { depth: 41, claimed: 0, oldest_age_s: 312, max_age_s: 900 }, time_to_score_s: { p50: 31.0, p95: 220.5, n: 96, target_p50_s: 60 },
  counts_24h: { done: 96, failed: 4, dead: 2, skipped: 12, skipped_budget: 0, skipped_by_state: { skipped_not_measurable: 12 } },
  workers: { running: true, paused: true, concurrency: 2, rate_limit_per_min: 60, outages_in_a_row: 6 },
  pause_reason: 'Judge outage: http_503 (6 in a row). Workers resume after 240 s; nothing is lost.', retryable: 6,
}
export const statusBacklog = {
  ...statusHealthy, coverage_mode: 'all', queue: { depth: 1380, claimed: 2, oldest_age_s: 1260, max_age_s: 900 }, time_to_score_s: { p50: 412.0, p95: 1180.0, n: 640, target_p50_s: 60 },
  counts_24h: { done: 640, failed: 0, dead: 0, skipped: 905, skipped_budget: 310, skipped_by_state: { skipped_backpressure: 595, skipped_budget: 310 } },
  reasons_24h: [{ state: 'skipped_backpressure', reason: 'Waited longer than 900 s with a lower priority than newer work, so it was skipped to catch up.', n: 595 },
    { state: 'skipped_budget', reason: 'The daily spend ceiling of $5.00 would be passed by this job (reserved $0.0112).', n: 310 }],
  spend: { today_usd: 4.97, month_usd: 61.2, daily_cap_usd: 5.0, monthly_cap_usd: null, day: '2026-11-19', day_basis: 'UTC' },
}
export const statusOff = {
  ...statusHealthy, coverage_mode: 'sample', judging_effective: 'metadata', not_running_because: 'Evaluation judging is metadata: content is not stored or judged.',
  queue: { depth: 0, claimed: 0, oldest_age_s: null, max_age_s: 900 }, time_to_score_s: { p50: null, p95: null, n: 0, target_p50_s: 60 },
  counts_24h: { done: 0, failed: 0, dead: 0, skipped: 0, skipped_budget: 0, skipped_by_state: {} }, reasons_24h: [], workers: { running: true, paused: false, concurrency: 2, rate_limit_per_min: 60 },
}

const base = {
  run_id: 'run_8f2a', coverage_mode: 'all',
  units: { faithfulness: 'faithfulness', groundedness: 'faithfulness', answer_relevancy: 'answer_relevancy', completeness: 'completeness', context_relevance: 'context_relevance', hallucination_judged: 'hallucination_judged', plan_adherence: 'plan_adherence' },
}
export const runJobs = {
  ...base, selected: ['answer_relevancy', 'faithfulness', 'completeness', 'plan_adherence', 'context_relevance'],
  jobs: [
    { metric: 'answer_relevancy', state: 'done', reason: '', attempts: 1, priority: 1, cost_usd: 0.0003 },
    { metric: 'faithfulness', state: 'queued', reason: '', attempts: 0, priority: 1, cost_usd: 0 },
    { metric: 'completeness', state: 'queued', reason: 'http_503', attempts: 2, priority: 1, cost_usd: 0 },
    { metric: 'plan_adherence', state: 'skipped_not_measurable', reason: 'not_measurable_no_plan', attempts: 1, priority: 1, cost_usd: 0 },
    { metric: 'context_relevance', state: 'skipped_too_large', reason: 'too_large: about 213333 prompt tokens is above the 100000 limit, so it is not billed at the long-prompt price.', attempts: 1, priority: 1, cost_usd: 0 },
  ],
  scores: [{ metric: 'answer_relevancy', score: 0.75, unscored_code: null, reason: 'fine' }],
}
export const runJobsSealed = {
  ...base, selected: ['answer_relevancy', 'faithfulness'],
  jobs: [
    { metric: 'answer_relevancy', state: 'skipped_sealed', reason: 'Sealed privacy mode never sends content to a judge.', attempts: 1, priority: 1, cost_usd: 0 },
    { metric: 'faithfulness', state: 'skipped_sealed', reason: 'Sealed privacy mode never sends content to a judge.', attempts: 1, priority: 1, cost_usd: 0 },
  ],
  scores: [],
}
