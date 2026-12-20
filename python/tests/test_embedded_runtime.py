"""The embedded runtime (context_compiler.embedded, embedded_control) against the fake control plane
(tests/fake_control_plane.py): fetch counts, refresh, invalidation, monotonic expiry, the disk cache, leases, record
queues, acting_as, fork safety, the URL rule and local mode. Bundles and leases are signed and verified by the real
Rust core."""
from __future__ import annotations

import asyncio
import gzip
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded, embedded_control as ctl  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402

PATH = "/v1/messages"
HEADERS = {"content-type": "application/json"}
BODY = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                   "messages": [{"role": "user", "content": "hello there"}]})
REPLY = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "output_tokens": 20}})


class Clock:
    def __init__(self):
        self.mono = 10_000.0
        self.wall = time.time()

    def m(self) -> float:
        return self.mono

    def w(self) -> float:
        return self.wall


@pytest.fixture
def cp():
    return FakeControlPlane()


@pytest.fixture
def clock():
    return Clock()


def make(cp, clock, token=None, **kw) -> Runtime:
    kw.setdefault("background", False)
    return Runtime(cp.url, token or cp.token(), "ws_fin", transport=cp, clock=clock.m, wall=clock.w, **kw)


def counted_per_call(cp, clock):
    """Rows one call leaves that count toward the records limit (usage, agent, prompt_score)."""
    rt = make(cp, clock)
    one_call(rt)
    return sum(1 for _, r in list(rt._usage) + list(rt._telemetry) if r.get("kind") in ("usage", "agent", "prompt_score"))


def usage_rows(rt):
    """Usage rows in the usage queue; a root run's `run_begin` (project attribution) rides the same queue 1:1 and is not usage."""
    return sum(1 for _, r in rt._usage if r.get("kind") == "usage")


def one_call(rt, body=BODY, reply=REPLY):
    call = rt.begin(PATH, HEADERS, body)
    out = call.reply(200, reply)
    assert out["ok"] and out["refuse"] is None, out
    call.close()
    return call


# ---- fetch counts, refresh, invalidation ----

def test_agent_connect_heartbeats_are_throttled_and_stop_on_close(cp, clock, monkeypatch):
    rt = make(cp, clock)
    calls = []
    monkeypatch.setattr(rt._client, 'application', lambda token, agent: {'version': 3,
        'workspace_config_version': 2, 'agent_id': agent, 'effective_config': {}})
    monkeypatch.setattr(rt._client, 'agent_heartbeat', lambda token, body: calls.append(body) or {'ok': True})
    assert rt.connect('researcher')['version'] == 3
    assert calls[0]['agent'] == 'researcher' and calls[0]['config_version'] == 3
    rt.tick()
    assert len(calls) == 1
    clock.mono += 31
    rt.tick()
    assert len(calls) == 2 and calls[1]['sequence'] == 2
    assert calls[0]['instance_id'] == calls[1]['instance_id']
    rt.connect('writer')
    assert calls[-1]['agent'] == 'writer'
    rt.close()
    clock.mono += 31
    rt._heartbeat_agents(clock.mono)
    assert len(calls) == 3
    with pytest.raises(RuntimeError, match='runtime_closed'):
        rt.connect('researcher')


def test_presence_gate_stops_background_heartbeats_but_not_explicit_ones(cp, clock, monkeypatch):
    rt = make(cp, clock)
    calls, open_ = [], [True]
    monkeypatch.setattr(rt._client, 'application', lambda token, agent: {'version': 3,
        'workspace_config_version': 2, 'agent_id': agent, 'effective_config': {}})
    monkeypatch.setattr(rt._client, 'agent_heartbeat', lambda token, body: calls.append(body) or {'ok': True})
    rt.connect('researcher')                       # explicit: the one at boot
    rt.set_presence_gate(lambda: open_[0])
    clock.mono += 31
    rt.tick()
    assert len(calls) == 2                         # gate open: the background loop heartbeats
    open_[0] = False
    clock.mono += 31
    rt.tick()
    assert len(calls) == 2                         # idle: no background heartbeat
    assert rt.heartbeat('researcher') is True and len(calls) == 3   # an explicit one still goes out
    assert rt.heartbeat('researcher') is False and len(calls) == 3  # ...but not before its 30 s pace
    assert rt.heartbeat('nobody') is False
    rt.set_presence_gate(lambda: 1 / 0)            # a broken gate never stops presence
    clock.mono += 31
    rt.tick()
    assert len(calls) == 4
    rt.close()


def test_agent_heartbeat_failure_is_counted_and_retried(cp, clock, monkeypatch):
    rt = make(cp, clock)
    monkeypatch.setattr(rt._client, 'application', lambda token, agent: {'version': 1, 'workspace_config_version': 0})
    def fail(*args):
        raise ctl.ControlError('unavailable', 503)
    monkeypatch.setattr(rt._client, 'agent_heartbeat', fail)
    with pytest.raises(ctl.ControlError):
        rt.connect()
    clock.mono += 31
    rt.tick()
    assert rt.status()['errors']['agent_heartbeat_failed'] == 2
    rt.close()

def test_record_evaluation_uses_acting_identity_and_propagates_failure(cp, clock, monkeypatch):
    rt = make(cp, clock)
    calls = []
    def record(token, user, body):
        calls.append((user, body))
        return {'evaluation_id': 'fixture-receipt'}
    monkeypatch.setattr(rt._client, 'evaluation', record)
    with rt.acting_as(run='evaluation-run'):
        assert rt.record_evaluation({'present': True, 'unknown': None}, evaluator='checks',
            version=1, dataset='contract', synthetic=True)['evaluation_id'] == 'fixture-receipt'
    assert calls[0][1]['run_id'] == 'evaluation-run'
    assert calls[0][1]['checks'] == {'present': True, 'unknown': None}
    def refused(*args):
        raise ctl.ControlError(403, 'evaluation_scope_not_permitted')
    monkeypatch.setattr(rt._client, 'evaluation', refused)
    with pytest.raises(ctl.ControlError):
        rt.record_evaluation({'present': False}, evaluator='checks', version=1,
                             dataset='contract', synthetic=True, run='evaluation-run')
    rt.close()
    with pytest.raises(RuntimeError, match='closed'):
        rt.record_evaluation({'present': True}, evaluator='checks', version=1,
                             dataset='contract', synthetic=True, run='evaluation-run')

def test_cold_call_fetches_once_and_warm_calls_make_no_requests(cp, clock):
    rt = make(cp, clock)
    assert cp.requests() == 1 and cp.calls["/api/runtime/keys"] == 1
    one_call(rt)
    assert cp.calls["/api/runtime/policy"] == 1 and cp.requests() == 2
    for _ in range(25):
        one_call(rt)
    assert cp.requests() == 2  # warm: 0 control-plane requests
    rt.close()


def test_pinned_keys_make_no_key_request(cp, clock):
    rt = make(cp, clock, keys=cp.keys, iss="inst_test")
    one_call(rt)
    assert cp.requests() == 1 and cp.calls["/api/runtime/policy"] == 1


def test_refresh_at_half_the_ttl(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    clock.mono += 59
    rt._poll.next_at = float("inf")  # no epoch poll in this test
    rt.tick()
    assert cp.calls["/api/runtime/policy"] == 1
    clock.mono += 2  # past 60 s of 120
    rt.tick()
    assert cp.calls["/api/runtime/policy"] == 2
    st = rt.status()["bundles"][0]
    assert st["age_s"] == 0 and st["ttl_left_s"] == 120
    one_call(rt)
    assert cp.calls["/api/runtime/policy"] == 2


def test_epoch_move_refetches_and_a_bundle_older_than_the_poll_is_refused(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    rt.tick()  # the first poll
    assert cp.calls["/api/runtime/epoch"] == 1 and cp.calls["/api/runtime/policy"] == 1
    cp.auth_epoch = 2
    rt.tick()  # not due yet (15 s, jittered)
    assert cp.calls["/api/runtime/epoch"] == 1
    clock.mono += 19
    rt.tick()
    assert cp.calls["/api/runtime/epoch"] == 2 and cp.calls["/api/runtime/policy"] == 2
    assert rt.status()["bundles"][0]["auth_epoch"] == 2
    # a lagging replica serves an older bundle: refused, and the held one is dropped (the epoch moved past it)
    cp.policy_version, cp.bundle_epoch = 5, (2, 1)
    clock.mono += 19
    rt.tick()
    assert rt.status()["bundles"] == []
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"
    cp.bundle_epoch = None
    one_call(rt)
    assert rt.status()["bundles"][0]["policy_version"] == 5


def test_epoch_polls_and_own_policy_fetches_name_the_host(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    rt.tick()
    clock.mono += 19
    rt.tick()
    polls = [h for _, p, h in cp.log if p == "/api/runtime/epoch"]
    assert len(polls) == 2 and polls[0]["x-cc-host"] == polls[1]["x-cc-host"]  # the control plane limits per host
    fetch = [h for _, p, h in cp.log if p == "/api/runtime/policy"][0]
    assert 8 <= len(fetch["x-cc-host"]) <= 64 and fetch["x-cc-sdk"].startswith("python/")


def test_refused_refetch_drops_the_bundle_at_once(cp, clock):
    tok = cp.token()
    rt = make(cp, clock, token=tok)
    one_call(rt)
    rt.tick()
    cp.revoked.add(tok)
    cp.auth_epoch = 2
    clock.mono += 19
    rt.tick()
    assert rt.status()["bundles"] == []
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"


def test_placement_turned_off_drops_the_bundle_and_refuses_embedded_not_permitted(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    rt.tick()
    cp.placement, cp.auth_epoch = "proxy_only", 2
    clock.mono += 19
    rt.tick()
    assert rt.status()["bundles"] == []
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert (e.value.code, e.value.status) == ("embedded_not_permitted", 403)


def test_one_epoch_poll_per_credential_per_process(cp, clock):
    tok = cp.token()
    a, b = make(cp, clock, token=tok), make(cp, clock, token=tok)
    one_call(a)
    one_call(b)
    a.tick()
    b.tick()
    assert cp.calls["/api/runtime/epoch"] == 1
    c = make(cp, clock)  # another credential polls on its own
    c.tick()
    assert cp.calls["/api/runtime/epoch"] == 2


# ---- expiry on the monotonic clock ----

@pytest.mark.parametrize("skew", [3600, -3600])
def test_monotonic_expiry_whatever_the_wall_clock_does(cp, clock, skew):
    rt = make(cp, clock)
    one_call(rt)
    clock.wall += skew
    one_call(rt)  # the wall clock neither expires nor extends the bundle
    assert cp.calls["/api/runtime/policy"] == 1
    cp.down = True
    clock.mono += 119
    one_call(rt)  # still inside its life on the monotonic clock
    clock.mono += 2
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"  # expired, control plane down: refused, never ungoverned


def test_an_outage_keeps_the_bundle_until_it_expires(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    cp.down = True
    clock.mono += 70
    rt.tick()  # the refresh fails: kept
    one_call(rt)
    assert rt.status()["errors"].get("unreachable")
    clock.mono += 51
    rt.tick()
    assert rt.status()["bundles"] == []


def test_ttl_cap_shortens_the_bundle(cp, clock):
    rt = make(cp, clock, ttl_cap=30)
    one_call(rt)
    assert rt.status()["bundles"][0]["ttl_left_s"] == 30


# ---- disk cache ----

def test_disk_cache_is_reverified_and_shared_and_expired_files_are_ignored(cp, clock, tmp_path):
    tok = cp.token()
    d = tmp_path / "runtime"
    a = make(cp, clock, token=tok, disk_cache_dir=str(d))
    one_call(a)
    files = list(d.glob("bundle-*.json"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert tok not in text and cp.token_id(tok) not in files[0].name
    if os.name == "posix":
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
        assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    b = make(cp, clock, token=tok, disk_cache_dir=str(d))
    clock.mono += 30
    one_call(b)  # a second worker: no fetch
    assert cp.calls["/api/runtime/policy"] == 1
    assert b.status()["bundles"][0]["ttl_left_s"] == 90  # the fetch-time bound, not a fresh life
    # a tampered file is ignored (signature)
    data = json.loads(text)
    data["bundle"] = data["bundle"][:-6] + ("AAAAAA" if not data["bundle"].endswith("AAAAAA") else "BBBBBB")
    files[0].write_text(json.dumps(data), encoding="utf-8")
    c = make(cp, clock, token=tok, disk_cache_dir=str(d))
    one_call(c)
    assert cp.calls["/api/runtime/policy"] == 2  # fetched (and the good bundle written back)
    # a file past its fetch-time bound is ignored, whatever the wall clock says
    clock.mono += 121
    e = make(cp, clock, token=tok, disk_cache_dir=str(d))
    one_call(e)
    assert cp.calls["/api/runtime/policy"] == 3
    # a stored fetch time that does not match this boot's clock (a reboot, an edit) is ignored
    data = json.loads(files[0].read_text(encoding="utf-8"))
    data["fetched_mono"] = clock.mono + 1000
    files[0].write_text(json.dumps(data), encoding="utf-8")
    f = make(cp, clock, token=tok, disk_cache_dir=str(d))
    one_call(f)
    assert cp.calls["/api/runtime/policy"] == 4


def test_disk_cache_of_another_credential_is_not_used(cp, clock, tmp_path):
    d = tmp_path / "runtime"
    one_call(make(cp, clock, disk_cache_dir=str(d)))
    one_call(make(cp, clock, disk_cache_dir=str(d)))
    assert cp.calls["/api/runtime/policy"] == 2


# ---- leases ----

def budgeted(cp, limit=10_000_000, enforce="block"):
    cp.budget = {"limit_micros": limit, "warn_pct": 80, "enforce": enforce}


def test_a_budgeted_workspace_holds_a_lease_and_usage_names_it(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    assert cp.calls["/api/runtime/lease"] == 1
    lease = rt.status()["bundles"][0]["lease"]
    assert lease["state"] == "active" and lease["micros"] == 1_000_000
    one_call(rt)
    assert cp.calls["/api/runtime/lease"] == 1
    rt.close()
    usage = [r for r in cp.records if r["kind"] == "usage"]
    assert len(usage) == 2 and all(r.get("lease_id") in cp.leases for r in usage)
    assert cp.settled == list(cp.leases)  # settled on close


def test_lease_expiry_is_monotonic_and_a_missing_lease_refuses_budget_unavailable(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    first = list(cp.leases)
    clock.wall += 3600
    one_call(rt)
    assert cp.calls["/api/runtime/lease"] == 1
    cp.down = True
    clock.mono += 61
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert (e.value.code, e.value.status) == ("budget_unavailable", 503)
    cp.down = False
    clock.mono += 6
    one_call(rt)
    rt.tick()
    assert len(cp.leases) == 2 and first[0] in cp.settled  # the expired lease is settled (24 h correction)


def test_lease_refreshes_at_half_its_ttl(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    rt._poll.next_at = float("inf")
    clock.mono += 29
    rt.tick()
    assert cp.calls["/api/runtime/lease"] == 1
    clock.mono += 2
    rt.tick()
    assert len(cp.leases) == 2 and list(cp.leases)[0] in cp.settled


def debited(rt) -> int:
    held = next(iter(rt._held.values()))
    return held.runtime.lease_status(rt._wall())["verdict"]["debited_micros"]


def test_a_bundle_swap_keeps_the_lease_spend(cp, clock):
    budgeted(cp)
    cp.ttl_s = 40  # the bundle is refetched at 20 s, before the lease's refresh (30 s of 60)
    rt = make(cp, clock)
    one_call(rt)
    spent = debited(rt)
    assert spent > 0
    rt._poll.next_at = float("inf")
    clock.mono += 21
    rt.tick()
    assert cp.calls["/api/runtime/policy"] == 2 and cp.calls["/api/runtime/lease"] == 1
    assert debited(rt) == spent, "the new bundle's runtime starts from the lease's spend"
    one_call(rt)
    assert debited(rt) == 2 * spent


def test_an_exhausted_budget_refuses_like_the_proxy(cp, clock):
    budgeted(cp)
    cp.spent_micros = 10_000_000
    rt = make(cp, clock)
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "budget_exhausted" and e.value.body is not None  # the status is the core's (as the proxy)
    assert cp.calls["/api/runtime/lease"] == 1


def test_a_lease_for_another_workspace_is_never_installed(cp, clock, monkeypatch):
    budgeted(cp)
    real = cp._lease

    def other(caller, h, body):
        return real({**caller, "workspace": "ws_other"}, h, body)

    monkeypatch.setattr(cp, "_lease", other)
    rt = make(cp, clock)
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "budget_unavailable"
    assert rt.status()["errors"]["invalid_lease"] == 1


# ---- records ----

def test_records_are_uploaded_in_gzip_batches_bound_to_the_host(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    rt.tick()
    assert cp.calls["/api/runtime/records"] == 0  # not 2 s yet, under 200 records
    clock.mono += 2.5
    rt.tick()
    assert cp.calls["/api/runtime/records"] == 1
    method, path, h = [x for x in cp.log if x[1] == "/api/runtime/records"][0]
    assert h["content-encoding"] == "gzip" and h["x-cc-sdk"].startswith("python/")
    assert 8 <= len(h["x-cc-host"]) <= 64 and h["idempotency-key"]
    kinds = {r["kind"] for r in cp.records}
    assert {"usage", "decision", "step"} <= kinds
    assert rt.status()["queues"] == {"usage": 0, "telemetry": 0, "retry_batches": 0}


def test_a_failed_upload_is_retried_with_the_same_idempotency_key(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    cp.down = True
    clock.mono += 2.5
    rt.tick()
    assert rt.status()["queues"]["retry_batches"] == 1
    cp.down = False
    clock.mono += 100
    rt.tick()
    keys = [h["idempotency-key"] for _, p, h in cp.log if p == "/api/runtime/records"]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert rt.status()["queues"]["retry_batches"] == 0 and len(cp.batches) == 1


def test_usage_is_never_dropped_new_calls_refuse_when_its_queue_is_full(cp, clock, monkeypatch):
    monkeypatch.setattr(embedded, "USAGE_MAX", 2 * counted_per_call(cp, clock))
    rt = make(cp, clock)
    one_call(rt)
    cp.down = True
    one_call(rt)
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert (e.value.code, e.value.status) == ("records_backpressure", 503)
    assert usage_rows(rt) == 2


def test_agent_and_prompt_score_rows_count_toward_backpressure(cp, clock, monkeypatch):
    """The structure rows a call leaves (agent, prompt_score) wait in the telemetry queue; they count toward the
    records limit with the usage rows, so a host that cannot upload is refused before they grow without bound."""
    per_call = counted_per_call(cp, clock)
    assert per_call >= 2  # a usage row and at least one structure row
    monkeypatch.setattr(embedded, "USAGE_MAX", per_call)  # one call fills it: only usage rows would not
    rt = make(cp, clock)
    one_call(rt)
    cp.down = True
    kinds = [r.get("kind") for _, r in list(rt._usage) + list(rt._telemetry)]
    assert kinds.count("usage") == 1 and kinds.count("agent") + kinds.count("prompt_score") >= 1, kinds
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert (e.value.code, e.value.status) == ("records_backpressure", 503)


def test_telemetry_drops_the_oldest_and_counts_it(cp, clock, monkeypatch):
    monkeypatch.setattr(embedded, "TELEMETRY_MAX", 5)
    rt = make(cp, clock)
    one_call(rt)
    st = rt.status()
    assert st["queues"]["telemetry"] == 5 and st["records_dropped"] > 0 and usage_rows(rt) == 1


def test_no_content_is_uploaded(cp, clock):
    rt = make(cp, clock)
    secret_text = "please summarise the quarterly numbers for zebra-orchard"
    body = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                       "messages": [{"role": "user", "content": secret_text}]})
    reply = REPLY.replace('"hi"', '"zebra-orchard reply text"')
    one_call(rt, body, reply)
    rt.close()
    sent = b"".join(gzip.decompress(b["raw"]) if "raw" in b else json.dumps(b["records"]).encode()
                    for b in cp.batches)
    assert b"zebra-orchard" not in sent and b"quarterly" not in sent


# ---- acting_as, governed ----

def test_acting_as_fetches_the_persons_bundle_and_uploads_with_their_token(cp, clock):
    rt = make(cp, clock)
    person = cp.token("ann", "ws_fin")
    one_call(rt)
    with rt.acting_as(user_token=person, project="prj_team"):
        call = rt.begin(PATH, HEADERS, BODY)
        call.reply(200, REPLY)
        call.close()
    assert cp.calls["/api/runtime/policy"] == 2
    fetch = [h for _, p, h in cp.log if p == "/api/runtime/policy"][1]
    assert fetch["x-cc-user-token"] == person and "workspace" not in fetch
    st = rt.status()
    assert sorted(b["acting_as"] for b in st["bundles"]) == [False, True]
    assert person not in json.dumps(st)
    rt.close()
    users = [b for b in cp.batches if b["user"]]
    assert users and all(r.get("chain") == ["ann", "fin"] for b in users for r in b["records"] if "chain" in r)
    decision = [r for r in cp.records if r["kind"] == "decision" and r["chain"] == ["ann", "fin"]][0]
    summary = decision["summary"]
    summary = json.loads(summary) if isinstance(summary, str) else summary
    assert summary["identify"]["project"] == "prj_team"


def test_a_forged_user_token_never_finds_the_persons_held_bundle(cp, clock):
    rt = make(cp, clock)
    person = cp.token("ann", "ws_fin")
    with rt.acting_as(user_token=person):
        one_call(rt)
    tail = "A" * 6 if not person.endswith("A" * 6) else "B" * 6
    forged = person[:-6] + tail  # the same public id, another secret
    assert forged != person and ctl.token_id(forged) == cp.token_id(person)
    with rt.acting_as(user_token=forged):
        with pytest.raises(Refused) as e:
            rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable"
    assert cp.calls["/api/runtime/policy"] == 2  # the forged token had to show itself to the control plane
    with rt.acting_as(user_token=person):  # the person's own bundle is still held
        one_call(rt)
    assert cp.calls["/api/runtime/policy"] == 2
    assert person not in json.dumps(rt.status())


def test_principals_with_at_run_as_the_runtime_and_under_acting_as(cp, clock):
    rt = make(cp, clock, cp.token("qgclb@udry.ebidyea", "ws_fin"))
    person = cp.token("ofsbg.dqhyh@sapq.ogcppwh", "ws_fin")
    one_call(rt)
    with rt.acting_as(user_token=person):
        one_call(rt)
    rt.close()
    chains = {tuple(r["chain"]) for r in cp.records if r["kind"] == "usage"}
    assert chains == {("qgclb@udry.ebidyea",), ("ofsbg.dqhyh@sapq.ogcppwh", "qgclb@udry.ebidyea")}


def test_acting_as_follows_await_and_does_not_leak(cp, clock):
    rt = make(cp, clock)
    person = cp.token("ann", "ws_fin")

    async def inner():
        await asyncio.sleep(0)
        return embedded._ACTING.get().user_token_id

    async def main():
        with rt.acting_as(user_token=person):
            got = await inner()
        return got, embedded._ACTING.get().user_token_id

    assert asyncio.run(main()) == (cp.token_id(person), None)
    with pytest.raises(ValueError):
        rt.acting_as(user_token="not a token")


def test_governed_sets_the_project_for_sync_and_async_functions(cp, clock):
    rt = make(cp, clock)

    @rt.governed(project="prj_team")
    def sync_fn():
        return embedded._ACTING.get().project

    @rt.governed(project="prj_team")
    async def async_fn():
        return embedded._ACTING.get().project

    assert sync_fn() == "prj_team" and asyncio.run(async_fn()) == "prj_team"
    assert embedded._ACTING.get().project is None


def test_a_project_outside_the_bundle_is_refused(cp, clock):
    rt = make(cp, clock)
    with rt.acting_as(project="prj_not_mine"):
        with pytest.raises(Refused) as e:
            rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "project_not_permitted" and e.value.status == 403


# ---- the call sequence ----

def test_core_errors_are_refusals_never_forwards(cp, clock):
    rt = make(cp, clock)
    for path, body in (("/v1/unknown", BODY), (PATH, "not json"), (PATH, "[1, 2]")):
        with pytest.raises(Refused) as e:
            rt.begin(path, HEADERS, body)
        assert e.value.code and e.value.body is not None


def test_pre_then_compression_then_admit(cp, clock):
    cp.compression_level = 2
    seen = []

    def compressor(level):
        def squeeze(body):
            seen.append((level, json.loads(body)))
            return body.replace(b"hello there", b"hello")
        return squeeze

    rt = make(cp, clock, compressor=compressor)
    call = rt.begin(PATH, HEADERS, BODY)
    assert seen and seen[0][0] == 2
    assert json.loads(call.body)["messages"][0]["content"] == "hello"
    call.close()
    # OpenAI chat is not compressed (as the proxy)
    seen.clear()
    oa = json.dumps({"model": "gpt-4o", "messages": [{"role": "user", "content": "hello there"}]})
    rt.begin("/v1/chat/completions", HEADERS, oa).close()
    assert seen == []


def test_refusal_is_recorded_and_counted(cp, clock):
    rt = make(cp, clock)
    with rt.acting_as(project="prj_not_mine"):
        with pytest.raises(Refused):
            rt.begin(PATH, HEADERS, BODY)
    rt.close()
    outcomes = [r for r in cp.records if r["kind"] == "outcomes"]
    assert outcomes and any("project_not_permitted" in r["counts"] for r in outcomes)


# ---- credentials, URL rule, local mode ----

def test_service_principal_token_refreshes_at_two_thirds_of_its_life(cp, clock):
    cp.sp["app"] = ("s3cret-value", "fin", "ws_fin")
    rt = Runtime(cp.url, {"client_id": "app", "client_secret": "s3cret-value", "workspace": "ws_fin"}, "ws_fin",
                 transport=cp, clock=clock.m, wall=clock.w, background=False)
    one_call(rt)
    assert cp.calls["/oauth/token"] == 1
    clock.mono += 599
    rt._poll.next_at = float("inf")
    rt.tick()
    assert cp.calls["/oauth/token"] == 1
    clock.mono += 2
    rt.tick()
    assert cp.calls["/oauth/token"] == 2
    assert "s3cret-value" not in repr(rt._cred) and "s3cret-value" not in json.dumps(rt.status())


def test_url_rule(cp):
    tok = cp.token()
    for bad in ("http://cc.example.test", "ftp://x", "https://", "https://u:p@cc.example.test",
                "http://127.0.0.1:8080"):
        with pytest.raises(ValueError):
            Runtime(bad, tok, transport=cp, background=False, environ={})
    rt = Runtime("http://127.0.0.1:8080", tok, transport=cp, background=False,
                 environ={"CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"})
    assert rt._base == "http://127.0.0.1:8080"
    with pytest.raises(ValueError):
        Runtime("http://cc.example.test", tok, transport=cp, background=False,
                environ={"CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"})


def test_redirects_are_not_followed(cp):
    def redirecting(method, url, headers, body):
        return 302, {"location": "https://elsewhere.test/"}, b""

    client = ctl.ControlClient("https://cc.example.test", redirecting)
    with pytest.raises(ctl.ControlError) as e:
        client.keys()
    assert e.value.code == "redirect_refused"


def test_http_transport_timeouts():
    t = ctl.HttpTransport()
    assert (t.connect_timeout, t.read_timeout) == (5.0, 10.0)


def test_a_local_mode_dashboard_raises_runtime_shared_only(cp):
    cp.mode = "local"
    with pytest.raises(RuntimeError, match="runtime_shared_only"):
        Runtime(cp.url, cp.token(), transport=cp, background=False)


def test_local_mode_has_no_runtime(tmp_path):
    none = str(tmp_path / "missing.json")
    assert Runtime.from_env({}, settings=none, config=none) is None
    with pytest.raises(RuntimeError, match="runtime_credential_required"):
        Runtime.from_env({"CC_URL": "https://cc.example.test"}, settings=none, config=none)


def test_from_env_reads_the_login_files(cp, tmp_path):
    tok = cp.token()
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-Other: 1\nX-CC-Token: {tok}"}}))
    config = tmp_path / "cc.config.json"
    config.write_text(json.dumps({"runtime": {"url": cp.url, "iss": "inst_test", "key_pins": cp.keys}}))
    rt = Runtime.from_env({}, settings=str(settings), config=str(config), transport=cp, background=False)
    assert rt is not None and cp.requests() == 0  # pinned keys: nothing fetched at start
    one_call(rt)
    assert cp.calls["/api/runtime/policy"] == 1


def test_importing_the_package_does_not_import_the_runtime():
    code = ("import sys, context_compiler as c; assert 'context_compiler.embedded' not in sys.modules; "
            "assert 'anthropic' not in sys.modules and 'openai' not in sys.modules; "
            "assert c.embedded.Runtime is c.Runtime; from context_compiler import cc_wrap; print('ok')")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
                         cwd=str(Path(__file__).resolve().parents[1]))
    assert out.stdout.strip() == "ok", out.stderr[-2000:]


def test_the_background_thread_works_and_close_flushes(cp):
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp)
    one_call(rt)
    assert rt._thread is not None and rt._thread.is_alive()
    rt.close()
    assert not rt._thread.is_alive()
    assert any(r["kind"] == "usage" for r in cp.records)
    assert rt.status()["queues"] == {"usage": 0, "telemetry": 0, "retry_batches": 0}
    with pytest.raises(Refused):
        rt.begin(PATH, HEADERS, BODY)  # closed: refused, never ungoverned


# ---- fork safety ----

def test_fork_drops_the_lease_queues_and_host_and_keeps_the_bundle(cp, clock, monkeypatch):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    parent_host = rt._hosts["ws_fin"]
    parent_lease = list(cp.leases)[0]
    assert usage_rows(rt) == 1
    real = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real + 1)  # as a forked child sees it
    st = rt.status()
    rt._check_fork()
    st = rt.status()
    assert st["pid"] == real + 1 and st["queues"]["usage"] == 0 and st["queues"]["telemetry"] == 0
    assert st["bundles"][0]["lease"] is None and rt._thread is None
    policy = cp.calls["/api/runtime/policy"]
    one_call(rt)  # the bundle is re-opened locally, a new lease is granted for a new host
    assert cp.calls["/api/runtime/policy"] == policy
    assert rt._hosts["ws_fin"] != parent_host and len(cp.leases) == 2
    assert parent_lease not in cp.settled  # the parent's lease is the parent's


def test_record_uploads_carry_the_bundle_version(cp, clock):
    cp.policy_version = 7
    rt = make(cp, clock)
    person = cp.token("ann", "ws_fin")
    one_call(rt)
    cp.policy_version = 9
    with rt.acting_as(user_token=person):
        one_call(rt)
    rt.close()
    sent = {h.get("x-cc-user-token") is not None: h["x-cc-bundle-version"]
            for _, p, h in cp.log if p == "/api/runtime/records"}
    assert sent == {False: "7", True: "9"}


# ---- the run client (Task 13): the adapter's id or `client=`, resolved in Rust ----

def _client_of(rt, adapter):
    call = rt.begin(PATH, HEADERS, BODY, adapter=adapter)
    assert call.reply(200, REPLY)["ok"]
    call.close()
    recs = [r for _, r in rt._usage]
    # a root run_begin may exist only to carry the project; it has a client only when a valid label resolved
    begins = [r["client"] for r in recs if r["kind"] == "run_begin" and "client" in r]
    if any(r["kind"] == "run_begin" for r in recs):
        kinds = [r["kind"] for r in recs]
        assert kinds.index("run_begin") < kinds.index("usage")
    return begins


@pytest.mark.parametrize("arg, adapter, expect", [
    (None, "anthropic", ["embedded_sdk"]), ("My_Bot", "anthropic", ["my_bot"]), ("bad\x01label", "openai", ["embedded_sdk"]),
    ("x" * 33, None, ["embedded_sdk"]), (None, None, ["embedded_sdk"])])
def test_a_call_records_the_run_client(cp, clock, arg, adapter, expect):
    rt = make(cp, clock, client=arg)
    assert _client_of(rt, adapter) == expect  # never refused for a bad label


def test_the_run_client_reaches_the_control_plane(cp, clock):
    rt = make(cp, clock, client="my_bot")
    _client_of(rt, "anthropic")
    clock.mono += 2.5
    rt.tick()
    assert [r["client"] for r in cp.records if r["kind"] == "run_begin"] == ["my_bot"]


def test_run_begin_rows_do_not_count_toward_usage_backpressure(cp, clock, monkeypatch):
    monkeypatch.setattr(embedded, "USAGE_MAX", 2 * counted_per_call(cp, clock))
    rt = make(cp, clock, client="my_bot")
    one_call(rt)
    cp.down = True
    one_call(rt)  # 1 usage + 1 run_begin waiting: still under 2 usage rows
    assert [r["kind"] for _, r in rt._usage].count("usage") == 2
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "records_backpressure"


def test_set_client_never_raises_when_the_native_fails():
    from context_compiler import embedded_core

    class Boom:
        def set_client(self, *a):
            raise RuntimeError("native failure")

    embedded_core.Call(Boom()).set_client("x", "y")  # swallowed
    embedded_core.Call(None, "engine_error").set_client("x", None)


def test_from_env_accepts_the_client_argument(cp, clock, tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": f"X-CC-Token: {cp.token()}"}}))
    config = tmp_path / "cc.config.json"
    config.write_text(json.dumps({"runtime": {"url": cp.url}}))
    rt = Runtime.from_env({"CC_WORKSPACE": "ws_fin"}, settings=str(settings), config=str(config), transport=cp,
                          background=False, clock=clock.m, wall=clock.w, client="from_env_bot")
    assert _client_of(rt, "anthropic") == ["from_env_bot"]
