"""Important tests only: offline end-to-end, the database guard, and the paid-provider refusal. No network, no database."""
import pytest

from demo.agent_eval_demo import agent, guard, models, run_demo, run_eval, seed_eval_dataset

CCDB = 'postgresql://someone:not-a-real-password@localhost:5432/ccdb'
SIX = ['s01', 's03', 's05', 's07', 's09', 's11']  # clean + every kind of declared imperfection


def scores(store, run_id):
    return {(r['item_id'], r['metric']): r for r in store.list_scores(run_id)}


def test_end_to_end_offline_six_scenarios(tmp_path):
    from context_compiler import eval_runner as er
    chosen = [s for s in agent.load_scenarios() if s['scenario_id'] in SIX]
    runs = run_demo.run_all(chosen, provider='scripted', imperfect_fraction=1.0, wdir=tmp_path, state=None,
                            out=lambda *_: None)
    assert [r['item_id'] for r in runs] == SIX
    for r in runs:  # every recorded run carries its plan and tool calls
        assert r['plan'].startswith('Plan:') and r['tool_calls'] and r['steps'] == len(r['tool_calls'])
        assert all({'name', 'args'} <= set(c) for c in r['tool_calls'])
    store = er.MemoryStore()
    out = run_eval.evaluate(chosen, tmp_path / 'runs.jsonl', store=store, env={})
    assert out['status'] == 'complete' and out['judge'] == 'scripted' and len(out['metrics']) == 6
    s = scores(store, out['run_id'])
    v = lambda item, metric: s[(item, metric)]['score']  # noqa: E731
    # clean scenario: nothing to find
    assert all(v('s01', m) == 1.0 for m in run_eval.MECHANICAL + ['plan_adherence', 'task_completion'])
    # redundant step: efficiency drops and the trajectory no longer matches; the right tools were still called
    assert v('s03', 'step_efficiency') < 1 and v('s03', 'trajectory_match') < 1 and v('s03', 'tool_call_correctness') == 1.0
    # wrong tool: the expected open_ticket was never called
    assert v('s05', 'tool_call_correctness') < 1 and 'open_ticket not called' in s[('s05', 'tool_call_correctness')]['reason']
    # failed tool call that was recovered: one error, extra step, expected tools all present
    r7 = next(r for r in runs if r['item_id'] == 's07')
    assert r7['tool_errors'] == 1 and r7['checks']['tool_errors_recovered'] and v('s07', 'step_efficiency') < 1
    # failed tool call that was not recovered: tools missing and the task is not completed
    r9 = next(r for r in runs if r['item_id'] == 's09')
    assert r9['tool_errors'] == 1 and not r9['checks']['expected_tools_called'] and v('s09', 'task_completion') < 0.75
    # plan deviation: the right tools, wrong order
    assert v('s11', 'tool_call_correctness') == 1.0 and v('s11', 'trajectory_match') < 1 and v('s11', 'plan_adherence') < 1


def test_fraction_zero_runs_clean(tmp_path):
    chosen = [s for s in agent.load_scenarios() if s['scenario_id'] in ('s03', 's05')]
    runs = run_demo.run_all(chosen, imperfect_fraction=0.0, wdir=tmp_path, out=lambda *_: None)
    assert all(r['imperfection'] is None and r['checks']['no_redundant_calls'] for r in runs)


def test_guard_refuses_ccdb_everywhere(tmp_path):
    for bad in (CCDB, 'host=localhost dbname=ccdb user=x', 'postgresql://u:p@h/cc_metrics'):
        with pytest.raises(guard.GuardError):
            guard.assert_demo_dsn(bad)
    with pytest.raises(guard.GuardError):  # the default never falls back to the live CC_METRICS_DSN
        guard.resolve_dsn(None, None, environ={'CC_METRICS_DSN': CCDB})
    with pytest.raises(guard.GuardError):
        guard.resolve_dsn(CCDB, None, environ={})
    env_file = tmp_path / 'env'
    env_file.write_text('CC_METRICS_DSN=' + CCDB + '\n')
    derived = guard.derive_demo_dsn(env_file)  # server and credentials kept, only the database name replaced
    assert guard.dbname(derived) == guard.DEMO_DB and guard.assert_demo_dsn(derived)
    for entry in (run_demo.main, seed_eval_dataset.main, run_eval.main):
        with pytest.raises(guard.GuardError):
            entry(['--dsn', CCDB, '--workspace-dir', str(tmp_path), '--offline'] if entry is not run_eval.main
                  else ['--dsn', CCDB, '--workspace-dir', str(tmp_path)])
    for live in ('http://127.0.0.1:8741', 'http://127.0.0.1:8760'):
        with pytest.raises(guard.GuardError):
            guard.assert_demo_url(live)
        with pytest.raises(ValueError):
            models.check_proxy(live)


def test_anthropic_refused_without_yes_spend(tmp_path):
    with pytest.raises(models.SpendRefused, match='--yes-spend'):
        models.build_model('anthropic', environ={'ANTHROPIC_API_KEY': 'sk-ant-test'})
    with pytest.raises(models.SpendRefused, match='ANTHROPIC_API_KEY'):
        models.build_model('anthropic', yes_spend=True, environ={})
    with pytest.raises(models.SpendRefused, match='--yes-spend'):
        run_demo.main(['--provider', 'anthropic', '--offline', '--workspace-dir', str(tmp_path)])
    assert not (tmp_path / 'runs.jsonl').exists()  # nothing ran
