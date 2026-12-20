"""C3 R3 Task 11: fault and tamper tests for the Python embedded runtime against the fake control plane
(tests/fake_control_plane.py; bundles and leases signed and verified by the real Rust core).

Faults: control plane down from the start, down mid-run (pass until expiry, then refuse), slow (timeouts; the request
path never waits on a refresh), 5xx / redirect / http off loopback, the lease route down on a budgeted workspace
(budget_unavailable) and an unbudgeted one (pass), a full usage queue (records_backpressure), a missing binding or an
old contract (refuse), placement switched to proxy_only mid-run (refused within 15 s).

Tamper: a flipped byte, another install (iss), another credential (aud), a bundle re-used under another person's
acting_as, expired / future iat, an unknown or removed kid, a replayed lease, an edited or swapped disk cache file,
records naming another workspace / principal / run, revoked service principal and user tokens (EM11's bound).

Every refusal happens before any provider byte: `begin` raises Refused and nothing is forwarded."""
from __future__ import annotations

import gzip
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import ISS, SEED, FakeControlPlane  # noqa: E402

from context_compiler import embedded, embedded_core as ec, embedded_control as ctl  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402

PATH = "/v1/messages"
HEADERS = {"content-type": "application/json"}
BODY = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                   "messages": [{"role": "user", "content": "hello there"}]})
REPLY = json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                    "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 50, "output_tokens": 20}})
OTHER_SEED = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8="


class Clock:
    def __init__(self):
        self.mono = 10_000.0
        self.wall = time.time()

    def m(self) -> float:
        return self.mono

    def w(self) -> float:
        return self.wall


@pytest.fixture(autouse=True)
def fresh_polls():
    """Epoch polls are shared per (url, credential key) per process; a credential key reused across tests (a service
    principal's) must not inherit another test's poll schedule."""
    embedded._POLLS.clear()
    yield
    embedded._POLLS.clear()


@pytest.fixture
def cp():
    return FakeControlPlane()


@pytest.fixture
def clock():
    return Clock()


def make(cp, clock, token=None, **kw) -> Runtime:
    kw.setdefault("background", False)
    return Runtime(cp.url, token or cp.token(), "ws_fin", transport=cp, clock=clock.m, wall=clock.w, **kw)


def one_call(rt, body=BODY, reply=REPLY):
    call = rt.begin(PATH, HEADERS, body)
    out = call.reply(200, reply)
    assert out["ok"] and out["refuse"] is None, out
    call.close()
    return call


def refused(rt, code=None) -> Refused:
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    if code is not None:
        assert e.value.code == code, (e.value.code, rt.status()["errors"])
    return e.value


def budgeted(cp, limit=10_000_000, enforce="block"):
    cp.budget = {"limit_micros": limit, "warn_pct": 80, "enforce": enforce}


def worst_jitter(monkeypatch):
    """Every jittered delay at its longest (the bound must hold for the worst draw)."""
    monkeypatch.setattr(embedded.random, "uniform", lambda a, b: max(a, b))


def flip(token: str, at: float = 0.5) -> str:
    i = int(len(token) * at)
    while token[i] == ".":
        i += 1
    return token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1:]


# ---- faults ----------------------------------------------------------------------------------------------------

def test_control_plane_down_from_the_start_refuses_policy_unavailable(cp, clock):
    cp.down = True
    rt = make(cp, clock)  # the key fetch fails: the runtime starts, every call refuses
    r = refused(rt, "policy_unavailable")
    assert r.status == 503
    assert rt.status()["bundles"] == []
    rt.close()


def test_down_mid_run_passes_until_expiry_then_refuses(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    cp.down = True
    for step in (30, 30, 30, 29):
        clock.mono += step
        rt.tick()  # refreshes fail: the bundle is kept while it lives
        one_call(rt)
    clock.mono += 2  # 121 s after the fetch
    refused(rt, "policy_unavailable")
    rt.tick()
    assert rt.status()["bundles"] == []
    assert rt.status()["errors"]["unreachable"] >= 1


def _silent_server():
    """A loopback server that accepts connections and never answers."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    conns = []
    stop = threading.Event()

    def accept():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
                conns.append(c)
            except OSError:
                continue

    t = threading.Thread(target=accept, daemon=True)
    t.start()

    def close():
        stop.set()
        t.join(1)
        for c in conns:
            c.close()
        srv.close()
    return srv.getsockname()[1], close


def test_a_slow_control_plane_times_out_and_refuses(cp):
    port, close = _silent_server()
    try:
        rt = Runtime(f"http://127.0.0.1:{port}", cp.token(), "ws_fin", keys=cp.keys, iss=ISS, background=False,
                     transport=ctl.HttpTransport(connect_timeout=0.5, read_timeout=0.5),
                     environ={"CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"})
        t0 = time.monotonic()
        refused(rt, "policy_unavailable")
        assert time.monotonic() - t0 < 3.0  # the read timeout, not a hang
        assert rt.status()["errors"]["unreachable"] == 1
    finally:
        close()
    assert (ctl.CONNECT_TIMEOUT_S, ctl.READ_TIMEOUT_S) == (5.0, 10.0)


def test_a_slow_refresh_never_holds_up_the_request_path(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    rt._poll.next_at = float("inf")
    clock.mono += 61  # the refresh is due
    cp.broken["/api/runtime/policy"] = ("slow", 1.5)
    worker = threading.Thread(target=rt.tick)
    worker.start()
    time.sleep(0.2)  # the refresh is waiting on the control plane
    t0 = time.monotonic()
    for _ in range(5):
        one_call(rt)
    assert time.monotonic() - t0 < 0.5
    worker.join(5)
    assert cp.calls["/api/runtime/policy"] == 2


@pytest.mark.parametrize("status,error", [(500, "upstream_error"), (503, "upstream_error"), (302, "redirect_refused"),
                                          (307, "redirect_refused")])
def test_5xx_and_redirects_refuse_policy_unavailable(cp, clock, status, error):
    rt = make(cp, clock)
    cp.broken["/api/runtime/policy"] = status
    r = refused(rt, "policy_unavailable")
    assert r.status == 503 and r.definite is False
    assert rt.status()["errors"][error] == 1
    del cp.broken["/api/runtime/policy"]
    one_call(rt)  # an outage, not a verdict: the next call fetches


def test_http_off_loopback_is_refused(cp):
    for url in ("http://cc.example.test", "http://10.0.0.5:8080", "http://[::2]:80"):
        with pytest.raises(ValueError, match="runtime_url_invalid"):
            Runtime(url, cp.token(), transport=cp, background=False,
                    environ={"CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1"})


def test_lease_route_down_refuses_a_budgeted_workspace_and_passes_an_unbudgeted_one(cp, clock):
    cp.broken["/api/runtime/lease"] = "down"
    one_call(make(cp, clock))  # no budget: no lease needed
    assert cp.calls["/api/runtime/lease"] == 0
    budgeted(cp)
    rt = make(cp, clock)
    r = refused(rt, "budget_unavailable")
    assert r.status == 503
    cp.broken["/api/runtime/lease"] = 503
    clock.mono += 6
    refused(rt, "budget_unavailable")
    del cp.broken["/api/runtime/lease"]
    clock.mono += 6
    one_call(rt)


def counted_per_call(cp, clock):
    """Rows one call leaves that count toward the records limit (usage, agent, prompt_score)."""
    rt = make(cp, clock)
    one_call(rt)
    return sum(1 for _, r in list(rt._usage) + list(rt._telemetry) if r.get("kind") in ("usage", "agent", "prompt_score"))


def test_a_full_usage_queue_refuses_new_calls(cp, clock, monkeypatch):
    monkeypatch.setattr(embedded, "USAGE_MAX", 3 * counted_per_call(cp, clock))
    rt = make(cp, clock)
    cp.broken["/api/runtime/records"] = 503
    for _ in range(3):
        one_call(rt)
    clock.mono += 3
    rt.tick()  # the upload fails: usage waits in a retry batch and still counts
    assert rt.status()["queues"]["retry_batches"] == 1
    r = refused(rt, "records_backpressure")
    assert r.status == 503
    del cp.broken["/api/runtime/records"]
    clock.mono += 120
    rt.tick()
    one_call(rt)


def test_a_missing_binding_or_an_old_contract_refuses(cp, clock, monkeypatch):
    from context_compiler import _core
    monkeypatch.setattr(ec, "_SUPPORTED", False)
    with pytest.raises(RuntimeError, match="unsupported_core"):
        make(cp, clock)
    monkeypatch.setattr(ec, "_SUPPORTED", True)
    rt = make(cp, clock)
    real_open = ec.open_runtime

    def without_binding(*a, **kw):  # the binding goes away under a running runtime
        monkeypatch.setattr(ec, "_SUPPORTED", False)
        try:
            return real_open(*a, **kw)
        finally:
            monkeypatch.setattr(ec, "_SUPPORTED", True)

    monkeypatch.setattr(ec, "open_runtime", without_binding)
    refused(rt, "invalid_bundle")
    assert rt.status()["errors"]["unsupported_core"] == 1
    monkeypatch.setattr(ec, "open_runtime", real_open)
    # a core answering only older identity contracts does not speak the runtime's
    monkeypatch.delenv("CC_CORE_STRICT", raising=False)
    monkeypatch.setattr(_core, "identity_contracts", lambda: [1, 2, 3])
    assert ec._handshake() is False
    monkeypatch.setenv("CC_CORE_STRICT", "1")
    with pytest.raises(ImportError):
        ec._handshake()
    # a bundle of an unknown format version is not opened
    monkeypatch.undo()
    cp.bundle_fields = {"v": 2}
    refused(make(cp, clock), "invalid_bundle")


def test_placement_switched_to_proxy_only_is_refused_within_15_s(cp, clock, monkeypatch):
    worst_jitter(monkeypatch)
    rt = make(cp, clock)
    one_call(rt)
    rt.tick()  # a poll at t0
    cp.placement, cp.auth_epoch = "proxy_only", 2  # flipped right after it
    clock.mono += 14.9
    rt.tick()
    one_call(rt)
    clock.mono += 0.1  # 15 s after the flip
    rt.tick()
    r = refused(rt, "embedded_not_permitted")
    assert r.status == 403


# ---- tamper: bundles -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("at", [0.1, 0.5, 0.97])
def test_a_flipped_byte_is_refused(cp, clock, at):
    cp.tamper = lambda t: flip(t, at)
    rt = make(cp, clock)
    refused(rt, "invalid_bundle")
    assert rt.status()["bundles"] == []


@pytest.mark.parametrize("fields,why", [({"iss": "inst_other"}, "wrong_issuer"),
                                        ({"aud": ["tok_someone_else"]}, "wrong_audience"),
                                        ({"iat": "past"}, "bundle_expired"),
                                        ({"iat": "future"}, "bundle_expired")])
def test_another_install_another_credential_or_an_expired_bundle_is_refused(cp, clock, fields, why):
    if "iat" in fields:
        fields = {"iat": int(cp.now()) + (-400 if fields["iat"] == "past" else 400)}
    cp.bundle_fields = fields
    rt = make(cp, clock)
    refused(rt, "invalid_bundle")
    assert rt.status()["errors"].get(why) == 1, rt.status()["errors"]


def test_audience_is_an_exact_set(cp, clock):
    tok = cp.token()
    cp.bundle_fields = {"aud": [cp.token_id(tok), "tok_extra"]}
    refused(make(cp, clock, token=tok), "invalid_bundle")


def test_a_bundle_reused_for_another_person_under_acting_as_is_refused(cp, clock):
    rt = make(cp, clock)
    bob, ann = cp.token("bob", "ws_fin"), cp.token("ann", "ws_fin")
    with rt.acting_as(user_token=bob):
        one_call(rt)
    bobs = cp.served[-1]
    cp.tamper = lambda t: bobs  # the control plane (or a relay) hands ann's call bob's bundle
    with rt.acting_as(user_token=ann):
        refused(rt, "invalid_bundle")
    assert rt.status()["errors"]["wrong_audience"] == 1
    # and the runtime's own bundle cannot stand in for a person's either
    cp.tamper = None
    one_call(rt)
    own = cp.served[-1]
    cp.tamper = lambda t: own
    with rt.acting_as(user_token=ann):
        refused(rt, "invalid_bundle")


def test_an_unknown_kid_is_refused_after_one_key_refetch(cp, clock):
    cp.sign_seed = OTHER_SEED
    rt = make(cp, clock)
    refused(rt, "invalid_bundle")
    assert cp.calls["/api/runtime/keys"] == 2 and rt.status()["errors"]["unknown_key"] >= 1
    pinned = make(cp, clock, keys=cp.keys, iss=ISS)
    keys = cp.calls["/api/runtime/keys"]
    refused(pinned, "invalid_bundle")
    assert cp.calls["/api/runtime/keys"] == keys  # pinned keys are never refetched


def test_a_removed_kid_is_refused_after_a_rotation(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    new = FakeControlPlane.key_of(OTHER_SEED)
    cp.published, cp.sign_seed = [new], OTHER_SEED  # rotated: the old key is removed
    cp.auth_epoch = 2
    clock.mono += 61
    rt.tick()  # refetch: unknown kid -> the live keys are fetched -> the new key verifies
    one_call(rt)
    assert rt._keys == [new]
    cp.sign_seed = None  # a bundle signed with the removed key
    cp.auth_epoch = 3
    clock.mono += 61
    rt.tick()
    assert rt.status()["bundles"] == []
    refused(rt, "invalid_bundle")
    fresh = make(cp, clock)  # a new process never trusted the removed key
    refused(fresh, "invalid_bundle")


def test_an_older_epoch_bundle_is_refused(cp, clock):
    rt = make(cp, clock)
    one_call(rt)
    cp.auth_epoch = 3
    rt.tick()
    cp.bundle_epoch = (2, 1)
    clock.mono += 121
    refused(rt, "policy_unavailable")
    assert rt.status()["errors"]["bundle_older_than_epoch"] == 1


# ---- tamper: leases --------------------------------------------------------------------------------------------

def test_a_replayed_lease_cannot_outlive_its_signed_life(cp, clock):
    budgeted(cp)
    tok = cp.token()
    a = make(cp, clock, token=tok)
    one_call(a)
    a_lease = cp.served_leases[-1]
    # a second process of the same credential is handed A's lease 40 s later: it lives only what is left of it
    cp.lease_tamper = lambda t: a_lease
    t0 = time.time()
    cp.now = lambda: t0 + 40
    b = make(cp, clock, token=tok)
    one_call(b)
    left = b.status()["bundles"][0]["lease"]["ttl_left_s"]
    assert left <= 20.5
    # handed it after its life: refused, the call refuses budget_unavailable
    cp.now = lambda: t0 + 61
    c = make(cp, clock, token=tok)
    refused(c, "budget_unavailable")
    assert c.status()["errors"].get("bundle_expired") == 1


def test_a_tampered_or_foreign_lease_is_never_installed(cp, clock):
    budgeted(cp)
    cp.lease_tamper = flip
    refused(make(cp, clock), "budget_unavailable")
    cp.lease_tamper = None
    cp.sign_seed = OTHER_SEED  # leases (and bundles) from another signer
    refused(make(cp, clock, keys=FakeControlPlane().keys, iss=ISS), "invalid_bundle")


# ---- tamper: the disk cache ------------------------------------------------------------------------------------

def test_an_edited_disk_cache_file_can_neither_widen_nor_extend(cp, clock, tmp_path):
    tok = cp.token()
    d = tmp_path / "runtime"
    one_call(make(cp, clock, token=tok, disk_cache_dir=str(d)))
    [f] = list(d.glob("bundle-*.json"))
    good = json.loads(f.read_text(encoding="utf-8"))
    # a longer stored life: the verified (signed) ttl still bounds it
    f.write_text(json.dumps({**good, "ttl_s": 100_000}), encoding="utf-8")
    clock.mono += 100
    b = make(cp, clock, token=tok, disk_cache_dir=str(d))
    one_call(b)
    assert cp.calls["/api/runtime/policy"] == 1 and b.status()["bundles"][0]["ttl_left_s"] == 20
    clock.mono += 21
    one_call(make(cp, clock, token=tok, disk_cache_dir=str(d)))
    assert cp.calls["/api/runtime/policy"] == 2  # past the signed life: ignored, fetched
    # an edited payload (widened facts) does not verify
    good = json.loads(f.read_text(encoding="utf-8"))
    f.write_text(json.dumps({**good, "bundle": flip(good["bundle"], 0.5)}), encoding="utf-8")
    one_call(make(cp, clock, token=tok, disk_cache_dir=str(d)))
    assert cp.calls["/api/runtime/policy"] == 3
    # another credential's file copied over this credential's name: its audience does not match
    other = cp.token()
    one_call(make(cp, clock, token=other, disk_cache_dir=str(tmp_path / "other")))
    [g] = list((tmp_path / "other").glob("bundle-*.json"))
    f.write_text(g.read_text(encoding="utf-8"), encoding="utf-8")
    one_call(make(cp, clock, token=tok, disk_cache_dir=str(d)))
    assert cp.calls["/api/runtime/policy"] == 5


# ---- tamper: records -------------------------------------------------------------------------------------------

def _upload(cp, tok, records, user=None):
    client = ctl.ControlClient(cp.url, cp, "python/0", "test")
    gz = gzip.compress(json.dumps(records).encode())
    return client.records(tok, user, client.host_headers("host_" + os.urandom(6).hex()), os.urandom(8).hex(), gz)


def test_records_naming_another_workspace_principal_or_chain_are_refused(cp, clock):
    tok = cp.token()
    rt = make(cp, clock, token=tok)
    one_call(rt)
    rt.close()
    usage = next(r for r in cp.records if r["kind"] == "usage")
    accepted = len(cp.records)
    forged = [{**usage, "request_id": "r1", "workspace": "ws_other"},
              {**usage, "request_id": "r2", "principal": "bob"},
              {**usage, "request_id": "r3", "chain": ["bob"]},
              {**usage, "request_id": "r4", "org": "org_other"}]
    out = _upload(cp, tok, forged)
    assert out["accepted"] == 0 and out["refused"] == 4
    assert {r["code"] for r in out["refusals"]} == {"record_scope_mismatch"}
    assert len(cp.records) == accepted
    # a person's chain without the person's token on the upload is refused too
    out = _upload(cp, tok, [{**usage, "request_id": "r5", "chain": ["ann", "fin"]}])
    assert out["refused"] == 1


def test_no_content_reaches_an_upload_even_on_refusals_and_acting_as(cp, clock):
    rt = make(cp, clock)
    ann = cp.token("ann", "ws_fin")
    marker = "zebra-orchard-7731"
    body = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                       "messages": [{"role": "user", "content": f"{marker} numbers"}]})
    with rt.acting_as(user_token=ann):
        one_call(rt, body, REPLY.replace('"hi"', f'"{marker} reply"'))
    with rt.acting_as(project="prj_not_mine"):
        with pytest.raises(Refused):
            rt.begin(PATH, HEADERS, body)
    rt.close()
    sent = json.dumps([b["records"] for b in cp.batches])
    assert cp.batches and marker not in sent and ann not in sent


# ---- revocation (EM11's bound) ---------------------------------------------------------------------------------

def test_a_revoked_user_token_stops_within_15_s(cp, clock, monkeypatch):
    worst_jitter(monkeypatch)
    rt = make(cp, clock)
    ann = cp.token("ann", "ws_fin")
    with rt.acting_as(user_token=ann):
        one_call(rt)
    rt.tick()
    cp.revoked.add(ann)
    cp.auth_epoch += 1  # a revocation withdraws (moves the epoch)
    clock.mono += 15
    rt.tick()
    with rt.acting_as(user_token=ann):
        refused(rt, "policy_unavailable")
    one_call(rt)  # the runtime's own principal is unaffected


def test_a_revoked_service_principal_token_stops_within_15_s(cp, clock, monkeypatch):
    worst_jitter(monkeypatch)
    cp.sp["app"] = ("s3cret-value", "fin", "ws_fin")
    rt = Runtime(cp.url, {"client_id": "app", "client_secret": "s3cret-value", "workspace": "ws_fin"}, "ws_fin",
                 transport=cp, clock=clock.m, wall=clock.w, background=False)
    one_call(rt)
    rt.tick()
    cp.revoked.update(cp.tokens)  # the SP's token is revoked (and its secret rotated: no new token)
    cp.sp.clear()
    clock.mono += 15
    rt.tick()  # the poll is refused 401: every held bundle is refetched, refused, dropped
    assert rt.status()["bundles"] == []
    refused(rt, "policy_unavailable")


def test_revocation_while_unreachable_is_bound_by_the_bundle_ttl(cp, clock):
    tok = cp.token()
    rt = make(cp, clock, token=tok)
    one_call(rt)
    cp.revoked.add(tok)
    cp.down = True
    clock.mono += 119
    rt.tick()
    one_call(rt)  # unreachable: the bundle lives out its TTL
    clock.mono += 1
    refused(rt, "policy_unavailable")
    cp.down = False
    clock.mono += 10
    refused(rt, "policy_unavailable")  # reachable again: the revoked token gets nothing


# ---- the disk cache's permissions (EM12) -----------------------------------------------------------------------

def test_the_disk_cache_is_owner_only_on_every_platform(cp, clock, tmp_path):
    d = tmp_path / "runtime"
    one_call(make(cp, clock, disk_cache_dir=str(d)))
    [f] = list(d.glob("bundle-*.json"))
    if os.name == "posix":
        import stat
        assert stat.S_IMODE(d.stat().st_mode) == 0o700 and stat.S_IMODE(f.stat().st_mode) == 0o600
        return
    import subprocess
    for target in (d, f):
        out = subprocess.run(["icacls", str(target)], capture_output=True, text=True, check=True).stdout
        aces = [line.strip() for line in out.splitlines()[:-2] if line.strip()]
        aces[0] = aces[0][len(str(target)):].strip()
        assert len(aces) == 1, aces  # exactly one entry: this user, full control, nothing inherited
        assert "(I)" not in aces[0] and "(F)" in aces[0]
        assert not any(w in aces[0] for w in ("Everyone", "Users", "Authenticated", "SYSTEM", "Administrators"))


def test_the_disk_cache_is_not_written_when_its_permissions_cannot_be_set(cp, clock, tmp_path, monkeypatch):
    d = tmp_path / "runtime"
    monkeypatch.setattr(embedded, "_restrict", lambda path, is_dir: False)
    rt = make(cp, clock, disk_cache_dir=str(d))
    one_call(rt)  # the call is unaffected: only the cache is skipped
    assert list(d.glob("*")) == [] and rt.status()["errors"]["disk_cache_acl"] == 1


# ---- fork safety (EM30): a real fork ---------------------------------------------------------------------------

@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is POSIX only (Windows has no fork); this runs on Linux CI")
def test_a_real_fork_gives_the_child_no_lease_queue_thread_or_host_of_the_parent(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    parent_host, parent_lease = rt._hosts["ws_fin"], list(cp.leases)[0]
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:  # the child: os.register_at_fork already reset the runtime
        out = {}
        try:
            st = rt.status()
            out.update(pid_ok=st["pid"] == os.getpid(), usage=st["queues"]["usage"],
                       lease=st["bundles"][0]["lease"] if st["bundles"] else "no bundle", no_thread=rt._thread is None)
            policy = cp.calls["/api/runtime/policy"]
            one_call(rt)  # works at once: the bundle is re-opened locally, a lease granted for a new host
            out.update(no_fetch=cp.calls["/api/runtime/policy"] == policy, new_host=rt._hosts["ws_fin"] != parent_host,
                       leases=len(cp.leases), parent_settled=parent_lease in cp.settled)
        except BaseException as e:  # noqa: BLE001 - reported to the parent
            out["error"] = repr(e)
        finally:
            os.write(w, json.dumps(out).encode())
            os.close(w)
            os._exit(0)
    os.close(w)
    chunks = []
    while True:
        b = os.read(r, 65536)
        if not b:
            break
        chunks.append(b)
    os.close(r)
    _, status = os.waitpid(pid, 0)
    child = json.loads(b"".join(chunks))
    assert status == 0 and "error" not in child, child
    assert child == {"pid_ok": True, "usage": 0, "lease": None, "no_thread": True, "no_fetch": True, "new_host": True,
                     "leases": 2, "parent_settled": False}
    # the parent keeps its own lease, queue and host
    st = rt.status()
    assert st["queues"]["usage"] == 1 and st["bundles"][0]["lease"] is not None and rt._hosts["ws_fin"] == parent_host


# ---- settlement order (found by the multi-process budget test) ------------------------------------------------


def test_a_lease_is_settled_only_after_the_usage_naming_it_is_uploaded(cp, clock, monkeypatch):
    """Settling releases the lease's unused reservation; usage still queued would then be counted nowhere and other
    hosts and proxy replicas could spend it again. So the usage goes first, and a lease whose usage cannot be sent
    stays unsettled (it expires and is charged in full: over-count, never under)."""
    order = []
    real_lease, real_records = cp._lease, cp._records

    def lease(caller, h, body):
        order.append(("settle", body.get("lease_id")) if body.get("op") == "settle" else ("grant", None))
        return real_lease(caller, h, body)

    def records(caller, h, body):
        out = real_records(caller, h, body)
        if out[0] == 200:
            order.append(("records", tuple(sorted({r.get("lease_id") for r in json.loads(gzip.decompress(body))
                                                   if r.get("kind") == "usage"}))))
        return out

    monkeypatch.setattr(cp, "_lease", lease)
    monkeypatch.setattr(cp, "_records", records)
    budgeted(cp)
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    one_call(rt)
    first = list(cp.leases)[0]
    clock.mono += 31  # the lease refreshes at half its TTL; the usage is under 2 s old in a busy host's terms
    rt._last_upload = clock.mono  # (no upload is due by the clock)
    rt.tick()
    assert ("settle", first) in order, order
    assert order.index(("records", (first,))) < order.index(("settle", first)), order
    # the usage cannot be sent: the lease is not settled
    one_call(rt)
    second = rt._held[""].lease.lease_id
    cp.broken["/api/runtime/records"] = 503
    clock.mono += 31
    rt._last_upload = clock.mono
    rt.tick()
    assert ("settle", second) not in order and second not in cp.settled
    rt.close()  # still unsendable at close: left to expire (charged in full), never settled early
    assert second not in cp.settled


# ---- final review: poison batches, open calls, single-flight grants, retries ------------------------------------


def _usage_leases(batches) -> set:
    return {r.get("lease_id") for b in batches for r in b["records"] if r.get("kind") == "usage"}


def test_a_refused_batch_of_one_person_never_blocks_another_persons(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    ann, bob = cp.token("ann", "ws_fin"), cp.token("bob", "ws_fin")
    for who in (ann, bob):
        with rt.acting_as(user_token=who):
            one_call(rt)
    ann_lease = rt._held[rt._key(embedded._Acting(ann, cp.token_id(ann)))].lease.lease_id
    bob_lease = rt._held[rt._key(embedded._Acting(bob, cp.token_id(bob)))].lease.lease_id
    cp.revoked.add(ann)  # ann's batch is refused 401 from now on: a definite no
    clock.mono += 2.5
    rt.tick()
    st = rt.status()
    assert st["queues"]["retry_batches"] == 0 and st["batches_dropped"] == 1 and st["records_refused"] > 0
    assert bob_lease in _usage_leases(cp.batches) and ann_lease not in _usage_leases(cp.batches)
    before = cp.calls["/api/runtime/records"]
    clock.mono += 100
    rt.tick()
    assert cp.calls["/api/runtime/records"] == before  # never retried
    rt.close()
    assert bob_lease in cp.settled
    assert ann_lease not in cp.settled  # its usage was never recorded: left to expire, charged in full


def test_a_lease_is_not_settled_while_a_call_admitted_on_it_is_open(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    call = rt.begin(PATH, HEADERS, BODY)
    first = rt._held[""].lease.lease_id
    clock.mono += 31  # the lease is replaced at half its life
    rt.tick()
    assert len(cp.leases) == 2 and first not in cp.settled  # the open call's usage is still to come
    assert call.reply(200, REPLY)["ok"]
    call.close()
    clock.mono += 2.5
    rt.tick()
    assert first in _usage_leases(cp.batches) and first in cp.settled


def test_close_waits_for_a_call_still_open_on_another_thread(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    started = threading.Event()

    def work():
        call = rt.begin(PATH, HEADERS, BODY)
        started.set()
        time.sleep(0.3)
        call.reply(200, REPLY)
        call.close()

    t = threading.Thread(target=work)
    t.start()
    assert started.wait(5)
    lease = rt._held[""].lease.lease_id
    rt.close()
    t.join(5)
    assert lease in _usage_leases(cp.batches) and lease in cp.settled


def test_a_failed_upload_during_close_is_retried_within_the_bound(cp, clock, monkeypatch):
    rt = make(cp, clock)
    one_call(rt)
    real = cp._records
    fails = [2]

    def flaky(caller, h, body):
        if fails[0] > 0:
            fails[0] -= 1
            return cp._answer(503, {"error": "upstream_error"})
        return real(caller, h, body)

    monkeypatch.setattr(cp, "_records", flaky)
    rt.close()
    assert any(r["kind"] == "usage" for r in cp.records)


def test_concurrent_first_calls_share_one_grant(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    rt._bundle(embedded._ACTING.get())  # the bundle first, so the threads race on the lease only
    cp.broken["/api/runtime/lease"] = ("slow", 0.4)
    out, errors = [], []

    def go():
        try:
            call = rt.begin(PATH, HEADERS, BODY)
            call.reply(200, REPLY)
            call.close()
            out.append(call)
        except Refused as e:
            errors.append(e.code)

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert errors == [] and len(out) == 4
    assert cp.calls["/api/runtime/lease"] == 1 and len(cp.leases) == 1


def test_a_grant_honours_retry_after(cp, clock, monkeypatch):
    budgeted(cp)
    real = cp._lease
    monkeypatch.setattr(cp, "_lease", lambda caller, h, body: (429, {"retry-after": "30"}, b'{"error": "rate_limited"}'))
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    refused(rt, "budget_unavailable")
    assert cp.calls["/api/runtime/lease"] == 1
    monkeypatch.setattr(cp, "_lease", real)
    clock.mono += 6
    refused(rt, "budget_unavailable")
    rt.tick()
    assert cp.calls["/api/runtime/lease"] == 1  # neither a call nor the tick asks before Retry-After
    clock.mono += 25
    one_call(rt)
    assert cp.calls["/api/runtime/lease"] == 2


def test_a_settlement_is_retried_after_an_outage(cp, clock, monkeypatch):
    budgeted(cp)
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    one_call(rt)
    first = rt._held[""].lease.lease_id
    real = cp._lease
    fails = [1]

    def flaky(caller, h, body):
        if body.get("op") == "settle" and fails[0] > 0:
            fails[0] -= 1
            return cp._answer(503, {"error": "upstream_error"})
        return real(caller, h, body)

    monkeypatch.setattr(cp, "_lease", flaky)
    clock.mono += 31
    rt._last_upload = clock.mono
    rt.tick()  # replaced: the usage goes up, the settlement meets the outage
    assert first not in cp.settled and fails == [0]
    clock.mono += 5
    rt.tick()
    assert first in cp.settled


# ---- round 2 ----


def test_a_call_racing_close_is_refused_and_close_clears_the_native_lease(cp, clock, monkeypatch):
    budgeted(cp)
    rt = make(cp, clock)
    one_call(rt)
    held = rt._held[""]
    real = held.runtime.call

    def call_then_closed(*a, **kw):  # close() runs between begin's first check and the open-call count
        rt._closed = True
        return real(*a, **kw)

    monkeypatch.setattr(held.runtime, "call", call_then_closed)
    with pytest.raises(Refused) as e:
        rt.begin(PATH, HEADERS, BODY)
    assert e.value.code == "policy_unavailable" and not rt._open
    rt._closed = False
    monkeypatch.setattr(held.runtime, "call", real)
    rt.close()
    assert held.runtime.lease_status(clock.w())["verdict"] is None  # the native lease is cleared too


def test_the_runtime_s_own_401_on_upload_is_an_outage_not_a_drop(cp, clock):
    tok = cp.token()
    rt = make(cp, clock, tok)
    rt._poll.next_at = float("inf")
    one_call(rt)
    cp.revoked.add(tok)  # the runtime's own credential refused (rotated, briefly invalid): keep the usage
    clock.mono += 2.5
    rt.tick()
    st = rt.status()
    assert st["queues"]["retry_batches"] == 1 and st["batches_dropped"] == 0
    cp.revoked.discard(tok)
    clock.mono += 100
    rt.tick()
    assert rt.status()["queues"]["retry_batches"] == 0
    assert any(r["kind"] == "usage" for r in cp.records)


def test_a_usage_record_refused_inside_an_accepted_batch_leaves_its_lease_unsettled(cp, clock, monkeypatch):
    budgeted(cp)
    rt = make(cp, clock)
    rt._poll.next_at = float("inf")
    one_call(rt)
    first = rt._held[""].lease.lease_id

    def refuse_usage(caller, h, body):
        batch = json.loads(gzip.decompress(body))
        refusals = [{"index": i, "code": "invalid_field"} for i, r in enumerate(batch) if r.get("kind") == "usage"]
        return cp._answer(200, {"accepted": len(batch) - len(refusals), "refused": len(refusals), "refusals": refusals})

    monkeypatch.setattr(cp, "_records", refuse_usage)
    clock.mono += 31  # replaced: its usage goes up and is refused record by record
    rt._last_upload = clock.mono
    rt.tick()
    rt.close()
    assert first not in cp.settled  # spend that was never recorded is never released: charged in full at expiry


def test_the_tick_never_waits_for_a_grant_in_flight(cp, clock, monkeypatch):
    monkeypatch.setattr(embedded, "LEASE_WAIT_S", 30.0)
    budgeted(cp)
    rt = make(cp, clock)
    held = rt._bundle(embedded._ACTING.get())
    held.granting = threading.Event()  # another thread's grant, in flight and never ending
    held.next_grant_at = 0.0
    t0 = time.monotonic()
    rt.tick()
    assert time.monotonic() - t0 < 5.0
    assert cp.calls["/api/runtime/lease"] == 0


def test_the_single_flight_grant_survives_a_bundle_swap(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    rt._bundle(embedded._ACTING.get())
    cp.broken["/api/runtime/lease"] = ("slow", 0.6)
    out, errors = [], []

    def go():
        try:
            call = rt.begin(PATH, HEADERS, BODY)
            call.reply(200, REPLY)
            call.close()
            out.append(call)
        except Refused as e:
            errors.append(e.code)

    a = threading.Thread(target=go)
    a.start()
    time.sleep(0.2)  # the grant is in flight on the old bundle
    rt._install(rt._fetch("", None, None))  # a newer bundle replaces it
    b = threading.Thread(target=go)
    b.start()
    a.join(10)
    b.join(10)
    assert errors == [] and len(out) == 2
    assert cp.calls["/api/runtime/lease"] == 1
    assert rt._held[""].lease is not None


def test_a_host_conflict_on_the_own_policy_fetch_takes_a_new_host_and_retries(cp, clock, monkeypatch):
    real = cp._policy
    seen = []

    def conflict_once(caller):
        if not seen:
            seen.append(1)
            return cp._answer(409, {"error": "host_conflict"})
        return real(caller)

    monkeypatch.setattr(cp, "_policy", conflict_once)
    rt = make(cp, clock)
    one_call(rt)
    fetches = [h for _, p, h in cp.log if p == "/api/runtime/policy"]
    assert len(fetches) == 2 and fetches[0]["x-cc-host"] != fetches[1]["x-cc-host"]


def test_after_a_carried_grant_the_new_bundle_can_grant_again(cp, clock):
    budgeted(cp)
    rt = make(cp, clock)
    rt._bundle(embedded._ACTING.get())
    cp.broken["/api/runtime/lease"] = ("slow", 0.4)
    t = threading.Thread(target=lambda: one_call(rt))
    t.start()
    time.sleep(0.15)
    rt._install(rt._fetch("", None, None))
    t.join(10)
    assert rt._held[""].granting is None
    del cp.broken["/api/runtime/lease"]
    clock.mono += 61  # the lease expires: the new bundle grants again
    one_call(rt)
    assert cp.calls["/api/runtime/lease"] == 2
