"""The console switch applied live by the proxy (cc-safety debug_switch decides; `DebugSwitchWatcher` applies): a stored "on" starts
debug mode with no restart, off or the expiry disables it (a request already held still ends by its rules), a database error never
turns it on, no audit trail means nothing is held, and CC_PROXY_DEBUG in the environment wins. Fake store, fake clock, fake upstream."""
from __future__ import annotations

import json

import pytest

import proxy_session as ps
from context_compiler import debug_mode, debug_switch as DS
from context_compiler.trace import TraceWriter
from test_proxy_debug import ALL, Rig

pytestmark = pytest.mark.skipif(not (debug_mode.available() and DS.available()), reason="core without debug mode or the switch")


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_debug_switch_test")


class Store:
    """A fake cc_instance_settings row and the fake clock the watcher reads."""

    def __init__(self):
        self.now = 10_000.0
        self.record = None
        self.fail = False
        self.audit: list = []
        self.no_trail = False

    def read(self):
        if self.fail:
            raise OSError("db down")
        return json.dumps(self.record) if self.record else None

    def set(self, request):
        out = DS.plan(request, None, json.dumps(self.record) if self.record else None, "alice", now=self.now)
        assert out["ok"], out
        self.record = out["record"]

    def build(self, settings):
        if self.no_trail:
            return None
        d = debug_mode.DebugMode(lambda rows: self.audit.extend(rows), debug_mode.local_snapshot)
        d.settings = dict(settings)
        assert d.configure(True, actor="console", reason="console", **settings)["ok"]
        return d


class Live:
    def __init__(self, proxy, monkeypatch, store):
        monkeypatch.delenv("CC_PROXY_DEBUG", raising=False)
        self.store, self.proxy = store, proxy
        monkeypatch.setattr(proxy, "DEBUG", None)
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
        self.watcher = DS.DebugSwitchWatcher(read=store.read, build=store.build, put=proxy._debug_put,
                                             env=lambda: None, interval_s=5.0, clock=lambda: store.now)
        monkeypatch.setattr(proxy, "DEBUG_SWITCH", self.watcher)
        self.rig = Rig.__new__(Rig)
        self.rig.audit, self.rig.dbg, self.rig.threads, self.rig.results = store.audit, None, [], []
        self.rig.sink = ps.Sink()
        self.rig.s = ps.start(proxy, monkeypatch, TraceWriter(self.rig.sink))

    def tick(self, seconds=6.0):
        self.store.now += seconds


@pytest.fixture
def live(proxy, monkeypatch):
    made = []

    def make(store=None):
        item = Live(proxy, monkeypatch, store or Store())
        made.append(item)
        return item

    yield make
    for item in made:
        item.rig.close()


def test_off_until_the_stored_switch_says_on_then_it_holds_with_no_restart(live):
    st = Store()
    lv = live(st)
    r = lv.rig
    assert r.s.get("/v1/debug/paused")[0] == 404  # nothing stored: off
    st.set({"enabled": True, "confirm": "DEBUG", "minutes": 15, "timeout_s": 30})
    lv.tick()
    assert r.s.get("/v1/debug/paused")[0] == 200  # the next call picks it up
    assert lv.proxy.DEBUG is not None and lv.proxy.DEBUG.enabled
    assert r.breakpoints(ALL)[0] == 200
    slot = r.send()
    held = r.wait_held(1)[0]
    assert r.upstream_posts() == 0 and r.results[slot] is None
    assert r.act(held["id"], "continue")[0] == 200 and r.join(slot)[0] == 200
    cfg = [a for a in st.audit if a["action"] == "debug.config"]
    assert cfg and cfg[0]["actor"] == "console" and json.loads(cfg[0]["detail"])["reason"] == "console"
    status = lv.proxy._debug_status()
    assert status["enabled"] is True and status["source"] == "console" and status["switchable"] is True
    assert status["until"] == st.record["until"] and status["timeout_s"] == 30.0


def test_switching_off_stops_new_holds_but_a_held_request_ends_by_its_rules(live):
    st = Store()
    st.set({"enabled": True, "confirm": "DEBUG"})
    lv = live(st)
    r = lv.rig
    assert r.s.get("/v1/debug/paused")[0] == 200
    r.breakpoints(ALL)
    first = r.send()
    held = r.wait_held(1)[0]
    st.set({"enabled": False})
    lv.tick()
    second = r.send()  # off now: this one is not held
    assert r.join(second)[0] == 200 and r.upstream_posts() == 1
    assert r.results[first] is None, "the already-held request is still waiting for its decision"
    assert r.act(held["id"], "reject")[0] == 200
    r.join(first)
    status = lv.proxy._debug_status()
    assert status["enabled"] is False and status["requested"] is False


def test_the_expiry_turns_it_off_even_when_the_stored_row_still_says_on(live):
    st = Store()
    st.set({"enabled": True, "confirm": "DEBUG", "minutes": 15})
    lv = live(st)
    r = lv.rig
    assert r.s.get("/v1/debug/paused")[0] == 200
    st.now += 15 * 60 + 1  # past the expiry; the row was never rewritten
    r.join(r.send())
    assert lv.proxy.DEBUG.enabled is False
    assert r.paused()[1]["paused"] == []
    off = [a for a in st.audit if a["action"] == "debug.config" and json.loads(a["detail"])["reason"] == "expired"]
    assert off and off[-1]["actor"] == "console"


def test_the_stored_switch_applies_again_after_an_off_with_new_settings(live):
    st = Store()
    st.set({"enabled": True, "confirm": "DEBUG", "timeout_s": 30})
    lv = live(st)
    lv.rig.s.get("/v1/debug/paused")
    st.set({"enabled": False})
    lv.tick()
    lv.rig.s.get("/v1/debug/paused")
    st.set({"enabled": True, "confirm": "DEBUG", "timeout_s": 90, "on_timeout": "release"})
    lv.tick()
    lv.rig.s.get("/v1/debug/paused")
    s = lv.proxy._debug_status()
    assert s["enabled"] is True and s["timeout_s"] == 90.0 and s["on_timeout"] == "release"


def test_a_database_error_never_turns_it_on_and_no_audit_trail_means_nothing_is_held(live):
    st = Store()
    st.fail = True
    lv = live(st)
    assert lv.rig.s.get("/v1/debug/paused")[0] == 404 and lv.watcher.error == "OSError"
    st.fail = False
    st.no_trail = True
    st.set({"enabled": True, "confirm": "DEBUG"})
    lv.tick()
    assert lv.rig.s.get("/v1/debug/paused")[0] == 404, "no DebugMode could be built without an audit trail"
    s = lv.proxy._debug_status()
    assert s["enabled"] is False and s["requested"] is True  # asked for, not running: the page says so


def test_an_environment_variable_wins_and_the_watcher_stands_aside(live, monkeypatch):
    st = Store()
    st.set({"enabled": True, "confirm": "DEBUG"})
    lv = live(st)
    monkeypatch.setenv("CC_PROXY_DEBUG", "0")
    lv.watcher._env = lambda: "0"
    lv.tick()
    assert lv.rig.s.get("/v1/debug/paused")[0] == 404
    s = lv.proxy._debug_status()
    assert s["source"] == "env" and s["switchable"] is False and s["enabled"] is False
