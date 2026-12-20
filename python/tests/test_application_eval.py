"""Saved multi-select policies execute through the real Rust-backed runner."""
import pytest
from context_compiler import application_eval as ae, eval_runner as er, eval_datasets as ed, eval_judge as ej


def execute(metrics, *, judge=None, item=None, output=None):
    item = item or {'item_id': 'one', 'input': 'Find Paris', 'context': ['Paris is in France.'],
                    'expected_tools': [{'name': 'search', 'args': {'q': 'Paris'}}]}
    output = output or {'output': 'Paris is in France.', 'context': ['Paris is in France.'],
                        'tool_calls': [{'name': 'search', 'args': {'q': 'Paris'}}]}
    ds = ed.from_items('app-test', [item])
    cfg = er.EvalConfig(dataset=ds, target=lambda item: output, metrics=list(metrics), application_metrics=metrics,
                        thresholds={key: value['threshold'] for key, value in metrics.items()}, judge=judge, env={})
    store = er.MemoryStore()
    run_id = er.start_run(store, cfg)
    er.run(store, run_id, cfg)
    return {row['metric']: row for row in store.list_scores(run_id)}


def test_multiselect_preserves_selected_names_and_independent_thresholds():
    rows = execute({'groundedness': {'threshold': .9}, 'faithfulness': {'threshold': 1},
                    'tool_correctness': {'threshold': .8}, 'mcp_schema_validity': {'threshold': 1}}, judge=ej.StubRubricJudge())
    assert set(rows) == {'groundedness', 'faithfulness', 'tool_correctness', 'mcp_schema_validity'}
    assert rows['groundedness']['score'] == rows['faithfulness']['score'] == 1
    assert rows['tool_correctness']['pass'] is True
    assert rows['mcp_schema_validity']['score'] is None
    assert rows['mcp_schema_validity']['unscored_code'] == 'adapter_unavailable'


def test_missing_judge_does_not_block_mechanical_metrics():
    rows = execute({'faithfulness': {'threshold': .8}, 'tool_call_accuracy': {'threshold': .8}})
    assert rows['faithfulness']['unscored_code'] == 'judge_not_configured'
    assert rows['tool_call_accuracy']['score'] == 1


def test_recorded_empty_tool_calls_fail_instead_of_becoming_missing_evidence():
    output = er._normalise_reply({'output': 'Done', 'tool_calls': []})
    rows = execute({'tool_correctness': {'threshold': .8}}, output=output)
    assert rows['tool_correctness']['score'] == 0
    assert rows['tool_correctness']['pass'] is False


def test_selected_threshold_controls_pass_verdict():
    rows = execute({'answer_relevancy': {'threshold': .8}}, judge=ej.StubRubricJudge())
    assert rows['answer_relevancy']['score'] == .5
    assert rows['answer_relevancy']['pass'] is False


def test_readback_report_uses_saved_thresholds():
    ds = ed.from_items('report-test', [{'item_id': 'one', 'input': 'Paris?'}])
    metrics = {'answer_relevancy': {'threshold': .8}}
    cfg = er.EvalConfig(dataset=ds, target=lambda item: {'output': 'Paris'}, judge=ej.StubRubricJudge(),
        metrics=list(metrics), application_metrics=metrics, thresholds={'answer_relevancy': .8}, env={},
        target_config={'application_evaluation': {'effective_config': {'evaluation': {'metrics': metrics}}}})
    store = er.MemoryStore()
    run_id = er.start_run(store, cfg)
    er.run(store, run_id, cfg)
    assert er.report(store, run_id)['aggregates'][0]['pass_rate'] == 0


def test_mcp_requires_real_interaction_evidence_before_judging():
    rows = execute({'mcp_use': {'threshold': .8}}, judge=ej.StubRubricJudge())
    assert rows['mcp_use']['unscored_code'] == 'missing_required_evidence'
    class Judge(ej.StubRubricJudge):
        def score(self, rubric, **kwargs):
            assert 'tools/call' in kwargs['input'] and rubric.id == 'mcp_use'
            return ej.JudgeReply('{"score": 5, "reason": "fixture"}', rubric.id, 1)
    rows = execute({'mcp_use': {'threshold': .8}}, judge=Judge(), item={
        'item_id': 'one', 'input': 'Find Paris', 'metadata': {'mcp_servers': [{'name': 'maps'}],
        'mcp_interactions': [{'method': 'tools/call', 'name': 'search', 'result': 'Paris'}]}})
    assert rows['mcp_use']['score'] == 1 and rows['mcp_use']['rubric_version'] == 1


def test_live_judge_requires_explicit_workspace_permission():
    judge, code = ae.configured_judge({'enabled': True, 'judge_content': True}, workspace_opt_in=False,
                                     privacy_mode='standard', client_limits={'store_content': True}, env={})
    assert judge is None and code == 'judge_content_off'
    judge, code = ae.configured_judge({'judge_content': True}, workspace_opt_in=True,
                                     privacy_mode='sealed', client_limits={'store_content': True}, env={})
    assert judge is None and code == 'judge_refused_sealed'


def test_missing_reference_is_not_a_passing_score():
    rows = execute({'factual_correctness': {'threshold': .8}}, judge=ej.StubRubricJudge())
    assert rows['factual_correctness']['unscored_code'] == 'not_applicable_no_reference'


def test_sdk_submits_evidence_to_identity_bound_endpoint():
    import json
    from context_compiler.embedded_control import ControlClient
    seen = []
    def transport(method, url, headers, body):
        seen.append((method, url, json.loads(body)))
        return 200, {}, b'{"status":"disabled","scored":0,"unscored":0}'
    client = ControlClient('http://localhost:8741', transport)
    payload = {'run_id': 'one', 'items': [], 'outputs': {}}
    assert client.evaluate_application('test', payload)['status'] == 'disabled'
    assert seen == [('POST', 'http://localhost:8741/api/runtime/application/evaluate', payload)]
