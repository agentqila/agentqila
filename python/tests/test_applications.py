"""Application onboarding validation and configuration boundaries."""
import pytest
from context_compiler import application_store as store
from context_compiler.workspace_store import WorkspaceWriteError


@pytest.mark.parametrize('value', [None, [], {'secret': 'x'}, {'evaluation': {'judge_key': 'x'}},
    {'evaluation': {'sample_rate': 2}}, {'evaluation': {'budget_usd': -1}},
    {'evaluation': {'enabled': 'yes'}}, {'evaluation': {'metrics': {'x': {'threshold': True}}}}])
def test_invalid_configuration(value):
    with pytest.raises(WorkspaceWriteError):
        store.configuration(value)


def test_agent_limits_narrow_and_required_metrics_survive(monkeypatch):
    from context_compiler import department_store
    monkeypatch.setattr(department_store, "workspace_policy", lambda c, w: {"policy": {"schema_version": 1}, "policy_version": 0})
    monkeypatch.setattr(store, "defaults", lambda c, w: {"version": 0, "config": {}})
    application = ('app_a', 'ws_a', 'sp_a', 'Support', 'production', 'codex', 'active', 7,
        {'evaluation': {'enabled': False, 'sample_rate': .1, 'budget_usd': 2,
                        'metrics': {'faithfulness': {'threshold': .9}}}},
        {'researcher': {'evaluation': {'enabled': True, 'sample_rate': 1, 'budget_usd': 20,
                                      'metrics': {'relevancy': {'threshold': .8}}}}})
    class Conn:
        def execute(self, *args):
            return self
        def fetchone(self):
            return application
    out = store.resolve(Conn(), 'ws_a', 'sp_a', 'researcher')
    ev = out['effective_config']['evaluation']
    assert ev['enabled'] is False and ev['sample_rate'] == .1 and ev['budget_usd'] == 2
    assert set(ev['metrics']) == {'faithfulness', 'relevancy'}
    with pytest.raises(WorkspaceWriteError):
        store.resolve(Conn(), 'ws_other', 'sp_a')
    with pytest.raises(WorkspaceWriteError):
        store.resolve(Conn(), 'ws_a', 'sp_a', 'unregistered')


def test_configuration_does_not_share_mutable_state():
    value = {'evaluation': {'metrics': {'faithfulness': {'threshold': .8}}}}
    out = store.configuration(value)
    out['evaluation']['metrics']['faithfulness']['threshold'] = .1
    assert value['evaluation']['metrics']['faithfulness']['threshold'] == .8


def test_catalog_selections_round_trip_through_application_and_agent_config():
    from context_compiler.evaluation_catalog import metric_catalog
    catalog = metric_catalog()
    ids = [metric['id'] for metric in catalog]
    assert len(ids) == len(set(ids))
    assert {'groundedness', 'faithfulness', 'tool_call_accuracy', 'mcp_use', 'mcp_task_completion'} <= set(ids)
    selection = {'evaluation': {'metrics': {metric['id']: {'threshold': metric['default_threshold']} for metric in catalog}}}
    assert store.configuration(selection) == selection
    assert store.agent_configuration({'researcher': selection})['researcher'] == selection
    assert all(metric['requires'] and metric['status'] in ('available', 'adapter_unavailable') and metric['missing_evidence'] == 'not_evaluated' for metric in catalog)
    catalog[0]['requires'].clear()
    assert metric_catalog()[0]['requires']


def test_workspace_defaults_cannot_be_weakened():
    base = {'evaluation': {'sample_rate': .1, 'budget_usd': 2, 'metrics': {'faithfulness': {'threshold': .9}}}}
    child = {'evaluation': {'sample_rate': 1, 'budget_usd': 20, 'metrics': {'faithfulness': {'threshold': .2}}}}
    assert store.inherit(base, child) == base


def test_evaluation_switch_off_preserves_metrics_and_cannot_be_overridden():
    metrics = {'faithfulness': {'threshold': .9}}
    workspace = {'evaluation': {'enabled': True, 'metrics': metrics}}
    application = store.inherit(workspace, {'evaluation': {'enabled': False}})
    agent = store.inherit(application, {'evaluation': {'enabled': True}})
    assert agent['evaluation'] == {'enabled': False, 'metrics': metrics}
    assert store.inherit(workspace, {})['evaluation']['enabled'] is True
    assert store.inherit(workspace, {'evaluation': {'enabled': True}})['evaluation']['enabled'] is True


def test_workload_refresh_obtains_new_proof_and_never_echoes_provider_errors(monkeypatch):
    from context_compiler import embedded_control as ctl
    monkeypatch.setattr(ctl, 'token_id', lambda value: 'valid' if value else None)
    proofs = iter(['first-proof', 'rotated-proof'])
    credential = ctl.WorkloadCredential('ws_a', lambda: next(proofs))
    class Client:
        def __init__(self):
            self.forms = []
        def workload_credentials(self, fields):
            self.forms.append(fields)
            return {'access_token': 'valid-response', 'expires_in': 900}
    client = Client()
    credential.current(client, 0)
    credential.current(client, 100)
    assert len(client.forms) == 1
    credential.current(client, 700)
    assert [form['subject_token'] for form in client.forms] == ['first-proof', 'rotated-proof']
    assert all(form['workspace'] == 'ws_a' for form in client.forms)
    assert 'proof' not in repr(credential)
    def broken():
        raise RuntimeError('private provider details')
    bad = ctl.WorkloadCredential('ws_a', broken)
    with pytest.raises(ctl.ControlError) as error:
        bad.current(client, 0)
    assert 'private' not in str(error.value)
