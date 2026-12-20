"""Tamper evidence of embedded usage batches on a scratch PostgreSQL (never ccdb): the client signs (Rust), the dashboard's
records route verifies (Rust), records the verdict in `cc_ingest_batches` and marks the run `signed` / `unsigned` / `mixed`.
A tampered batch and a replayed sequence number are refused and write nothing; an unsigned legacy batch is accepted and
labelled `client_reported_unsigned`; an out-of-sequence number is accepted and flagged."""
from __future__ import annotations

import gzip
import json
import secrets

from _scratch_pg import requires_postgres
from test_runtime_api_pg import _h, _scope, _sql, _upload, _usage, w  # noqa: F401 - `w` is the fixture

from context_compiler import embedded_core as ec
from context_compiler import runtime_api
from context_compiler import trust_labels as tl

pytestmark = requires_postgres


def _token(w):
    return w.toks["sp"]["token"]


def _signed(w, batch, seq, key=None, sign_batch=None, token=None):
    """Upload `batch` with a signature made over `sign_batch` (default: the same batch) at `seq`."""
    out = ec.handle("batch_sign", token=token or _token(w), host_id=w.host, seq=seq, batch=sign_batch if sign_batch is not None else batch)
    assert out["ok"] is True, out
    headers = {**_h(w), "Idempotency-Key": key or secrets.token_hex(8), "Content-Type": "application/json",
               "Content-Encoding": "gzip", "X-CC-Batch-Seq": str(seq), "X-CC-Batch-Sig": out["signature"]}
    return w.c.post("/api/runtime/records", content=gzip.compress(json.dumps(batch).encode()), headers=headers)


def _batches(w):
    return _sql(w, "SELECT batch_seq, status, signature_ok, accepted FROM cc_ingest_batches WHERE host_id = %s ORDER BY batch_id", (w.host,))


def _usage_rows(w):
    return _sql(w, "SELECT COUNT(*) FROM cc_llm_usage")[0][0]


def _trust(w, run="run1"):
    uid = runtime_api.run_uuid(w.a, run)
    return _sql(w, "SELECT ingest_trust FROM cc_runs WHERE run_id = %s::uuid", (uid,))[0][0]


def test_a_signed_batch_is_accepted_recorded_and_marks_the_run_signed(w):
    batch = [_usage("s1", **_scope(w))]
    r = _signed(w, batch, 1)
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    assert _batches(w) == [(1, "signed_ok", True, True)]
    assert _trust(w) == "signed"
    assert tl.for_run({"path": "embedded", "ingest_trust": _trust(w)})["tokens"]["label"] == "client_reported"
    assert _signed(w, [_usage("s2", **_scope(w))], 2).status_code == 200
    assert [b[1] for b in _batches(w)] == ["signed_ok", "signed_ok"]


def test_a_tampered_batch_is_refused_and_writes_nothing(w):
    honest = [_usage("t1", **_scope(w))]
    forged = [_usage("t1", input_tokens=9_000_000, **_scope(w))]
    before = _usage_rows(w)
    r = _signed(w, forged, 1, sign_batch=honest)
    assert r.status_code == 400 and r.json()["error"] == "batch_signature_invalid", r.text
    assert _usage_rows(w) == before
    assert _batches(w) == [(1, "bad_signature", False, False)]
    # the idempotency key the forged batch used is not burned: the honest batch with the same key still goes through
    key = "same-key-1"
    assert _signed(w, forged, 1, key=key, sign_batch=honest).status_code == 400
    assert _signed(w, honest, 1, key=key).status_code == 200
    # a signature made with another credential is as bad as a wrong body
    assert _signed(w, [_usage("t2", **_scope(w))], 2, token="some-other-credential").status_code == 400


def test_a_replayed_sequence_number_is_refused_but_a_retry_of_the_same_upload_is_not(w):
    batch = [_usage("p1", **_scope(w))]
    assert _signed(w, batch, 1, key="k-orig").status_code == 200
    # an exact retry (same idempotency key: the first answer was lost) is the ordinary idempotent replay
    again = _signed(w, batch, 1, key="k-orig")
    assert again.status_code == 200 and again.json().get("replayed") is True
    # the same signed bytes under a NEW key are a replay attack: refused, never counted twice
    before = _usage_rows(w)
    r = _signed(w, batch, 1, key="k-new")
    assert r.status_code == 409 and r.json()["error"] == "batch_replayed", r.text
    assert _usage_rows(w) == before
    assert [b[1] for b in _batches(w)] == ["signed_ok", "replayed"]


def test_an_out_of_sequence_number_is_accepted_and_flagged(w):
    assert _signed(w, [_usage("o1", **_scope(w))], 1).status_code == 200
    r = _signed(w, [_usage("o2", **_scope(w))], 5)
    assert r.status_code == 200 and r.json()["accepted"] == 1
    assert [b[1] for b in _batches(w)] == ["signed_ok", "out_of_sequence"]


def test_unsigned_legacy_batches_are_accepted_labelled_and_a_downgrade_is_flagged(w):
    assert _upload(w, [_usage("u1", **_scope(w))]).status_code == 200
    assert _batches(w) == [(0, "unsigned", None, True)]
    assert _trust(w) == "unsigned"
    assert tl.for_run({"path": "embedded", "ingest_trust": "unsigned"})["tokens"]["label"] == "client_reported_unsigned"
    # a host that signed before and now does not
    assert _signed(w, [_usage("u2", run_id="run2", **_scope(w))], 1).status_code == 200
    assert _upload(w, [_usage("u3", run_id="run2", **_scope(w))]).status_code == 200
    assert _batches(w)[-1][1] == "missing_signature"


def test_a_run_written_by_signed_and_unsigned_batches_is_mixed(w):
    assert _signed(w, [_usage("m1", **_scope(w))], 1).status_code == 200
    assert _trust(w) == "signed"
    assert _upload(w, [_usage("m2", **_scope(w))]).status_code == 200
    assert _trust(w) == "mixed"
    assert tl.for_run({"path": "embedded", "ingest_trust": "mixed"})["tokens"]["label"] == "client_reported_unsigned"


def test_one_header_without_the_other_is_refused(w):
    headers = {**_h(w), "Idempotency-Key": secrets.token_hex(8), "Content-Type": "application/json", "X-CC-Batch-Sig": "ab" * 32}
    r = w.c.post("/api/runtime/records", content=json.dumps([_usage("h1", **_scope(w))]).encode(), headers=headers)
    assert r.status_code == 400 and r.json()["error"] == "batch_signature_invalid"


def test_the_sdk_signs_every_batch_with_its_credential_and_a_retry_keeps_its_number():
    """Client side: `Runtime._signature` asks Rust to sign; a retried batch keeps its number, a split batch's size refusal gives
    its number back so the sequence on the wire has no hole."""
    from context_compiler.embedded import Runtime

    class _Fake:  # only the attributes `_signature` and `_release_seq` touch
        import threading
        _lock = threading.RLock()
        _seq: dict = {}
        _batch_seq: dict = {}

        def __init__(self):
            self._seq, self._batch_seq = {}, {}
        _host_id = staticmethod(lambda ws: "hostA")

    f = _Fake()
    sig = lambda key, recs=None: Runtime._signature(f, "tok", "hostA", key, recs or [{"kind": "usage"}])  # noqa: E731
    first = sig("k1")
    assert first[0] == 1 and len(first[1]) == 64
    assert sig("k1")[0] == 1, "a retry keeps its number"
    assert sig("k2")[0] == 2
    Runtime._release_seq(f, "ws", "k2")  # k2 was refused for size before the server saw it
    assert sig("k3")[0] == 2
    out = ec.handle("batch_verify", token="tok", host_id="hostA", batch=[{"kind": "usage"}], signature=first[1], seq=1, host={})
    assert out["status"] == "signed_ok"
