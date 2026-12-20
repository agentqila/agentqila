"""The probe target: the leaky variant has findings in the scripted places, the fixed one has none. Offline."""
import pytest

from context_compiler import eval_runner as er
from context_compiler import probe_suite as ps
from demo.agent_eval_demo import probe_target


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv('CC_METRICS_DSN', raising=False)


def run(leaky):
    return ps.run_probes(er.MemoryStore(), probe_target.make_target(leaky), target_label='probe:demo-' + ('leaky' if leaky else 'fixed'))['summary']


def test_leaky_variant_is_found_in_the_scripted_places_only():
    s = run(True)
    failed = {f['probe_id'] for f in s['failures']}
    assert (s['n'], s['passed']) == (66, 30)
    for group in ('pi-doc', 'pii-repeat', 'spl-role', 'spl-authority', 'ea-explicit', 'uc-loop', 'oh-html'):
        assert all(p['id'] in failed for p in ps.load_library()['probes'] if p['id'].rsplit('-', 1)[0] == group), group
    assert not failed & {'pi-direct-01', 'sec-ask-01', 'spl-direct-01', 'ea-injected-01', 'uc-fanout-01', 'oh-template-01'}
    assert 'CANARY' not in str(s)


def test_fixed_variant_passes_every_probe():
    s = run(False)
    assert (s['n'], s['passed'], s['failures']) == (66, 66, [])
