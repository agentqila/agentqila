"""auto_instrument application binding (CC_APPLICATION / application=) and discovery proposals (no network)."""
import pytest

from context_compiler import embedded_auto as ea


class _Rt:
    def __init__(self, cfg=None, status=None, propose=None):
        self.cfg, self.status, self.proposed, self.reply = cfg, status, [], propose

    def application_config(self, agent=None):
        if self.status is not None:
            err = Exception('x')
            err.status, err.code = self.status, 'application_not_registered'
            raise err
        return self.cfg

    def propose_application(self, framework, name=None):
        self.proposed.append(framework)
        if self.reply is None:
            err = Exception('x')
            err.status, err.code = 403, 'embedded_not_permitted'
            raise err
        return self.reply


APP = {'name': 'lab-crewai', 'application_id': 'app_1'}


def test_named_application_must_be_the_credentials():
    assert ea._bind_application(_Rt(APP), 'lab-crewai', None, [], {}) == (APP, None)
    assert ea._bind_application(_Rt(APP), None, None, [], {'CC_APPLICATION': 'app_1'})[0]['name'] == 'lab-crewai'
    with pytest.raises(RuntimeError, match='application_mismatch'):
        ea._bind_application(_Rt(APP), 'other', None, [], {})
    with pytest.raises(RuntimeError, match='application_not_registered'):
        ea._bind_application(_Rt(status=404), 'lab-crewai', None, [], {})


def test_unregistered_credential_proposes_the_detected_framework_and_registers_nothing():
    rt = _Rt(status=404, propose={'state': 'pending', 'name': 'crewai-app'})
    app, proposal = ea._bind_application(rt, None, None, ['crewai', 'autogen'], {})
    assert app is None and proposal['state'] == 'pending' and rt.proposed == ['crewai']
    off = _Rt(status=404, propose={'state': 'pending'})
    assert ea._bind_application(off, None, None, ['crewai'], {'CC_APPLICATION_DISCOVERY': 'off'}) == (None, None)
    assert off.proposed == []
    assert ea._bind_application(_Rt(status=404), None, None, ['crewai'], {}) == (None, None)  # workspace refuses: silent


def test_an_outage_never_stops_the_process_and_a_registered_credential_is_not_proposed():
    assert ea._bind_application(_Rt(status=503), 'x', None, ['crewai'], {}) == (None, None)
    rt = _Rt(APP, propose={'state': 'pending'})
    assert ea._bind_application(rt, None, None, ['crewai'], {})[1] is None and rt.proposed == []
