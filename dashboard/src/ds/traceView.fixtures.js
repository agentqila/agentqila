// A trace-view body as the server's /api/runs/{id}/trace-view answers it, and its three withheld variants.
const VISIBLE = { text: true, code: 'visible', message: '' }
const span = (id, kind, category, name, time, dur, tin, tout, cost, scores = []) => ({
  id, kind, category, name, turn_seq: 1, agent: 'main', time, duration_ms: dur, status: 'ok', input_tokens: tin, output_tokens: tout, cost_usd: cost, child_run_id: null, scores })

export const traceBody = (visibility = VISIBLE) => ({
  run_id: '11111111-1111-4111-8111-111111111111', truncated: false, visibility,
  turns: [{ turn_seq: 1, title: visibility.text ? 'refund question' : '', requests: 2, cost_usd: 0.03 }],
  spans: [
    span('r1', 'request', 'model', 'claude-sonnet', '2026-11-19T10:00:00+00:00', 900, 150, 20, 0.01),
    span('s1', 'tool', 'retrieval', 'kb_search', '2026-11-19T10:00:01+00:00', 300, 5, 400, null, ['faithfulness', 'plan_adherence']),
    span('s2', 'tool', 'tool', 'Bash', '2026-11-19T10:00:01.500+00:00', 200, 0, 0, null, ['plan_adherence']),
    span('r2', 'request', 'model', 'claude-sonnet', '2026-11-19T10:00:02+00:00', 1200, 500, 80, 0.02, ['faithfulness']),
  ],
  scores: [
    { metric: 'faithfulness', score: 2, unscored: false, unscored_code: null, reason: visibility.text ? 'the answer claims a refund policy the context never states' : null, has_reason: true,
      judge_model: 'judge-m', rubric_id: 'faith', rubric_version: '3', cost_usd: 0.001, span_ids: ['r2', 's1'],
      evidence: [{ key: 'response', span_ids: ['r2'], found: true }, { key: 'retrieval_context', span_ids: ['s1'], found: true }] },
    { metric: 'plan_adherence', score: null, unscored: true, unscored_code: 'not_measurable_no_plan', reason: null, has_reason: false,
      judge_model: 'judge-m', rubric_id: 'plan', rubric_version: '1', cost_usd: 0, span_ids: ['s1', 's2'],
      evidence: [{ key: 'plan', span_ids: [], found: false }, { key: 'tool_calls', span_ids: ['s1', 's2'], found: true }] },
  ],
})

export const withheld = {
  role: { text: false, code: 'role', message: 'Your role cannot see stored text.' },
  storage: { text: false, code: 'storage_off', message: 'Text was not kept: content storage is off by default.' },
  sealed: { text: false, code: 'sealed', message: 'Sealed scope: structure and metrics only; no text is kept.' },
}
