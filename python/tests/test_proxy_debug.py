"""Debug mode in the proxy (spec 2026-10-31-debug-mode-design.md): a request is held before it leaves for the provider,
GET /v1/debug/paused lists it (content-free), step lets exactly one through, continue runs to the next conditional
break, a timeout refuses it, the concurrent limit refuses the extra one, and resuming needs a cc-catalog privilege
(403 without it; an agent acting for a read-only person is denied) with every action on the audit trail. Off by
default: nothing is held, nothing is built and the endpoints answer 404. A fake upstream stands in for the provider."""
from __future__ import annotations

import json
import threading
import time

import pytest

import proxy_session as ps
from context_compiler import _core, debug_mode, identity as ident_mod
from context_compiler.trace import TraceWriter

pytestmark = pytest.mark.skipif(not debug_mode.available(), reason="core without debug mode")

MARK = "promptmark7731"  # in every prompt: must never reach the paused list or an audit row unless content is on
OPUS = "claude-opus-5-5"
SESSION = "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c11"
HDR = {"x-claude-code-session-id": SESSION}
ALL = [{"id": "all", "scope": "all", "on": "every_request"}]


@pytest.fixture(scope="module")
def proxy():
    return ps.load_proxy("cc_proxy_debug_test")


def body(text=None):
    return {"model": OPUS, "max_tokens": 64, "messages": [{"role": "user", "content": text or f"{MARK} hello"}]}


class Rig:
    """A live proxy over a fake upstream with debug mode on (or off) and a recording audit trail."""

    def __init__(self, proxy, monkeypatch, snapshot=None, debug=True, mode="local", **cfg):
        self.audit: list = []
        self.dbg = None
        if debug:
            self.dbg = debug_mode.DebugMode(lambda rows: self.audit.extend(rows), snapshot or debug_mode.local_snapshot)
            assert self.dbg.configure(True, **cfg)["ok"]
        monkeypatch.setattr(proxy, "DEBUG", self.dbg)
        monkeypatch.setattr(proxy, "INSTALL_MODE", mode)
        self.sink = ps.Sink()
        self.s = ps.start(proxy, monkeypatch, TraceWriter(self.sink))
        self.threads: list = []
        self.results: list = []

    def upstream_posts(self) -> int:
        return sum(1 for m, p, _ in ps.Upstream.requests if m == "POST" and "/v1/messages" in p)

    def send(self, payload=None, headers=None):
        """A model request in its own thread (it may be held); its (status, body) lands in self.results."""
        slot = len(self.results)
        self.results.append(None)

        def run():
            self.results[slot] = self.s.post(payload or body(), {**HDR, **(headers or {})})

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return slot

    def paused(self, query="", headers=None):
        status, raw = self.s.get("/v1/debug/paused" + query, headers)
        return status, json.loads(raw)

    def wait_held(self, n, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status, out = self.paused()
            if status == 200 and len(out["paused"]) == n:
                return out["paused"]
            time.sleep(0.02)
        raise AssertionError(f"expected {n} held request(s); have {self.paused()}")

    def act(self, held_id, action, headers=None):
        status, raw = self.s.get(f"/v1/debug/paused/{held_id}/{action}", headers or {}, method="POST")
        return status, json.loads(raw)

    def breakpoints(self, bps, headers=None, **extra):
        import http.client
        c = http.client.HTTPConnection(*self.s.addr, timeout=10)
        try:
            c.request("POST", "/v1/debug/breakpoints", body=json.dumps({"breakpoints": bps, **extra}).encode(),
                      headers={"Content-Type": "application/json", **(headers or {})})
            r = c.getresponse()
            return r.status, json.loads(r.read())
        finally:
            c.close()

    def join(self, slot, timeout=8.0):
        self.threads[slot].join(timeout)
        assert self.results[slot] is not None, "the request never finished"
        return self.results[slot]

    def close(self):
        self.s.close()


@pytest.fixture
def rig(proxy, monkeypatch):
    made: list = []

    def make(**kw):
        r = Rig(proxy, monkeypatch, **kw)
        made.append(r)
        return r

    yield make
    for r in made:
        r.close()


def with_checkpoints(r, tmp_path, handoff=None):
    """Stop checkpoints sealed with an in-memory key and stored under tmp_path."""
    from context_compiler.handoff_governance import HandoffGovernance
    gov = HandoffGovernance.ephemeral()
    r.dbg._handoff_gov = handoff if handoff is not None else gov
    r.dbg._checkpoint_dir = tmp_path
    return gov


# ---- off by default -----------------------------------------------------------------------------------------------

def test_off_by_default_nothing_is_held_and_the_endpoints_answer_404(rig):
    r = rig(debug=False)
    slot = r.send()
    status, _ = r.join(slot)
    assert status == 200 and r.upstream_posts() == 1
    status, raw = r.s.get("/v1/debug/paused")
    assert (status, json.loads(raw)["error"]) == (404, "debug_mode_off")
    assert not [x for x in ps.Upstream.requests if "/v1/debug" in x[1]], "a debug endpoint is never forwarded"


def test_debug_on_without_breakpoints_changes_nothing(rig):
    r = rig()
    status, out = r.join(r.send())
    assert status == 200 and r.upstream_posts() == 1
    assert json.loads(out)["content"][0]["text"] == "Done."


# ---- hold, step, continue --------------------------------------------------------------------------------------------

def test_a_request_is_held_before_it_leaves_and_listed_without_content(rig):
    r = rig()
    assert r.breakpoints(ALL)[0] == 200
    slot = r.send()
    held = r.wait_held(1)[0]
    assert r.upstream_posts() == 0, "nothing is in flight while held"
    assert r.results[slot] is None
    assert held["reason"]["kind"] == "every_request" and held["model"] == OPUS
    assert held["bytes_sent"] > 0 and held["est_cost_usd"] > 0 and held["cost_is_estimate"] is True
    assert held["guard_verdict"] == "ok" and len(held["body_hash"]) == 16
    assert MARK not in json.dumps(held), "content is off by default"
    assert r.act(held["id"], "continue")[0] == 200
    assert r.join(slot)[0] == 200 and r.upstream_posts() == 1


def test_step_releases_exactly_one_request_and_holds_the_next(rig):
    r = rig()
    r.breakpoints(ALL)
    first = r.send()
    h1 = r.wait_held(1)[0]
    status, out = r.act(h1["id"], "step")
    assert status == 200 and out["action"] == "step"
    assert r.join(first)[0] == 200 and r.upstream_posts() == 1
    r.breakpoints([])  # only the step keeps holding
    second = r.send()
    h2 = r.wait_held(1)[0]
    assert h2["reason"]["kind"] == "step" and r.upstream_posts() == 1, "the second request waits; one went through"
    assert r.results[second] is None
    r.act(h2["id"], "continue")
    assert r.join(second)[0] == 200 and r.upstream_posts() == 2
    third = r.send()
    assert r.join(third)[0] == 200 and r.upstream_posts() == 3, "continue leaves stepping: nothing is held now"


def test_continue_runs_until_a_conditional_break_matches(rig):
    r = rig()
    cond = [{"id": "third", "scope": "all", "on": "when",
             "when": {"metric": "session.requests", "op": "==", "value": 3}}]
    assert r.breakpoints(cond)[0] == 200
    for _ in range(2):
        assert r.join(r.send())[0] == 200
    assert r.upstream_posts() == 2
    third = r.send()
    held = r.wait_held(1)[0]
    assert held["reason"] == {"breakpoint_id": "third", "kind": "when", "detail": "condition matched"}
    assert r.upstream_posts() == 2
    r.act(held["id"], "continue")
    assert r.join(third)[0] == 200
    assert r.join(r.send())[0] == 200 and r.upstream_posts() == 4, "the break matched once; the fourth is free"


def test_reject_answers_the_client_clearly_and_forwards_nothing(rig):
    r = rig()
    r.breakpoints(ALL)
    slot = r.send()
    held = r.wait_held(1)[0]
    assert r.act(held["id"], "reject")[0] == 200
    status, raw = r.join(slot)
    assert status == 400 and "rejected by a debugger" in raw.decode()
    assert r.upstream_posts() == 0


def test_stop_refuses_the_session_until_cleared(rig):
    r = rig()
    r.breakpoints(ALL)
    slot = r.send()
    held = r.wait_held(1)[0]
    r.act(held["id"], "stop")
    assert r.join(slot)[0] == 400
    status, raw = r.join(r.send())
    assert status == 400 and "stopped by a debugger" in raw.decode() and r.upstream_posts() == 0
    session = held["session"]
    assert r.breakpoints([], clear_stop=[session])[0] == 200
    assert r.join(r.send())[0] == 200 and r.upstream_posts() == 1


def test_a_timeout_refuses_the_held_request_fail_closed(rig):
    r = rig(timeout_s=0.4)
    r.breakpoints(ALL)
    status, raw = r.join(r.send())
    assert status == 400 and "no one resumed" in raw.decode() and r.upstream_posts() == 0
    assert r.paused()[1]["paused"] == []


def test_the_timeout_can_release_instead(rig):
    r = rig(timeout_s=0.3, on_timeout="release")
    r.breakpoints(ALL)
    assert r.join(r.send())[0] == 200 and r.upstream_posts() == 1


def test_the_concurrent_limit_refuses_the_extra_request(rig):
    r = rig(max_paused=1)
    r.breakpoints(ALL)
    first = r.send()
    held = r.wait_held(1)[0]
    status, raw = r.join(r.send({**body("another"), "metadata": {"user_id": "u2"}},
                                {"x-claude-code-session-id": "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c12"}))
    assert status == 400 and "already paused" in raw.decode()
    assert r.upstream_posts() == 0
    r.act(held["id"], "continue")
    assert r.join(first)[0] == 200


def test_unknown_action_and_id_are_404(rig):
    r = rig()
    r.breakpoints(ALL)
    r.send()
    held = r.wait_held(1)[0]
    assert r.act(held["id"], "explode")[0] == 404
    assert r.act("dbg_999", "continue")[0] == 404
    assert r.act(held["id"], "edit_continue")[0] == 404, "edit-then-continue is not exposed in slice 1"
    r.act(held["id"], "reject")


def test_invalid_breakpoints_are_a_400_with_the_reason(rig):
    r = rig()
    status, out = r.breakpoints([{"id": "x", "scope": "all", "on": "when",
                                  "when": {"metric": "request.cache_loss_usd", "op": ">", "value": 1}}])
    assert status == 400 and "not available" in out["errors"][0]
    assert r.breakpoints("nope")[0] == 400


# ---- content ----------------------------------------------------------------------------------------------------------

def test_content_only_when_capture_is_on_and_asked_for(rig, proxy, monkeypatch):
    for capture, ask, expect in ((False, "?content=1", False), (True, "", False), (True, "?content=1", True)):
        monkeypatch.setattr(proxy, "STORE_CONTENT", capture)
        r = rig()
        r.breakpoints(ALL)
        r.send(body(f"{MARK} capture={capture}"))
        held = r.wait_held(1)[0]
        _, out = r.paused(ask)
        assert (MARK in json.dumps(out)) is expect, (capture, ask)
        assert MARK not in json.dumps(r.audit), "an audit row never carries content"
        r.act(held["id"], "reject")


# ---- authorisation and audit -----------------------------------------------------------------------------------------

NODES = [{"id": "org_default", "name": "Acme"}, {"id": "cat_finance", "parent": "org_default", "name": "Finance"},
         {"id": "ns_payroll", "parent": "cat_finance", "name": "Payroll"}]
WS = {"workspaces": [{"id": "ws_fin", "name": "Finance"}],
      "bindings": [{"workspace": "ws_fin", "catalog": "cat_finance"}]}


def person(sub, role, grant=None, kind="user"):
    return {"sub": sub, "kind": kind, "role": role, "groups": [],
            "grants": [{"scope": s, "privilege": p, "via": None} for s, p in ([grant] if grant else [])],
            "memberships": [{"workspace": "ws_fin", "ws_role": "user", "via": None}]}


PEOPLE = {
    "adm": [person("adm", "admin")],
    "ann": [person("ann", "operator")],  # the run's owner, an operator
    "vic": [person("vic", "viewer")],  # no grant at all
    "rea": [person("rea", "viewer", ("ns_payroll", "read"))],  # may list, not resume
    "agent-for-viewer": [person("ann-ro", "viewer", ("ns_payroll", "read")),
                         person("asset_0123456789abcdef", "admin", kind="agent")],
}


class FakeIdentity:
    """Resolves the x-test-who header to an identity; no header is a 401, an unknown name a 401 too."""

    def resolve(self, headers, addr):
        who = dict(headers).get("x-test-who")
        if who not in PEOPLE:
            return ident_mod.Refusal(401, "credential_required")
        chain = PEOPLE[who]
        return ident_mod.Identity(org="org_default", workspace="ws_fin", principal=chain[0],
                                  chain=tuple(p["sub"] for p in chain), credential_id="tok_" + who, kind="token",
                                  role=chain[0]["role"])


class FakeToolAccess:
    def _chain(self, ids, role):
        by_sub = {p["sub"]: p for chain in PEOPLE.values() for p in chain}
        return [by_sub[i] for i in ids]


@pytest.fixture
def shared(rig, proxy, monkeypatch):
    snap = _core.CatalogSnapshot("shared", json.dumps(NODES), 1, json.dumps(WS))
    r = rig(snapshot=lambda: snap, mode="shared")
    monkeypatch.setattr(proxy, "IDENTITY", FakeIdentity())  # after ps.start, which resets both to None
    monkeypatch.setattr(proxy, "TOOL_ACCESS", FakeToolAccess())
    r.dbg.engine.set_breakpoints(json.dumps(ALL), "[]", "adm", "setup", time.time())
    return r


def hold_owned_by(r, owner="ann"):
    """A held request of `owner`'s run in ns_payroll (made through the wrapper, as the proxy does)."""
    facts = debug_mode.facts_from_request(run_id="r1", session="s1", agent="", model=OPUS, client="claude_code", turn=1,
                                          bytes_original=100, bytes_sent=80, data=body(), is_subagent=False,
                                          guard_verdict="ok", guard_rules=[], body_hash="0" * 16)
    adm = r.dbg.admit(facts, {"owner": owner, "workspace": "ws_fin", "namespace": "ns_payroll"})
    assert adm["decision"] == "hold"
    return adm["id"]


def who(name):
    return {"x-test-who": name}


def audit_of(r):
    return [(a["action"], a["actor"], json.loads(a["detail"])["reason"]) for a in r.audit]


def test_no_credential_is_401(shared):
    hold_owned_by(shared)
    status, _ = shared.paused()
    assert status == 401


def test_without_the_grant_resume_is_403_and_the_request_stays_held(shared):
    hid = hold_owned_by(shared)
    status, out = shared.act(hid, "continue", who("vic"))
    assert (status, out["error"], out["reason"]) == (403, "forbidden", "no_grant")
    assert shared.dbg.engine.target_of(hid)  # still held
    assert json.loads(shared.dbg.engine.poll(hid, time.time()))["state"] == "waiting"
    assert ("debug.denied", "vic", "no_grant") in audit_of(shared)


def test_a_read_grant_lists_but_cannot_resume_or_see_content(shared):
    hid = hold_owned_by(shared)
    status, out = shared.paused(headers=who("rea"))
    assert status == 200 and [p["id"] for p in out["paused"]] == [hid]
    assert shared.paused("?content=1", who("rea"))[1]["paused"] == []
    assert shared.act(hid, "step", who("rea"))[0] == 403
    assert shared.paused(headers=who("vic"))[1]["paused"] == [], "no read grant: nothing listed"


def test_an_agent_acting_for_a_read_only_person_is_denied(shared):
    hid = hold_owned_by(shared, owner="ann-ro")
    status, out = shared.act(hid, "continue", who("agent-for-viewer"))
    assert status == 403, out
    assert [a for a in audit_of(shared) if a[0] == "debug.denied"]


def test_the_owner_and_an_admin_may_resume_and_it_is_audited_with_the_reason(shared):
    h1 = hold_owned_by(shared)
    s1, o1 = shared.act(h1, "step", who("ann"))
    assert (s1, o1["reason"]) == (200, "owner")
    h2 = hold_owned_by(shared, owner="someone-else")
    s2, o2 = shared.act(h2, "reject", who("adm"))
    assert (s2, o2["reason"]) == (200, "org_admin")
    got = audit_of(shared)
    assert ("debug.step", "ann", "owner") in got and ("debug.reject", "adm", "org_admin") in got
    assert ("debug.pause", "system", "every_request") in got


def test_breakpoint_changes_need_manage_and_are_audited(shared):
    assert shared.breakpoints(ALL, who("vic"))[0] == 403
    assert shared.breakpoints(ALL, who("ann"))[0] == 403, "an all-scope break is organization level; an owner is not enough"
    status, out = shared.breakpoints([{"id": "mine", "scope": {"run": "r1"}, "on": "every_request"}], who("adm"))
    assert (status, out["count"]) == (200, 1)
    kinds = [a[0] for a in audit_of(shared)]
    assert "debug.denied" in kinds and "debug.breakpoints" in kinds


def test_every_pause_resume_timeout_and_limit_reaches_the_audit_trail(rig):
    r = rig(timeout_s=0.3, max_paused=1)
    r.breakpoints(ALL)
    first = r.send()
    held = r.wait_held(1)[0]
    r.join(r.send(body("x"), {"x-claude-code-session-id": "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c13"}))  # limit
    r.act(held["id"], "continue")
    r.join(first)
    second = r.send()
    r.join(second)  # held, then timed out
    kinds = [a["action"] for a in r.audit]
    for expected in ("debug.breakpoints", "debug.pause", "debug.limit", "debug.resume", "debug.timeout"):
        assert expected in kinds, (expected, kinds)
    assert all(a["actor"] for a in r.audit), "every row has an actor"
    assert MARK not in json.dumps(r.audit)


def test_an_unwritable_audit_trail_refuses_the_pause_in_the_proxy(rig, proxy, monkeypatch):
    r = rig()
    r.breakpoints(ALL)

    def broken(rows):
        raise RuntimeError("audit down")
    monkeypatch.setattr(r.dbg, "_audit", broken)
    status, raw = r.join(r.send())
    assert status == 400 and "audit trail" in raw.decode() and r.upstream_posts() == 0


# ---- follow-ups: stop checkpoint (F3) and the debug_hold trace step -----------------------------------------------------

def test_stop_seals_a_governed_handoff_checkpoint_and_audits_its_id(rig, tmp_path):
    r = rig()
    gov = with_checkpoints(r, tmp_path)
    r.breakpoints(ALL)
    slot = r.send()
    held = r.wait_held(1)[0]
    status, out = r.act(held["id"], "stop")
    assert status == 200 and out["checkpoint"]["ok"] is True
    pid = out["checkpoint"]["package_id"]
    r.join(slot)
    text = (tmp_path / (pid + ".json")).read_text(encoding="utf-8")
    assert MARK not in text, "the checkpoint holds facts, never message text"
    verdict = gov.import_package(text, "local")
    assert verdict["verdict"] == "allow" and verdict["items"][0]["source_name"] == "stop_checkpoint"
    rows = [a for a in r.audit if a["action"] == "debug.checkpoint"]
    assert len(rows) == 1 and json.loads(rows[0]["detail"])["package_id"] == pid and rows[0]["actor"] == "local"
    assert json.loads(rows[0]["detail"])["reason"] == "sealed" and MARK not in json.dumps(r.audit)


def test_a_failed_checkpoint_does_not_undo_the_stop_and_is_audited(rig, tmp_path):
    class Broken:
        def seal(self, *a, **k):
            raise RuntimeError("no key")
    r = rig()
    with_checkpoints(r, tmp_path, handoff=Broken())
    r.breakpoints(ALL)
    slot = r.send()
    held = r.wait_held(1)[0]
    status, out = r.act(held["id"], "stop")
    assert status == 200 and out["checkpoint"] == {"ok": False, "error": "RuntimeError"}
    assert r.join(slot)[0] == 400 and list(tmp_path.iterdir()) == []
    row = [a for a in r.audit if a["action"] == "debug.checkpoint"][0]
    assert json.loads(row["detail"])["reason"] == "RuntimeError"
    assert r.join(r.send())[0] == 400, "the session is still stopped"


def test_a_held_request_leaves_a_debug_hold_trace_step_with_its_duration(rig, proxy):
    r = rig()
    r.breakpoints(ALL)
    slot = r.send()
    held = r.wait_held(1)[0]
    time.sleep(0.3)
    r.act(held["id"], "continue")
    assert r.join(slot)[0] == 200 and r.s.settle(1)
    row = [x for x in r.sink.rows if x["component"] == "debug_hold"]
    assert len(row) == 1 and row[0]["action"] == "applied" and row[0]["duration_ms"] >= 250
    assert row[0]["decision"].startswith("held ") and "continued" in row[0]["decision"]
    assert json.loads(row[0]["detail"])["outcome"] == "resume" and MARK not in json.dumps(row[0])


def test_rejected_stopped_and_timed_out_requests_leave_a_blocked_step(rig):
    r = rig(timeout_s=0.3)
    r.breakpoints(ALL)
    slot = r.send()
    r.join(slot)  # held, then refused at the timeout
    again = r.send(body("x"), {"x-claude-code-session-id": "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c14"})
    held = r.wait_held(1)[0]
    r.act(held["id"], "stop")
    r.join(again)
    r.join(r.send(body("x"), {"x-claude-code-session-id": "5e2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c14"}))  # refused: stopped
    assert r.s.settle(3)
    rows = [x for x in r.sink.rows if x["component"] == "debug_hold"]
    assert [x["action"] for x in rows] == ["blocked"] * 3
    outcomes = sorted(json.loads(x["detail"]).get("outcome") or json.loads(x["detail"]).get("code") for x in rows)
    assert outcomes == ["debug_stopped", "stop", "timeout"]


def test_debug_hold_is_an_observe_only_component():
    from context_compiler.runs import OBSERVE_COMPONENTS
    from context_compiler.trace import COMPONENT_IDS
    assert "debug_hold" in COMPONENT_IDS and "debug_hold" in OBSERVE_COMPONENTS
