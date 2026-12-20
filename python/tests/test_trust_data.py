"""Trust data (plan 2026-11-22), the parts that need no database: the Rust-decided labels, the parsers and comparison of
invoice reconciliation through the Python door, batch signing (tampered, replayed, out of sequence, unsigned) and the
shadow-run settings (off by default)."""
from __future__ import annotations

import json

from context_compiler import embedded_core as ec
from context_compiler import instance_settings as iset
from context_compiler import reconcile as rc
from context_compiler import shadow_runs as sr
from context_compiler import trust_labels as tl


# -- labels ------------------------------------------------------------------------------------------------------------

def test_labels_by_source_and_metric():
    assert tl.label("tokens", "proxy")["label"] == "proxy_observed"
    assert tl.label("tokens", None)["label"] == "proxy_observed"  # a run written before sources were tagged
    assert tl.label("tokens", "embedded", signed=True)["label"] == "client_reported"
    assert tl.label("tokens", "embedded")["label"] == "client_reported_unsigned"
    cost = tl.label("cost", "proxy", unpriced=True)
    assert cost["label"] == "estimated" and "unpriced" in cost["flags"]
    assert tl.label("savings_usd", "proxy")["label"] == "estimated"
    assert tl.label("savings_usd", "proxy", shadow_measured=True)["label"] == "shadow_measured"


def test_for_run_reads_the_payload_fields():
    run = {"path": "embedded", "ingest_trust": "signed", "total_unpriced_requests": 0, "total_cost_approximate": False}
    t = tl.for_run(run)
    assert t["tokens"]["label"] == "client_reported" and t["savings"]["label"] == "estimated"
    assert tl.for_run({**run, "ingest_trust": "mixed"})["tokens"]["label"] == "client_reported_unsigned"
    assert tl.for_run({"path": "proxy", "total_unpriced_requests": 3})["cost"]["flags"] == ["unpriced"]
    assert {l["id"] for l in tl.catalog()["labels"]} >= {"proxy_observed", "client_reported", "estimated"}


# -- reconciliation through the Python door ---------------------------------------------------------------------------

ANTHROPIC = json.dumps({"data": [{"starting_at": "2026-03-01T00:00:00Z", "results": [
    {"model": "claude-sonnet-4-5-20250929", "uncached_input_tokens": 1000, "cache_read_input_tokens": 0,
     "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}, "output_tokens": 500}]}]})


def test_parse_then_compare_with_thresholds():
    parsed = rc.parse_file("anthropic", ANTHROPIC.encode())
    assert parsed["period_start"] == "2026-03-01" and len(parsed["lines"]) == 1
    ours = [{"day": "2026-03-01", "model": "claude-sonnet-4-5-20250929", "input_tokens": 1000, "output_tokens": 507,
             "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0, "has_tokens": True}]
    out = rc.op("compare", {"theirs": parsed["lines"], "ours": ours, "provider": "anthropic", **rc.thresholds()})
    assert out["rows"][0]["status"] == "ok"  # 7 of 1500 tokens: 0.47%
    ours[0]["output_tokens"] = 600  # 100 of 1500: 6.7%
    assert rc.op("compare", {"theirs": parsed["lines"], "ours": ours, **rc.thresholds()})["rows"][0]["status"] == "mismatch"
    ours[0]["output_tokens"] = 530  # 30 of 1500: 2%
    assert rc.op("compare", {"theirs": parsed["lines"], "ours": ours, **rc.thresholds()})["rows"][0]["status"] == "review"


def test_a_bad_file_is_refused_without_echoing_it():
    try:
        rc.parse_file("openai", b"SECRET_PAYLOAD,x\n1,2\n")
    except rc.ReconcileError as e:
        assert e.code == "invalid_file" and "SECRET_PAYLOAD" not in str(e)
    else:
        raise AssertionError("expected a refusal")
    try:
        rc.parse_file("anthropic", b"\xff\xfe\x00")
    except rc.ReconcileError as e:
        assert e.code == "invalid_file"


def test_thresholds_come_from_the_instance_settings_registry():
    assert rc.thresholds({}) == {"ok_pct": 1.0, "review_pct": 5.0}
    assert rc.thresholds({"CC_RECONCILE_OK_PCT": "2", "CC_RECONCILE_REVIEW_PCT": "10"}) == {"ok_pct": 2.0, "review_pct": 10.0}
    assert rc.thresholds({"CC_RECONCILE_OK_PCT": "8", "CC_RECONCILE_REVIEW_PCT": "3"})["review_pct"] == 8.0  # never below ok
    defs = {d["name"]: d for d in iset.defs().values()} if isinstance(iset.defs(), dict) else {}
    assert "CC_RECONCILE_OK_PCT" in iset.names() and "CC_SHADOW_RUNS" in iset.names()
    assert defs == {} or defs["CC_SHADOW_RUNS"]["default"] == "off"


# -- signing -----------------------------------------------------------------------------------------------------------

BATCH = [{"kind": "usage", "model": "claude-sonnet-4-5", "input_tokens": 10, "output_tokens": 2, "request_id": "r1"}]


def _sign(token="tok", host="host1", seq=1, batch=None):
    out = ec.handle("batch_sign", token=token, host_id=host, seq=seq, batch=batch if batch is not None else BATCH)
    assert out["ok"] is True, out
    return out["signature"]


def _verify(sig, seq, batch=None, token="tok", host="host1", **facts):
    req = {"token": token, "host_id": host, "batch": batch if batch is not None else BATCH, "host": facts}
    if sig is not None:
        req["signature"] = sig
    if seq is not None:
        req["seq"] = seq
    out = ec.handle("batch_verify", **req)
    assert out["ok"] is True, out
    return out


def test_a_signed_batch_verifies_and_labels_its_rows_client_reported():
    out = _verify(_sign(), 1)
    assert (out["status"], out["accept"], out["signature_ok"], out["label"]) == ("signed_ok", True, True, "client_reported")


def test_a_tampered_batch_is_refused():
    sig = _sign()
    altered = [{**BATCH[0], "input_tokens": 9_999_999}]
    out = _verify(sig, 1, batch=altered)
    assert (out["status"], out["accept"], out["signature_ok"]) == ("bad_signature", False, False)
    assert _verify(sig, 1, token="other-credential")["status"] == "bad_signature"
    assert _verify(sig, 1, host="host2")["status"] == "bad_signature"
    assert _verify(sig, 2)["status"] == "bad_signature"  # the sequence number is signed with the batch


def test_a_replayed_batch_is_refused_and_a_gap_is_flagged():
    sig = _sign(seq=3)
    replay = _verify(sig, 3, max_seq=3, seq_seen=True, signed_before=True)
    assert (replay["status"], replay["accept"]) == ("replayed", False)
    gap = _verify(sig, 3, max_seq=1, signed_before=True)
    assert (gap["status"], gap["accept"], gap["flagged"]) == ("out_of_sequence", True, True)
    nxt = _verify(_sign(seq=2), 2, max_seq=1, signed_before=True)
    assert nxt["status"] == "signed_ok"


def test_unsigned_legacy_clients_are_accepted_but_labelled_and_a_downgrade_is_flagged():
    legacy = _verify(None, None)
    assert (legacy["status"], legacy["accept"], legacy["label"]) == ("unsigned", True, "client_reported_unsigned")
    down = _verify(None, None, max_seq=4, signed_before=True)
    assert (down["status"], down["accept"], down["flagged"]) == ("missing_signature", True, True)
    assert _verify(_sign(), None)["status"] == "bad_signature"  # one header without the other


def test_canonical_bytes_ignore_key_order_and_spacing():
    a = {"b": 1, "a": {"y": [1, 2], "x": "s"}}
    b = json.loads('{ "a": {"x": "s", "y": [1, 2]}, "b": 1 }')
    assert _sign(batch=[a]) == _sign(batch=[b])


def test_signing_never_echoes_the_token():
    out = ec.handle("batch_sign", token="SECRET_TOKEN_VALUE", host_id="h", seq=1, batch=BATCH)
    assert "SECRET_TOKEN_VALUE" not in json.dumps(out)
    bad = ec.handle("batch_sign", token="SECRET_TOKEN_VALUE", host_id="h", seq=0, batch=BATCH)
    assert bad["ok"] is False and "SECRET_TOKEN_VALUE" not in json.dumps(bad)


# -- shadow runs: settings and the Rust gate ---------------------------------------------------------------------------

def test_shadow_runs_are_off_by_default_and_need_consent():
    assert sr.enabled({}) is False
    s = sr.settings({})
    assert (s["flag"], s["consent"]) == (False, False)
    assert sr.enabled({"CC_SHADOW_RUNS": "on"}) is False  # the flag alone is not consent
    assert sr.enabled({"CC_SHADOW_RUNS": "on", "CC_SHADOW_CONSENT": "on"}) is True
    assert sr.enabled({"CC_SHADOW_RUNS": "on", "CC_SHADOW_CONSENT": "on", "CC_SHADOW_KILL": "on"}) is False
    assert sr.settings({"CC_SHADOW_KILL": "garbage"})["kill_switch"] is True  # fails closed
    assert sr.settings({})["cap_cents"] == 100.0 and sr.settings({})["sample_pct"] == 1.0


def test_the_gate_denies_in_order():
    base = {"flag": True, "consent": True, "kill_switch": False, "sample_pct": 100, "request_id": "r", "price_known": True,
            "request_usd": 0.1, "spent_usd": 0.0, "reserved_usd": 0.0, "cap_cents": 50}
    assert sr.op("shadow_decide", base)["allow"] is True
    assert sr.op("shadow_decide", {**base, "spent_usd": 0.45})["code"] == "workspace_cap"
    assert sr.op("shadow_decide", {**base, "consent": False})["code"] == "no_consent"
    assert sr.op("shadow_decide", {**base, "flag": False})["code"] == "flag_off"
