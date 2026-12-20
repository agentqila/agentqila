"""Generate cc-identity contract 5 delegation conformance cases independently of the Rust code.

Usage (regenerates every case here; needs `cryptography`, `blake3`, and `PyJWT` for the self-check):
    python make_cases.py crates/cc-identity/tests/conformance/delegation

Formats (crates/cc-identity/src/delegation.rs):
  ticket      cca2a_ + base64url(32 bytes), stored as sha256 hex of the text
  pairwise    ccp_ + base32lower(BLAKE3-keyed(derive_key(CTX, pairwise key), u64le(len(agent)) + agent + principal))[:26]
  assertion   compact JWS, header {"alg":"EdDSA","kid":K,"typ":"cc-a2a-delegation+jwt"}, payload sorted compact JSON
              {iss, aud, iat, exp, jti, task, sub, act?}; act nests the chain with the immediate caller outermost
  card        detached JWS over RFC 8785 JCS of the card without `signatures`, header {"alg":"EdDSA","kid":K,"typ":"JOSE"}
Every case is {name, op, in, out, also?}; the request is {"v": 5, "op": op, ...in} and the answer must equal out.
"""
import base64, copy, hashlib, json, os, struct, sys

import blake3
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)

b64 = lambda b: base64.b64encode(b).decode()
b64u = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
CTX = "contextcompiler.dev 2026-10-23 a2a pairwise id v1"


def key(seed):
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return sk, pub, "rk_" + hashlib.sha256(pub).hexdigest()[:16]


SEED_A, SEED_B = bytes(range(32)), bytes([7] * 32)
# the pairwise secret (CC_A2A_PAIRWISE_KEY) is the install's own, never the signing seed
PWK_A, PWK_B = bytes(range(64, 96)), bytes([9] * 32)
SK_A, PUB_A, KID_A = key(SEED_A)
SK_B, PUB_B, KID_B = key(SEED_B)
KEY_A = {"kid": KID_A, "public": b64(PUB_A)}
KEY_B = {"kid": KID_B, "public": b64(PUB_B)}
err = lambda code: {"ok": False, "error": code}
ref = lambda code: {"ok": False, "refuse": code}

cases = []


def case(slug, name, op, inp, out, also=()):
    cases.append((slug, {"name": name, "op": op, "in": inp, "out": out, **({"also": list(also)} if also else {})}))


def with_(d, **kw):
    out = dict(d)
    for k, v in kw.items():
        if v is ...:
            out.pop(k, None)
        else:
            out[k] = v
    return out


# ---- tickets --------------------------------------------------------------------------------------------------------
def ticket(raw):
    return "cca2a_" + b64u(raw)


def thash(t):
    return hashlib.sha256(t.encode()).hexdigest()


T1 = ticket(bytes(range(100, 132)))
T2 = ticket(bytes([9] * 32))
NOW = 1_700_000_000
ROW = {"ticket_hash": thash(T1), "task_id": "a2at_AAAAAAAAAAAAAAAAAAAAAA", "workspace_id": "ws_eng",
       "chain": ["usr_alice", "asset_agent_a", "asset_agent_b"], "depth": 2, "audience": "asset_agent_b",
       "expires_at": NOW + 600, "ended_at": None, "epoch": 41}
CRED = {"principal": "asset_agent_b", "workspace": "ws_eng"}
FACTS = {"presented": T1, "credential": CRED, "row": ROW, "epoch": 41, "now": NOW}
ADMIT = {"ok": True, "chain": ROW["chain"], "depth": 2, "task": ROW["task_id"], "workspace": "ws_eng"}
deny = lambda reason, status=401: {"ok": False, "reason": reason, "status": status}
facts = lambda **kw: with_(FACTS, **kw)
row = lambda **kw: with_(ROW, **kw)

bad_bits = T1[:-1] + ("C" if T1[-1] == "B" else "B")  # a last character with non-zero trailing bits
case("ticket-hash", "a ticket is stored as the SHA-256 hex of its text",
     "ticket_hash", {"ticket": T1}, {"ok": True, "hash": thash(T1)},
     [{"in": {"ticket": T2}, "out": {"ok": True, "hash": thash(T2)}}] +
     [{"in": {"ticket": t}, "out": err("invalid_ticket")}
      for t in ["", "cca2a_", T1[:-1], T1 + "A", "ccb2a_" + T1[6:], T1.replace("cca2a_", "CCA2A_"), T1[:-1] + "=",
                T1[:10] + "+" + T1[11:], bad_bits, "cca2a_" + b64u(bytes(31)) + "AA"]] +
     [{"in": {"ticket": T1, "x": 1}, "out": err("invalid_request")}, {"in": {}, "out": err("invalid_request")}])
case("ticket-admit", "a live ticket presented with the audience's own credential in its workspace gives the "
     "ticket's chain (origin first, the audience last), depth and task",
     "ticket_admit", FACTS, ADMIT,
     [{"in": facts(row=row(chain=["asset_agent_x", "asset_agent_b"], depth=2)),
       "out": with_(ADMIT, chain=["asset_agent_x", "asset_agent_b"])},
      {"in": facts(now=NOW + 599), "out": ADMIT}])
case("ticket-audience-mismatch", "a ticket presented with another agent's credential is refused (a ticket alone "
     "is useless)",
     "ticket_admit", facts(credential={"principal": "asset_agent_c", "workspace": "ws_eng"}),
     deny("ticket_audience_mismatch"),
     [{"in": facts(credential={"principal": "asset_agent_a", "workspace": "ws_eng"}),
       "out": deny("ticket_audience_mismatch")},
      {"in": facts(credential={"principal": "usr_alice", "workspace": "ws_eng"}),
       "out": deny("ticket_audience_mismatch")}])
case("ticket-workspace-mismatch", "a ticket presented with a credential of another workspace is refused 403",
     "ticket_admit", facts(credential={"principal": "asset_agent_b", "workspace": "ws_other"}),
     deny("ticket_workspace_mismatch", 403))
case("ticket-expired", "a ticket at or after its task deadline is refused",
     "ticket_admit", facts(now=NOW + 600), deny("ticket_expired"),
     [{"in": facts(now=NOW + 10_000), "out": deny("ticket_expired")}])
case("ticket-ended", "an ended ticket is refused, whatever the end time says",
     "ticket_admit", facts(row=row(ended_at=NOW - 1)), deny("ticket_ended"),
     [{"in": facts(row=row(ended_at=NOW + 3600)), "out": deny("ticket_ended")},
      {"in": facts(row=row(ended_at=NOW - 1), now=NOW + 10_000), "out": deny("ticket_ended")}])
case("ticket-revoked", "any withdrawal since issue (the auth epoch moved, either way) revokes the ticket",
     "ticket_admit", facts(epoch=42), deny("ticket_revoked"),
     [{"in": facts(epoch=40), "out": deny("ticket_revoked")}])
case("ticket-unknown", "no row, or a row that is not the presented ticket's, is ticket_unknown",
     "ticket_admit", facts(row=None), deny("ticket_unknown"),
     [{"in": facts(presented=T2), "out": deny("ticket_unknown")},
      {"in": facts(row=row(ticket_hash=thash(T1).upper())), "out": deny("ticket_unknown")},
      {"in": facts(row=row(ticket_hash="")), "out": deny("ticket_unknown")}])
case("ticket-malformed", "a presented value that is not a ticket's shape is refused before any row is read",
     "ticket_admit", facts(presented="Bearer " + T1), deny("ticket_malformed"),
     [{"in": facts(presented=p), "out": deny("ticket_malformed")}
      for p in ["", T1[:-1], T1 + " ", bad_bits, "ccwt_" + T1[6:]]] +
     [{"in": facts(presented="x", row=None), "out": deny("ticket_malformed")}])
case("ticket-invalid-row", "a row that breaks its invariants (audience is the last link, 2 to 8 distinct links, "
     "depth 1 to the chain length) is refused, never repaired",
     "ticket_admit", facts(row=row(audience="asset_agent_a")), deny("ticket_invalid"),
     [{"in": facts(row=r), "out": deny("ticket_invalid")} for r in [
         row(depth=0), row(depth=4), row(chain=["asset_agent_b"], depth=1),
         row(chain=["usr_alice", "asset_agent_a", "asset_agent_a", "asset_agent_b"]),
         row(chain=[f"asset_{i}" for i in range(8)] + ["asset_agent_b"]),
         row(chain=["", "asset_agent_b"]), row(task_id=""), row(workspace_id="")]] +
     [{"in": facts(row=row(chain=[f"asset_{i}" for i in range(7)] + ["asset_agent_b"], depth=8)), "out": ADMIT | {
         "chain": [f"asset_{i}" for i in range(7)] + ["asset_agent_b"], "depth": 8}}])
case("ticket-admit-order", "checks run in a fixed order: shape, row, invariants, audience, workspace, ended, "
     "expired, epoch",
     "ticket_admit", facts(presented="x", row=row(audience="nobody"), epoch=1), deny("ticket_malformed"),
     [{"in": facts(row=row(audience="asset_agent_a", ended_at=1), credential={"principal": "z", "workspace": "w"}),
       "out": deny("ticket_invalid")},
      {"in": facts(credential={"principal": "z", "workspace": "w"}, row=row(ended_at=1), epoch=1),
       "out": deny("ticket_audience_mismatch")},
      {"in": facts(credential={"principal": "asset_agent_b", "workspace": "w"}, row=row(ended_at=1)),
       "out": deny("ticket_workspace_mismatch", 403)},
      {"in": facts(row=row(ended_at=1), now=NOW + 10_000, epoch=1), "out": deny("ticket_ended")},
      {"in": facts(now=NOW + 10_000, epoch=1), "out": deny("ticket_expired")}])
case("ticket-admit-invalid-requests", "every fact is required (row and ended_at even as null) and typed; unknown "
     "fields are refused",
     "ticket_admit", with_(FACTS, row=...), err("invalid_request"),
     [{"in": i, "out": err("invalid_request")} for i in [
         facts(row=with_(ROW, ended_at=...)), facts(extra=1), facts(row=with_(ROW, x=1)), facts(epoch=-1),
         facts(now="1"), facts(credential={"principal": "asset_agent_b"}),
         facts(credential={"principal": "asset_agent_b", "workspace": "ws_eng", "kind": "agent"}),
         facts(row=row(chain="usr_alice")), facts(row=row(depth=-1)), facts(presented=None), with_(FACTS, now=...)]])


# ---- pairwise -------------------------------------------------------------------------------------------------------
def pw(pwk, agent, principal):
    k = blake3.blake3(pwk, derive_key_context=CTX).digest()
    a = agent.encode()
    d = blake3.blake3(struct.pack("<Q", len(a)) + a + principal.encode(), key=k).digest()
    return "ccp_" + base64.b32encode(d[:17]).decode().lower()[:26]


case("pairwise", "a pairwise id is keyed by the install and scoped by the agent: one principal has unrelated ids "
     "at two agents and under two installs (two pairwise keys)",
     "pairwise", {"key": b64(PWK_A), "agent": "a2a_00000000000000a1", "principal": "usr_alice"},
     {"ok": True, "id": pw(PWK_A, "a2a_00000000000000a1", "usr_alice")},
     [{"in": {"key": b64(s), "agent": a, "principal": p}, "out": {"ok": True, "id": pw(s, a, p)}}
      for s, a, p in [(PWK_A, "a2a_00000000000000a2", "usr_alice"), (PWK_B, "a2a_00000000000000a1", "usr_alice"),
                      (PWK_A, "a2a_00000000000000a1", "usr_bob"), (PWK_A, "ab", "c"), (PWK_A, "a", "bc"),
                      (PWK_A, "é", "Zoë"), (PWK_A, "a" * 256, "p" * 256)]])
case("pairwise-invalid", "empty or overlong ids are invalid_request; a key that is not 32 bytes is invalid_key",
     "pairwise", {"key": b64(PWK_A), "agent": "", "principal": "usr_alice"}, err("invalid_request"),
     [{"in": {"key": b64(PWK_A), "agent": "a", "principal": ""}, "out": err("invalid_request")},
      {"in": {"key": b64(PWK_A), "agent": "a" * 257, "principal": "p"}, "out": err("invalid_request")},
      {"in": {"key": b64(bytes(31)), "agent": "a", "principal": "p"}, "out": err("invalid_key")},
      {"in": {"key": b64(PWK_A), "agent": "a"}, "out": err("invalid_request")},
      {"in": {"key": b64(PWK_A), "agent": "a", "principal": "p", "x": 1}, "out": err("invalid_request")}])

# ---- assertions -----------------------------------------------------------------------------------------------------
ISS = "https://cc.example.com/a2a"
AGENT = "a2a_00000000000000b2"
TASK = "a2at_BBBBBBBBBBBBBBBBBBBBBB"
DTYP = "cc-a2a-delegation+jwt"


def header(kid, typ=DTYP):
    return json.dumps({"alg": "EdDSA", "kid": kid, "typ": typ}, separators=(",", ":")).encode()


def canonical(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def jws_raw(sk, header_bytes, payload_bytes):
    inp = b64u(header_bytes) + "." + b64u(payload_bytes)
    return inp + "." + b64u(sk.sign(inp.encode()))


def act_of(links):
    act = None
    for l in links:
        act = {"sub": l, **({"act": act} if act else {})}
    return act


def claims_of(chain, subject="pairwise", agent=AGENT, iat=NOW, ttl=60, jti="jti-0001", pwk=PWK_A, iss=ISS):
    named = chain if subject == "principal_id" else [pw(pwk, agent, p) for p in chain]
    c = {"iss": iss, "aud": agent, "iat": iat, "exp": iat + ttl, "jti": jti, "task": TASK, "sub": named[0]}
    if len(named) > 1:
        c["act"] = act_of(named[1:])
    return c, named


def assertion_of(chain, sk=SK_A, kid=KID_A, **kw):
    c, named = claims_of(chain, **kw)
    return jws_raw(sk, header(kid), canonical(c)), c, named


def sign_in(links, **kw):
    return {"seed": b64(SEED_A), "pairwise_key": b64(PWK_A), "iss": ISS, "agent": AGENT, "task": TASK, "chain": links, "subject": "pairwise",
            "iat": NOW, "ttl_s": 60, "jti": "jti-0001"} | kw


CHAIN2 = ["usr_alice", "asset_agent_a"]
CHAIN4 = ["usr_alice", "asset_agent_a", "asset_agent_b", "asset_agent_c"]
J2, C2, N2 = assertion_of(CHAIN2)
J4, C4, N4 = assertion_of(CHAIN4)
JP, CP, NP = assertion_of(CHAIN4, subject="principal_id")
J1, C1, N1 = assertion_of(["usr_alice"])
signed = lambda j, c: {"ok": True, "assertion": j, "jti": c["jti"], "exp": c["exp"], "kid": KID_A}

case("assertion-sign", "the assertion is a compact EdDSA JWS (typ cc-a2a-delegation+jwt) over the sorted claims; "
     "the origin is sub, the caller is the outermost act; ids are pairwise",
     "assertion", sign_in(CHAIN2), signed(J2, C2),
     [{"in": sign_in(CHAIN2, ttl_s=1), "out": signed(*assertion_of(CHAIN2, ttl=1)[:2])},
      {"in": sign_in(CHAIN2, iat=0), "out": signed(*assertion_of(CHAIN2, iat=0)[:2])}])
case("assertion-nested-act-order", "a chain of four nests the actors with the immediate caller outermost: "
     "sub origin, act {sub c, act {sub b, act {sub a}}}",
     "assertion", sign_in(CHAIN4), signed(J4, C4),
     [{"in": sign_in(list(reversed(CHAIN4))),
       "out": signed(*assertion_of(list(reversed(CHAIN4)))[:2])},
      {"in": sign_in(["usr_alice"]), "out": signed(J1, C1)}])
case("assertion-principal-ids", "subject principal_id sends the real ids instead of pairwise ones",
     "assertion", sign_in(CHAIN4, subject="principal_id"), signed(JP, CP))
case("assertion-invalid-claims", "claims out of range are not signed: ttl 1 to 60 s, 1 to 8 distinct links, "
     "non-empty ids, iat >= 0, a jti of 1 to 64 [A-Za-z0-9_-]",
     "assertion", sign_in(CHAIN2, ttl_s=61), err("invalid_claims"),
     [{"in": sign_in(CHAIN2, **kw), "out": err("invalid_claims")} for kw in [
         {"ttl_s": 0}, {"chain": []}, {"chain": [f"p{i}" for i in range(9)]}, {"chain": ["usr_a", "usr_a"]},
         {"chain": ["usr_a", ""]}, {"iat": -1}, {"jti": ""}, {"jti": "a.b"}, {"jti": "j" * 65}, {"iss": ""},
         {"agent": ""}, {"task": ""}, {"iss": "https://cc.example.com/Café"}]] +
     [{"in": sign_in(CHAIN2, **kw), "out": err("invalid_request")} for kw in [
         {"subject": "username"}, {"x": 1}, {"ttl_s": -1}, {"chain": "usr_a"}]] +
     [{"in": sign_in(CHAIN2, seed=b64(bytes(5))), "out": err("invalid_key")},
      {"in": sign_in(CHAIN2, pairwise_key=b64(bytes(5))), "out": err("invalid_key")},
      {"in": with_(sign_in(CHAIN2), pairwise_key=...), "out": err("invalid_request")},
      {"in": with_(sign_in(CHAIN2), subject=...), "out": err("invalid_request")}])

EXPECT = {"iss": ISS, "aud": AGENT, "now": NOW + 10}


def ver(j, keys=None, **kw):
    return {"assertion": j, "keys": keys if keys is not None else [KEY_A], "expect": with_(EXPECT, **kw)}


ok_v = lambda c, named, ttl: {"ok": True, "claims": c, "chain": named, "ttl_s": ttl, "kid": KID_A}
INVALID = ref("invalid_assertion")
case("verify-assertion", "a valid assertion answers its claims, its chain (origin first) and the life left at now",
     "verify_assertion", ver(J2), ok_v(C2, N2, 50),
     [{"in": ver(J4), "out": ok_v(C4, N4, 50)}, {"in": ver(JP), "out": ok_v(CP, CHAIN4, 50)},
      {"in": ver(J1), "out": ok_v(C1, N1, 50)},
      {"in": ver(J2, now=NOW - 30), "out": ok_v(C2, N2, 60)},
      {"in": ver(J2, now=NOW + 59), "out": ok_v(C2, N2, 1)},
      {"in": ver(J2, keys=[KEY_B, KEY_A]), "out": ok_v(C2, N2, 50)}])
case("verify-assertion-nested-act-order", "the verified chain reads the actors innermost first: a reordered act "
     "nesting is another (signed) chain, never the same one",
     "verify_assertion", ver(J4), ok_v(C4, N4, 50),
     [{"in": ver(jws_raw(SK_A, header(KID_A), canonical(with_(C4, act=act_of(list(reversed(N4[1:]))))))),
       "out": ok_v(with_(C4, act=act_of(list(reversed(N4[1:])))), [N4[0]] + list(reversed(N4[1:])), 50)}])
case("verify-assertion-expired", "an assertion at or after exp is refused; one issued more than 60 s after now is "
     "not yet valid",
     "verify_assertion", ver(J2, now=NOW + 60), ref("assertion_expired"),
     [{"in": ver(J2, now=NOW + 3600), "out": ref("assertion_expired")},
      {"in": ver(J2, now=NOW - 61), "out": ref("assertion_not_yet_valid")},
      {"in": ver(J2, now=NOW - 60), "out": ok_v(C2, N2, 60)}])
case("verify-assertion-issuer-audience", "the issuer and the audience must be exactly the expected ones",
     "verify_assertion", ver(J2, iss=ISS + "/"), ref("wrong_issuer"),
     [{"in": ver(J2, aud="a2a_00000000000000b3"), "out": ref("wrong_audience")},
      {"in": ver(J2, aud=AGENT.upper()), "out": ref("wrong_audience")}])
J2_BY_B_AS_A = jws_raw(SK_B, header(KID_A), canonical(C2))
case("verify-assertion-wrong-kid", "the kid picks the key: an unknown kid is unknown_key; a signature by another "
     "key under a held kid does not hold",
     "verify_assertion", ver(J2, keys=[KEY_B]), ref("unknown_key"),
     [{"in": ver(J2_BY_B_AS_A), "out": INVALID},
      {"in": ver(jws_raw(SK_A, header(KID_B), canonical(C2)), keys=[KEY_A, KEY_B]), "out": INVALID},
      {"in": ver(J2, keys=[{"kid": KID_B, "public": KEY_A["public"]}]), "out": err("invalid_key")}])
h, p, s = J2.split(".")
other_c = with_(C2, sub=pw(PWK_A, AGENT, "usr_mallory"))
case("verify-assertion-tampered", "a changed payload, header or signature does not verify",
     "verify_assertion", ver(f"{h}.{b64u(canonical(other_c))}.{s}"), INVALID,
     [{"in": ver(j), "out": INVALID} for j in [
         f"{h}.{p}.{s[:-2]}AA", f"{h}.{p}.", f"{h}.{p}", f"{h}..{s}", f"{h}.{p}.{s}.x", f"{h}.{p}={s}",
         f"{b64u(header(KID_A, 'JWT'))}.{p}.{s}"]])
case("verify-assertion-header-forms", "only the exact header is read: another alg, typ JOSE (a card signature), "
     "whitespace, extra members or another order are refused, even when signed",
     "verify_assertion", ver(jws_raw(SK_A, b'{"alg":"none","kid":"%s","typ":"%s"}' % (KID_A.encode(), DTYP.encode()),
                                     canonical(C2))), INVALID,
     [{"in": ver(jws_raw(SK_A, hb, canonical(C2))), "out": INVALID} for hb in [
         header(KID_A, "JOSE"), header(KID_A, "JWT"),
         b'{"alg": "EdDSA", "kid": "%s", "typ": "%s"}' % (KID_A.encode(), DTYP.encode()),
         b'{"kid":"%s","alg":"EdDSA","typ":"%s"}' % (KID_A.encode(), DTYP.encode()),
         b'{"alg":"EdDSA","crit":["x"],"kid":"%s","typ":"%s"}' % (KID_A.encode(), DTYP.encode()),
         b'{"alg":"EdDSA","kid":"%s","typ":"%s","x":1}' % (KID_A.encode(), DTYP.encode()),
         b'{"alg":"ES256","kid":"%s","typ":"%s"}' % (KID_A.encode(), DTYP.encode())]])
case("verify-assertion-payload-forms", "a signed payload that is not the canonical claim set is refused: "
     "whitespace, unsorted keys, an unknown claim, a null act, a life over 60 s, a repeated link, a mistyped claim",
     "verify_assertion", ver(jws_raw(SK_A, header(KID_A), json.dumps(C2, sort_keys=True).encode())), INVALID,
     [{"in": ver(jws_raw(SK_A, header(KID_A), b)), "out": INVALID} for b in [
         json.dumps(C2, separators=(",", ":")).encode(),
         canonical(with_(C2, extra=1)), canonical(with_(C1, act=None)), canonical(with_(C2, exp=NOW + 61)),
         canonical(with_(C2, exp=NOW)), canonical(with_(C2, act={"sub": C2["sub"]})),
         canonical(with_(C2, act={"sub": "x", "y": 1})), canonical(with_(C2, iat=str(NOW))),
         canonical(with_(C2, aud=[AGENT])), canonical(with_(C2, jti=...)), canonical(with_(C2, task="")),
         canonical(act_of(["a"] * 1)), b"[]", b"", b"{", canonical(with_(C2, iat=-60, exp=0)),
         canonical(with_(C2, act=act_of([f"p{i}" for i in range(8)])))]] +
     [{"in": ver(jws_raw(SK_A, header(KID_A), canonical(with_(C2, act=act_of([f"p{i}" for i in range(7)]))))),
       "out": ok_v(with_(C2, act=act_of([f"p{i}" for i in range(7)])), [C2["sub"]] + [f"p{i}" for i in range(7)],
                   50)}])
case("verify-assertion-other-tokens", "a ccrt1 token, a card's detached signature or arbitrary text is not an "
     "assertion",
     "verify_assertion", ver("ccrt1.bundle.%s.e30.%s" % (KID_A, "A" * 86)), INVALID,
     [{"in": ver(t), "out": INVALID} for t in ["", "x", "a.b.c", "....", "é.é.é", "A" * 16385]] +
     [{"in": ver(J2, now="1"), "out": err("invalid_request")},
      {"in": with_(ver(J2), keys=[]), "out": err("invalid_request")},
      {"in": with_(ver(J2), x=1), "out": err("invalid_request")},
      {"in": ver(J2, extra=1), "out": err("invalid_request")}])


# ---- cards ----------------------------------------------------------------------------------------------------------
def jcs(v):
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e21:
            return str(int(v))
        r = repr(v)
        assert "e" not in r and "inf" not in r and "nan" not in r, r  # the fixtures stay in the plain range
        return r
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ",".join(jcs(x) for x in v) + "]"
    keys = sorted(v, key=lambda k: k.encode("utf-16-be"))
    return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + jcs(v[k]) for k in keys) + "}"


CARD = {
    "protocolVersions": ["1.0"], "name": "Billing agent", "description": "Answers \"billing\" questions\n",
    "version": "2.1.0", "provider": {"organization": "Acme", "url": "https://acme.example"},
    "supportedInterfaces": [{"url": "https://cc.example.com/a2a/ws_eng/billing", "protocolBinding": "JSONRPC",
                             "protocolVersion": "1.0"}],
    "capabilities": {"streaming": True, "pushNotifications": False,
                     "extensions": [{"uri": "https://contextcompiler.dev/a2a/ext/delegation/v1", "required": False}]},
    "securitySchemes": {"cc": {"httpAuthSecurityScheme": {"scheme": "Bearer",
                                                           "description": "AgentQila credential"}}},
    "securityRequirements": [{"schemes": {"cc": {"list": []}}}],
    "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain", "application/json"],
    "skills": [{"id": "invoice", "name": "Invoices", "description": "Finds an invoice — café", "tags": ["billing"],
                "examples": ["Where is invoice 42?"]}],
    "signatures": [{"protected": "eyJhbGciOiJFUzI1NiJ9", "signature": "upstream"}],
}


def card_sig(card, sk=SK_A, kid=KID_A, typ="JOSE"):
    body = {k: v for k, v in card.items() if k != "signatures"}
    hb = header(kid, typ)
    inp = b64u(hb) + "." + b64u(jcs(body).encode())
    return {"protected": b64u(hb), "signature": b64u(sk.sign(inp.encode()))}


def signed_card(card, **kw):
    out = {k: v for k, v in card.items() if k != "signatures"}
    out["signatures"] = [card_sig(card, **kw)]
    return out


SC = signed_card(CARD)
ODD = {"name": "Odd", "～": 1, "\U0001F600": 2, "z": [2.0, 0.5, -1, 0, 1e20], "a\u0000": "\u001f ",
       "nested": {"b": {"c": None}, "a": True}}
SODD = signed_card(ODD)
case("card-sign", "the republished card carries one detached EdDSA JWS (typ JOSE, kid) over the JCS form of the "
     "card without signatures; upstream signatures are replaced",
     "card_sign", {"seed": b64(SEED_A), "kid": KID_A, "card": CARD}, {"ok": True, "card": SC},
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "card": with_(CARD, signatures=...)}, "out": {"ok": True, "card": SC}},
      {"in": {"seed": b64(SEED_B), "kid": KID_B, "card": CARD},
       "out": {"ok": True, "card": signed_card(CARD, sk=SK_B, kid=KID_B)}},
      {"in": {"seed": b64(SEED_A), "kid": KID_A, "card": {}}, "out": {"ok": True, "card": signed_card({})}}])
case("card-sign-jcs", "JCS orders members by UTF-16 code units and writes numbers as ECMAScript does",
     "card_sign", {"seed": b64(SEED_A), "kid": KID_A, "card": ODD}, {"ok": True, "card": SODD})
case("card-sign-errors", "the kid must be the seed's own; the card must be an object",
     "card_sign", {"seed": b64(SEED_A), "kid": KID_B, "card": CARD}, err("kid_mismatch"),
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "card": c}, "out": err("invalid_card")} for c in [[CARD], "x", None]] +
     [{"in": {"seed": b64(bytes(5)), "kid": KID_A, "card": CARD}, "out": err("invalid_key")},
      {"in": {"seed": b64(SEED_A), "kid": KID_A}, "out": err("invalid_request")},
      {"in": {"seed": b64(SEED_A), "kid": KID_A, "card": CARD, "x": 1}, "out": err("invalid_request")}])
FOREIGN = {"protected": b64u(b'{"alg":"ES256","kid":"upstream","typ":"JOSE"}'), "signature": "c2ln",
           "header": {"jku": "https://acme.example/jwks.json"}}
reordered = {k: SC[k] for k in reversed(list(SC))}
case("card-verify", "a signed card verifies under the signing key; member order and foreign signatures do not "
     "matter",
     "card_verify", {"card": SC, "keys": [KEY_A]}, {"ok": True, "kid": KID_A},
     [{"in": {"card": reordered, "keys": [KEY_B, KEY_A]}, "out": {"ok": True, "kid": KID_A}},
      {"in": {"card": with_(SC, signatures=[FOREIGN] + SC["signatures"]), "keys": [KEY_A]},
       "out": {"ok": True, "kid": KID_A}},
      {"in": {"card": SODD, "keys": [KEY_A]}, "out": {"ok": True, "kid": KID_A}},
      {"in": {"card": with_(SC, signatures=SC["signatures"] + signed_card(CARD, sk=SK_B, kid=KID_B)["signatures"]),
              "keys": [KEY_A]}, "out": {"ok": True, "kid": KID_A}}])
skills2 = copy.deepcopy(CARD["skills"])
skills2[0]["description"] = "Finds an invoice and pays it"
case("card-verify-tampered", "any change to the signed card breaks the signature: a skill description, an added or "
     "removed member, the endpoint, a number",
     "card_verify", {"card": with_(SC, skills=skills2), "keys": [KEY_A]}, ref("invalid_signature"),
     [{"in": {"card": c, "keys": [KEY_A]}, "out": ref("invalid_signature")} for c in [
         with_(SC, iconUrl="https://evil.example/i.png"), with_(SC, version=...),
         with_(SC, supportedInterfaces=[{"url": "https://evil.example/a2a", "protocolBinding": "JSONRPC",
                                         "protocolVersion": "1.0"}]),
         with_(SODD, z=[2.0, 0.5, -1, 0, 1e20, 0]), with_(SODD, name="Odd ")]])
case("card-verify-wrong-kid", "the kid picks the key: a signature by another key under a held kid fails; a kid the "
     "verifier does not hold is unknown_key",
     "card_verify", {"card": with_(SC, signatures=[card_sig(CARD, sk=SK_B, kid=KID_A)]), "keys": [KEY_A]},
     ref("invalid_signature"),
     [{"in": {"card": SC, "keys": [KEY_B]}, "out": ref("unknown_key")},
      {"in": {"card": with_(SC, signatures=[card_sig(CARD, sk=SK_A, kid=KID_B)]), "keys": [KEY_A, KEY_B]},
       "out": ref("invalid_signature")},
      {"in": {"card": with_(SC, signatures=SC["signatures"] + [card_sig(CARD, sk=SK_B, kid=KID_A)]),
              "keys": [KEY_A]}, "out": ref("invalid_signature")}])
case("card-verify-unsigned", "a card without a signature in this form is unsigned: none, an empty list, only foreign "
     "signatures, or an assertion-typed header",
     "card_verify", {"card": CARD, "keys": [KEY_A]}, ref("unsigned"),
     [{"in": {"card": c, "keys": [KEY_A]}, "out": ref("unsigned")} for c in [
         with_(CARD, signatures=...), with_(CARD, signatures=[]), with_(CARD, signatures=[FOREIGN]),
         with_(CARD, signatures=[card_sig(CARD, typ=DTYP)]),
         with_(CARD, signatures=[{"protected": b64u(b'{"alg":"EdDSA","kid":"%s","typ":"JOSE","x":1}'
                                                    % KID_A.encode()), "signature": "x"}])]])
case("card-verify-invalid", "signatures must be a list of {protected, signature, header?} objects; the card an object",
     "card_verify", {"card": with_(SC, signatures={"protected": "x"}), "keys": [KEY_A]}, ref("invalid_card"),
     [{"in": {"card": c, "keys": [KEY_A]}, "out": ref("invalid_card")} for c in [
         with_(SC, signatures=["x"]), with_(SC, signatures=[{"protected": SC["signatures"][0]["protected"]}]),
         with_(SC, signatures=[dict(SC["signatures"][0], extra=1)]),
         with_(SC, signatures=[dict(SC["signatures"][0], header="x")]),
         with_(SC, signatures=[{"protected": 1, "signature": "x"}]), [SC], "x"]] +
     [{"in": {"card": with_(SC, signatures=[FOREIGN] * 17), "keys": [KEY_A]}, "out": ref("card_too_large")},
      {"in": {"card": with_(SC, signatures=[dict(SC["signatures"][0], signature=SC["signatures"][0]["signature"]
                                                 + "A")]), "keys": [KEY_A]}, "out": ref("invalid_signature")},
      {"in": {"card": SC}, "out": err("invalid_request")},
      {"in": {"card": SC, "keys": []}, "out": err("invalid_request")}])

# ---- jwk ------------------------------------------------------------------------------------------------------------
jwk = lambda pub, kid: {"alg": "EdDSA", "crv": "Ed25519", "kid": kid, "kty": "OKP", "use": "sig", "x": b64u(pub)}
case("a2a-jwk", "the public JWK (RFC 8037) of the install's A2A signing key",
     "a2a_jwk", {"seed": b64(SEED_A)}, {"ok": True, "jwk": jwk(PUB_A, KID_A)},
     [{"in": {"seed": b64(SEED_B)}, "out": {"ok": True, "jwk": jwk(PUB_B, KID_B)}},
      {"in": {"seed": "x"}, "out": err("invalid_key")}])

# ---- ticket lineage (C3 R4 Task 7 fix round 1) ---------------------------------------------------------------------
P1, P2 = ticket(bytes([1] * 32)), ticket(bytes([2] * 32))
LIN = row(lineage=[thash(P1), thash(P2)], chain=["usr_alice", "asset_agent_a", "asset_agent_x", "asset_agent_b"],
          depth=3)
anc = lambda t, **kw: with_({"ticket_hash": thash(t), "expires_at": NOW + 600, "ended_at": None, "task_open": True}, **kw)
LIVE = [anc(P1), anc(P2)]
case("ticket-lineage", "a ticket is live only while every ticket of its own lineage is live: an ancestor ended, "
     "expired, of a closed task, or not found ends it; the lineage is checked as part of the row",
     "ticket_admit", facts(row=LIN, ancestors=LIVE), ADMIT | {"chain": LIN["chain"], "depth": 3},
     [{"in": facts(row=LIN, ancestors=[LIVE[1], LIVE[0]]), "out": ADMIT | {"chain": LIN["chain"], "depth": 3}},
      {"in": facts(row=LIN, ancestors=[anc(P1, ended_at=NOW - 5), LIVE[1]]), "out": deny("ticket_ended")},
      {"in": facts(row=LIN, ancestors=[LIVE[0], anc(P2, task_open=False)]), "out": deny("ticket_ended")},
      {"in": facts(row=LIN, ancestors=[LIVE[0], anc(P2, expires_at=NOW)]), "out": deny("ticket_ended")},
      {"in": facts(row=LIN, ancestors=[LIVE[0]]), "out": deny("ticket_ended")},
      {"in": facts(row=LIN), "out": deny("ticket_ended")},
      {"in": facts(ancestors=[anc(P1, ended_at=1)]), "out": ADMIT},  # an ancestor outside the lineage is not read
      {"in": facts(row=with_(LIN, lineage=[thash(P1), thash(P1)]), ancestors=LIVE), "out": deny("ticket_invalid")},
      {"in": facts(row=with_(LIN, lineage=[thash(T1)]), ancestors=LIVE), "out": deny("ticket_invalid")},
      {"in": facts(row=with_(LIN, lineage=[thash(P1).upper()]), ancestors=LIVE), "out": deny("ticket_invalid")},
      {"in": facts(row=row(lineage=[thash(P1), thash(P2)]), ancestors=LIVE), "out": deny("ticket_invalid")},
      {"in": facts(row=LIN, ancestors=[anc(P1, ended_at=NOW - 5), LIVE[1]], epoch=1), "out": deny("ticket_ended")},
      {"in": facts(row=LIN, ancestors=[with_(LIVE[0], x=1)]), "out": err("invalid_request")},
      {"in": facts(row=LIN, ancestors=[with_(LIVE[0], ended_at=...)]), "out": err("invalid_request")}])

# ---- self-check against a third implementation: PyJWT verifies every signed assertion with the JWK ------------------
try:
    import jwt
    from jwt.algorithms import OKPAlgorithm
    for j, c in [(J2, C2), (J4, C4), (JP, CP), (J1, C1)]:
        pk = OKPAlgorithm.from_jwk(json.dumps(jwk(PUB_A, KID_A)))
        got = jwt.decode(j, pk, algorithms=["EdDSA"], audience=AGENT, issuer=ISS,
                         options={"verify_exp": False, "verify_iat": False})
        assert got == c, (got, c)
        assert jwt.get_unverified_header(j) == {"alg": "EdDSA", "kid": KID_A, "typ": DTYP}
except ImportError:
    print("PyJWT not installed: self-check skipped")

for name in os.listdir(OUT):
    if name.endswith(".json"):
        os.remove(os.path.join(OUT, name))
for i, (slug, c) in enumerate(cases, 1):
    with open(os.path.join(OUT, f"{i:02d}-{slug}.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(c, f, indent=1, ensure_ascii=False)
        f.write("\n")
print(f"{len(cases)} cases")
