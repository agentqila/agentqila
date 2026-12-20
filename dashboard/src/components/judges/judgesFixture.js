// A GET /api/judges/schema answer for tests (the shape of judge_api.get_schema: Rust's schema plus kill switch, can_write, workspace, mode).
export const SCHEMA = {
  scales: ['binary', 'ordinal_1_5'], scope_kinds: ['system', 'org', 'department', 'workspace', 'application', 'agent'], creatable_scope_kinds: ['workspace', 'application', 'agent'], triggers: ['run_completed'],
  evidence: ['input', 'response', 'retrieval_context', 'plan', 'tool_calls'], providers: ['anthropic', 'default', 'openai', 'stub'],
  filter_fields: ['workspaces', 'applications', 'agents', 'models', 'tags'], execution_states: ['queued', 'claimed', 'done', 'failed', 'dead', 'skipped', 'unscored'],
  target_kinds: ['judge', 'collection'], member_kinds: ['judge', 'metric'], free_metrics: ['json_correctness', 'step_efficiency', 'trajectory_match'],
  limits: { default_rule_cap_usd: 2, max_sample_pct: 100, sampling_ceiling_pct: 25, max_prompt_chars: 8000, max_labels: 8 },
  kill_switch: false, can_write: true, judging_mode: 'content', workspace_cap_usd: 5, workspace: 'ws_default',
}

export const JUDGE = { judge_id: 'j_1', slug: 'helpful', name: 'Helpful', description: '', scope_kind: 'workspace', scope_id: 'ws_default', owner: 'ana', status: 'active', latest_version: 2, rev: 3, versions: [{ version: 2, state: 'published' }] }
export const SYSTEM_JUDGE = { ...JUDGE, judge_id: 'sys:faithfulness', slug: 'faithfulness', name: 'Faithfulness', scope_kind: 'system', scope_id: '', owner: '', latest_version: 1, versions: [{ version: 1, state: 'published' }] }
export const RULE = { rule_id: 'r_1', name: 'Support sample', scope_kind: 'workspace', enabled: true, status: 'paused: cap', trigger: 'run_completed', sample_pct: 5, filters: { agents: ['support-bot'], tags: ['prod'] }, target_kind: 'judge', target_id: 'j_1', target_version: 2, daily_cap_usd: 2, today_spend_usd: 2, priority: 0, rev: 4, state: { paused_reason: 'cap' } }
export const COLLECTION = { collection_id: 'c_1', slug: 'release', name: 'Release gate', description: '', scope_kind: 'workspace', owner: 'ana', latest_version: 1, status: 'active', latest: { version: 1, state: 'published', members: [{ kind: 'judge', id: 'j_1', version: 2, pass_bar: 0.7, weight: 1 }] } }
export const EXECUTION = { execution_id: 7, run_id: 'run-9', judge_id: 'j_1', judge_version: 2, rule_id: 'r_1', trigger: 'rule', state: 'failed', skip_code: '', error_code: 'timeout', attempts: 3, tokens_in: 120, tokens_out: 12, cost_usd: 0.0021, latency_ms: 900, agent: 'support-bot', created_at: '2026-11-21T10:00:00' }
export const SPEND = { day: '2026-11-21', rules: [{ rule_id: 'r_1', name: 'Support sample', spent_usd: 2, reserved_usd: 0, cap_usd: 2, paused_reason: 'cap', enabled: true }], workspace: { spent_usd: 2, cap_usd: 5 }, kill_switch: false, queue_depth: 4, error_rate: 0.25, cap_events: [{ rule_id: 'r_1', code: 'rule_cap', spent_usd: 2, cap_usd: 2, at: '2026-11-21T09:00:00+00:00' }] }
