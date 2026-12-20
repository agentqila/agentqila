"""agent_enrol: autowire's per-agent enrolment (connect, or a pending proposal; never an exception into the host app)."""
import pytest

from context_compiler import agent_enrol as ae
from context_compiler.embedded_control import ControlError


class FakeRt:
    def __init__(self, registered=(), propose=None, outage=False):
        self.registered, self.reply, self.outage = set(registered), propose, outage
        self.connects, self.proposals = [], []

    def connect(self, agent=None):
        self.connects.append(agent)
        if self.outage:
            raise ControlError('unreachable', 0)
        if agent not in self.registered:
            raise ControlError('agent_not_registered', 403)
        return {'version': 1}

    def propose_agent(self, agent, framework=None, *, auto=False):
        self.proposals.append((agent, framework, auto))
        if self.reply == 'refuse':
            raise ControlError('embedded_not_permitted', 403)
        if self.reply == 'auto':  # the workspace allows it: the server registered the id
            self.registered.add(agent)
            return {'state': 'registered', 'agent': agent, 'auto': True}
        return {'state': self.reply or 'pending', 'agent': agent}


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make(rt, mode='propose', clock=None):
    return ae.Enrolment(rt, mode, clock=clock or Clock())


def test_a_registered_agent_connects_once():
    rt = FakeRt(registered=['researcher'])
    e = make(rt)
    assert e.enrol('researcher', 'crewai') == 'connected'
    assert e.enrol('researcher', 'crewai') == 'connected'
    assert rt.connects == ['researcher'] and rt.proposals == []
    assert e.status() == {'connected': ['researcher'], 'pending': []}


def test_an_unlisted_agent_is_proposed_not_registered_and_checked_again_later_without_hammering():
    clock, rt = Clock(), FakeRt()
    e = make(rt, clock=clock)
    assert e.enrol('writer', 'crewai') == 'pending'
    assert rt.proposals == [('writer', 'crewai', False)] and e.status() == {'connected': [], 'pending': ['writer']}
    assert e.enrol('writer', 'crewai') == 'pending'          # inside the recheck window: no network at all
    assert len(rt.connects) == 1 and len(rt.proposals) == 1
    rt.registered.add('writer')                               # an administrator approves it
    clock.t += ae.RECHECK_S + 1
    assert e.enrol('writer', 'crewai') == 'connected'         # the next look connects it, no second proposal
    assert len(rt.proposals) == 1 and e.status() == {'connected': ['writer'], 'pending': []}


def test_auto_mode_asks_the_server_to_register_and_retries_the_connect_once():
    rt = FakeRt(propose='auto')
    e = make(rt, mode='auto')
    assert e.enrol('writer') == 'connected'
    assert rt.proposals == [('writer', None, True)] and rt.connects == ['writer', 'writer']
    off = FakeRt()
    assert make(off, mode='propose').enrol('x') == 'pending' and off.proposals == [('x', None, False)]


def test_off_does_nothing_and_a_dismissed_agent_is_left_alone():
    rt = FakeRt()
    assert make(rt, mode='off').enrol('writer') == 'off' and rt.connects == [] and rt.proposals == []
    d = FakeRt(propose='dismissed')
    clock = Clock()
    e = make(d, clock=clock)
    assert e.enrol('writer') == 'dismissed'
    clock.t += ae.RECHECK_S * 100
    assert e.enrol('writer') == 'dismissed' and len(d.connects) == 1  # an administrator said no: never retried


def test_nothing_ever_raises_into_the_host_application():
    clock = Clock()
    out = FakeRt(outage=True)
    e = make(out, clock=clock)
    assert e.enrol('writer') == 'failed'                       # control plane away: soft, retried later
    clock.t += ae.RECHECK_S + 1
    out.outage = False
    out.registered.add('writer')
    assert e.enrol('writer') == 'connected'
    refused = make(FakeRt(propose='refuse'))
    assert refused.enrol('writer') == 'failed'                 # workspace does not allow embedded callers
    assert make(object()).enrol('writer') == 'off'             # a runtime without connect(): nothing to do


def test_names_are_read_from_the_object_and_never_from_content():
    class Named:
        name = 'Research Planner!'

    class Role:
        role = 'critic'

    class Plain:
        pass

    class Odd:
        name = '***'

    assert ae.agent_name_of(Named()) == 'Research-Planner'
    assert ae.agent_name_of(Role()) == 'critic'
    assert ae.agent_name_of(Plain()) == 'Plain'
    assert ae.agent_name_of(Odd()) == 'Odd'                    # nothing usable in the attribute: the class name
    assert ae.agent_name_of(Named(), explicit='  my_agent ') == 'my_agent'
    long = type('N', (), {'name': 'x' * 100})()
    assert len(ae.agent_name_of(long)) == 64
    assert ae.valid_name('a-b.c_1') and not ae.valid_name('-x') and not ae.valid_name('a b')


def test_govern_enrols_the_agent_it_governs_but_not_a_chat_model(monkeypatch):
    import types
    from context_compiler import embedded_auto as ea
    mod = types.SimpleNamespace(govern_agent=lambda rt, obj, **o: obj, govern_chat_model=lambda rt, obj, **o: obj)
    monkeypatch.setattr(ea.importlib, 'import_module', lambda name: mod)
    rt = FakeRt(registered=['planner'])

    class Agent:
        name = 'planner'

    class Writer:
        name = 'writer'

    class Model:
        name = 'gpt'

    for obj, fn in ((Agent(), 'govern_agent'), (Writer(), 'govern_agent'), (Model(), 'govern_chat_model')):
        monkeypatch.setattr(ea, 'route', lambda o, fn=fn: ('openai-agents', fn))
        cc = ea.AutoInstrument(rt, [], [], enrolment=make(rt) if obj.__class__ is Agent else cc.enrolment)
        assert cc.govern(obj) is obj
    assert cc.agents == {'connected': ['planner'], 'pending': ['writer']}
    assert ea.AutoInstrument(None, [], [], local=True).agent('x') == 'off'
    assert ea.AutoInstrument(None, [], [], local=True).agents == {'connected': [], 'pending': []}
