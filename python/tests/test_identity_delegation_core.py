"""Identity contract 5 (C3 R4 A2A gateway: tickets, pairwise ids, the delegation assertion, the card signature)
through the Python binding.

- crates/cc-identity/tests/conformance/delegation/*.json: `{name, op, in, out, also?}`, sent as
  `{"v": 5, "op": op, ...in}`, exact match (the same files run in Rust and Node);
- the wrapper (`context_compiler.idp`): every failure is `ok` false, never an exception and never a pass;
- a third implementation: PyJWT verifies an assertion the core signs, with the JWK the core gives."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from context_compiler import _core, idp

DIR = Path(__file__).resolve().parents[2] / "crates" / "cc-identity" / "tests" / "conformance" / "delegation"
CASES = sorted(DIR.glob("*.json"))
SEED = base64.b64encode(bytes(range(32))).decode()
#: the pairwise key (CC_A2A_PAIRWISE_KEY) is not the signing seed
PWK = base64.b64encode(bytes(range(64, 96))).decode()
KID = "rk_56475aa75463474c"
KEY = {"kid": KID, "public": "A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="}


def test_the_core_answers_contract_5():
    assert list(_core.identity_contracts()) == [1, 2, 3, 4, 5, 6, 7]
    assert idp.DELEGATION_CONTRACT == 5 and idp.core_supports_delegation()
    assert len(CASES) >= 30


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_delegation_case_exact(path):
    case = json.loads(path.read_text(encoding="utf-8"))
    pairs = [(case["op"], case["in"], case["out"])]
    pairs += [(a.get("op", case["op"]), a["in"], a["out"]) for a in case.get("also") or ()]
    for op, fields, out in pairs:
        got = json.loads(_core.identity_handle(json.dumps({"v": 5, "op": op, **fields})))
        assert got == out, (path.name, case["name"], got)


def test_a_new_ticket_has_its_shape_and_only_its_hash_is_stored():
    a, b = idp.ticket_new(), idp.ticket_new()
    assert a["ok"] is True and a["ticket"] != b["ticket"]
    assert a["ticket"].startswith("cca2a_") and len(a["ticket"]) == 49
    assert a["hash"] == hashlib.sha256(a["ticket"].encode()).hexdigest() == idp.ticket_hash(a["ticket"])
    assert idp.ticket_hash("cca2a_short") is None and idp.ticket_hash(None) is None


def test_ticket_admit_through_the_wrapper():
    t = idp.ticket_new()
    row = {"ticket_hash": t["hash"], "task_id": "a2at_x", "workspace_id": "ws", "chain": ["usr_a", "asset_b"],
           "depth": 1, "audience": "asset_b", "expires_at": 200, "ended_at": None, "epoch": 3}
    cred = {"principal": "asset_b", "workspace": "ws"}
    ok = idp.ticket_admit(presented=t["ticket"], credential=cred, row=row, epoch=3, now=100)
    assert ok == {"ok": True, "chain": ["usr_a", "asset_b"], "depth": 1, "task": "a2at_x", "workspace": "ws"}
    other = idp.ticket_admit(presented=t["ticket"], credential=dict(cred, principal="asset_c"), row=row, epoch=3,
                             now=100)
    assert other == {"ok": False, "reason": "ticket_audience_mismatch", "status": 401}
    bad = idp.ticket_admit(presented=t["ticket"], credential=cred, row=row, epoch="3", now=100)
    assert bad["ok"] is False and bad["reason"] == "invalid_request" and bad["status"] == 500


def test_the_assertion_verifies_with_pyjwt_and_names_no_real_id():
    jwt = pytest.importorskip("jwt")
    from jwt.algorithms import OKPAlgorithm
    a = idp.assertion(seed=SEED, pairwise_key=PWK, iss="https://cc.example.com/a2a", agent="a2a_b", task="a2at_t",
                      chain=["usr_alice", "asset_a"], subject="pairwise", iat=1_700_000_000, ttl_s=60)
    assert a["ok"] is True and a["kid"] == KID and a["exp"] == 1_700_000_060
    body = base64.urlsafe_b64decode(a["assertion"].split(".")[1] + "==").decode()
    assert "usr_alice" not in body and "asset_a" not in body
    key = OKPAlgorithm.from_jwk(json.dumps(idp.a2a_jwk(SEED)))
    claims = jwt.decode(a["assertion"], key, algorithms=["EdDSA"], audience="a2a_b",
                        issuer="https://cc.example.com/a2a", options={"verify_exp": False, "verify_iat": False})
    assert claims["sub"] == idp.pairwise(PWK, "a2a_b", "usr_alice")
    assert claims["act"] == {"sub": idp.pairwise(PWK, "a2a_b", "asset_a")}
    assert claims["jti"] == a["jti"] and claims["task"] == "a2at_t"
    v = idp.verify_assertion(a["assertion"], [KEY], iss="https://cc.example.com/a2a", aud="a2a_b",
                             now=1_700_000_010)
    assert v["ok"] is True and v["ttl_s"] == 50 and v["chain"] == [claims["sub"], claims["act"]["sub"]]
    late = idp.verify_assertion(a["assertion"], [KEY], iss="https://cc.example.com/a2a", aud="a2a_b",
                                now=1_700_000_060)
    assert late == {"ok": False, "refuse": "assertion_expired"}


def test_pairwise_ids_differ_per_agent():
    a, b = idp.pairwise(PWK, "a2a_1", "usr_alice"), idp.pairwise(PWK, "a2a_2", "usr_alice")
    assert a and b and a != b and a.startswith("ccp_") and len(a) == 30
    assert idp.pairwise("not base64", "a", "p") is None and idp.pairwise(PWK, "", "p") is None


def test_pairwise_ids_do_not_depend_on_the_signing_key():
    """The ids come from CC_A2A_PAIRWISE_KEY alone: a rotated signing seed leaves them unchanged, another pairwise
    key gives other ids."""
    other_seed = base64.b64encode(bytes([5] * 32)).decode()
    ids = lambda **kw: json.loads(_core.identity_handle(json.dumps({"v": 5, "op": "assertion", **kw})))
    claims = dict(pairwise_key=PWK, iss="https://cc.example.com/a2a", agent="a2a_b", task="a2at_t",
                  chain=["usr_alice", "asset_a"], subject="pairwise", iat=1_700_000_000, ttl_s=60, jti="j1")
    a, b = ids(seed=SEED, **claims), ids(seed=other_seed, **claims)
    pay = lambda t: json.loads(base64.urlsafe_b64decode(t["assertion"].split(".")[1] + "=="))
    assert pay(a)["sub"] == pay(b)["sub"] == idp.pairwise(PWK, "a2a_b", "usr_alice") and a["kid"] != b["kid"]
    assert idp.pairwise(SEED, "a2a_b", "usr_alice") != idp.pairwise(PWK, "a2a_b", "usr_alice")
    assert ids(seed=SEED, **{**claims, "pairwise_key": "short"}) == {"ok": False, "error": "invalid_key"}


def test_the_card_signature_through_the_wrapper():
    card = {"name": "Billing", "skills": [{"id": "s", "description": "d"}]}
    signed = idp.card_sign(SEED, KID, card)
    assert signed is not None and len(signed["signatures"]) == 1
    assert idp.card_verify(signed, [KEY]) == {"ok": True, "kid": KID}
    signed["skills"][0]["description"] = "changed"
    assert idp.card_verify(signed, [KEY]) == {"ok": False, "refuse": "invalid_signature"}
    assert idp.card_sign(SEED, "rk_0000000000000000", card) is None
    assert idp.card_verify(card, [KEY]) == {"ok": False, "refuse": "unsigned"}


def test_failures_are_closed_never_exceptions(monkeypatch):
    assert idp.handle_delegation("jwt_validate")["refuse"] == "unknown_op"
    assert idp.handle_delegation("ticket_new", v=1, op="x")["ok"] is True  # v and op are always the wrapper's
    assert idp.verify_assertion(object(), [KEY], iss="i", aud="a", now=0)["ok"] is False
    assert idp.a2a_jwk("x") is None and idp.card_sign(SEED, KID, object()) is None

    def boom(_req):
        raise RuntimeError("binding")
    monkeypatch.setattr(_core, "identity_handle", boom)
    out = idp.ticket_admit(presented="x", credential={}, row=None, epoch=0, now=0)
    assert out == {"ok": False, "error": "engine_error", "reason": "engine_error", "refuse": "engine_error",
                   "status": 500}
    monkeypatch.setattr(idp, "_SUPPORTED_DELEGATION", False)
    assert idp.ticket_new()["reason"] == "unsupported_core" and idp.ticket_new()["status"] == 503
