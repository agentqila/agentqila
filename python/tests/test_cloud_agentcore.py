"""cloud_agentcore: the AgentCore Runtime entrypoint wrapper. The bedrock-agentcore package is not installed here, so the
app is a duck-typed stand-in with the documented `entrypoint` shape: this proves our wrapper, not the real SDK."""
import asyncio
import inspect

import pytest

from context_compiler import cloud_agentcore as ca


class Scope:
    def __init__(self, log, conv):
        self.log, self.conv = log, conv

    def __enter__(self):
        self.log.append(("enter", self.conv))

    def __exit__(self, *e):
        self.log.append(("exit", self.conv))


class FakeRt:
    def __init__(self):
        self.log = []

    def conversation_id(self, framework, thread):
        assert framework == "agentcore"
        if thread == "bad":
            raise ValueError("no")
        return "conv-" + thread

    def acting_as(self, conversation=None):
        return Scope(self.log, conversation)


class Cc:
    def __init__(self, rt):
        self.rt = rt


class App:
    def __init__(self):
        self.fn = None

    def entrypoint(self, fn):
        self.fn = fn
        return fn


class Ctx:
    def __init__(self, sid):
        self.session_id = sid


@pytest.fixture(autouse=True)
def _reset():
    ca.reset()
    yield
    ca.reset()


def _boot_with(monkeypatch, cc):
    calls = []
    monkeypatch.setattr("context_compiler.embedded_auto.auto_instrument", lambda **kw: calls.append(kw) or cc)
    return calls


def test_boot_runs_auto_instrument_once(monkeypatch):
    calls = _boot_with(monkeypatch, Cc(FakeRt()))
    app = App()

    @ca.entrypoint(app)
    def h(payload, context):
        return payload["x"]

    assert app.fn(payload={"x": 1}, context=Ctx("s1")) == 1
    assert app.fn({"x": 2}, Ctx("s1")) == 2
    assert len(calls) == 1


def test_each_invocation_runs_in_its_session_conversation(monkeypatch):
    rt = FakeRt()
    _boot_with(monkeypatch, Cc(rt))
    app = App()

    @ca.entrypoint(app)
    def h(payload, context):
        rt.log.append(("inside", None))

    app.fn({}, Ctx("s9"))
    assert rt.log == [("enter", "conv-s9"), ("inside", None), ("exit", "conv-s9")]


def test_signature_is_preserved_for_the_sdk_context_check(monkeypatch):
    _boot_with(monkeypatch, Cc(FakeRt()))
    app = App()

    @ca.entrypoint(app)
    def one(payload):
        return 1

    @ca.entrypoint(app)
    def two(payload, context):
        return 2

    assert list(inspect.signature(one).parameters) == ["payload"]
    assert list(inspect.signature(two).parameters) == ["payload", "context"]
    assert one({}) == 1  # no context: no session, no scope, still runs


def test_local_mode_and_missing_or_bad_session_do_not_scope(monkeypatch):
    rt = FakeRt()
    _boot_with(monkeypatch, Cc(None))  # local mode: rt is None
    f = ca.entrypoint(App())(lambda payload, context: "ok")
    assert f({}, Ctx("s")) == "ok"
    ca.reset()
    _boot_with(monkeypatch, Cc(rt))
    g = ca.entrypoint(App())(lambda payload, context: "ok")
    assert g({}, Ctx(None)) == "ok" and g({}, Ctx("bad")) == "ok"
    assert rt.log == []


def test_async_generator_and_async_handlers(monkeypatch):
    rt = FakeRt()
    _boot_with(monkeypatch, Cc(rt))
    app = App()

    @ca.entrypoint(app)
    async def stream(payload, context):
        yield 1
        yield 2

    async def collect():
        return [x async for x in app.fn({}, Ctx("a"))]

    assert asyncio.run(collect()) == [1, 2]
    assert rt.log == [("enter", "conv-a"), ("exit", "conv-a")]

    @ca.entrypoint(App())
    async def one(payload, context):
        return "done"

    assert asyncio.run(one({}, Ctx("b"))) == "done"


def test_sync_generator_handler(monkeypatch):
    rt = FakeRt()
    _boot_with(monkeypatch, Cc(rt))

    @ca.entrypoint(App())
    def g(payload, context):
        yield "a"
        yield "b"

    assert list(g({}, Ctx("c"))) == ["a", "b"] and rt.log[0] == ("enter", "conv-c")


def test_load_secret_env_sets_names_and_never_returns_values():
    class Sm:
        def get_secret_value(self, SecretId):
            assert SecretId == "cc/agent"
            return {"SecretString": '{"client_secret": "s3cr3t-value", "client_id": "cid"}'}

    env = {}
    names = ca.load_secret_env(Sm(), "cc/agent", {"CC_CLIENT_SECRET": "client_secret", "CC_CLIENT_ID": "client_id"}, env)
    assert names == ["CC_CLIENT_SECRET", "CC_CLIENT_ID"] and env["CC_CLIENT_SECRET"] == "s3cr3t-value"
    with pytest.raises(KeyError) as e:
        ca.load_secret_env(Sm(), "cc/agent", {"X": "missing"}, {})
    assert "s3cr3t" not in str(e.value)


class EnrolRt(FakeRt):
    """A runtime that records presence calls: the gate the entrypoint sets and the heartbeats it asks for."""

    def __init__(self):
        super().__init__()
        self.gate, self.beats = None, []

    def set_presence_gate(self, gate):
        self.gate = gate

    def heartbeat(self, agent=None):
        self.beats.append((agent, self.gate()))
        return True


class EnrolCc(Cc):
    def __init__(self, rt):
        super().__init__(rt)
        self.enrolled = []

    def agent(self, name, framework=None):
        self.enrolled.append((name, framework))
        return "connected"


def test_the_agent_id_is_the_option_then_cc_agent_then_the_context_then_the_function_name(monkeypatch):
    monkeypatch.delenv("CC_AGENT", raising=False)
    cc = EnrolCc(EnrolRt())
    calls = _boot_with(monkeypatch, cc)

    def pick(**kw):
        ca.reset()
        cc.enrolled.clear()

        @ca.entrypoint(App(), **kw)
        def handler(payload, context):
            return 1
        return handler

    class Named(Ctx):
        agent_name = "from-context"

    names = []
    for kw, ctx, env in (({"agent": "explicit"}, Named("s"), None), ({}, Named("s"), "from-env"), ({}, Named("s"), None), ({}, Ctx("s"), None)):
        ca.reset(); cc.enrolled.clear()
        monkeypatch.delenv("CC_AGENT", raising=False)
        if env:
            monkeypatch.setenv("CC_AGENT", env)
        pick(**kw)({}, ctx)
        names.append(cc.enrolled[0])
    assert names == [("explicit", "agentcore"), ("from-env", "agentcore"), ("from-context", "agentcore"), ("handler", "agentcore")]
    assert all("agent" not in c for c in calls)  # `agent` is ours, not an auto_instrument option


def test_heartbeats_run_only_while_an_invocation_is_active(monkeypatch):
    rt = EnrolRt()
    cc = EnrolCc(rt)
    _boot_with(monkeypatch, cc)
    state = {}

    @ca.entrypoint(App(), agent="planner")
    def h(payload, context):
        state["inside"] = rt.gate()
        return 1

    h({}, Ctx("s"))
    assert rt.gate() is False                      # idle between invocations: no background heartbeat
    assert rt.beats == [("planner", True)]         # one at the start of the invocation, while the gate is open
    assert state["inside"] is True


def test_an_agent_that_cannot_enrol_never_stops_the_handler(monkeypatch):
    class Broken(EnrolCc):
        def agent(self, name, framework=None):
            raise RuntimeError("control plane away")

    _boot_with(monkeypatch, Broken(EnrolRt()))
    assert ca.entrypoint(App())(lambda payload, context: "ok")({}, Ctx("s")) == "ok"
