"""Generate cc-identity contract 4 runtime conformance cases independently of the Rust code (Python `cryptography`).

Usage (regenerates every case here; needs `cryptography`): python make_cases.py crates/cc-identity/tests/conformance/runtime
Token: ccrt1.<kind>.<kid>.<b64url(canonical payload)>.<b64url(Ed25519 sig over 'ccrt1.<kind>.<kid>.' + payload bytes)>
kid:   rk_ + hex(SHA-256(public key))[:16]
"""
import base64, hashlib, json, os, sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)

SEED_A = bytes(range(32))
SEED_B = bytes([7] * 32)
b64 = lambda b: base64.b64encode(b).decode()
b64u = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")


def key(seed):
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return sk, pub, "rk_" + hashlib.sha256(pub).hexdigest()[:16]


SK_A, PUB_A, KID_A = key(SEED_A)
SK_B, PUB_B, KID_B = key(SEED_B)
KEY_A = {"kid": KID_A, "public": b64(PUB_A)}
KEY_B = {"kid": KID_B, "public": b64(PUB_B)}


def canonical(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def token_raw(sk, kind, kid, payload_bytes):
    prefix = f"ccrt1.{kind}.{kid}."
    return f"{prefix}{b64u(payload_bytes)}.{b64u(sk.sign(prefix.encode() + payload_bytes))}"


def token(sk, kid, kind, payload):
    return token_raw(sk, kind, kid, canonical(payload))


NOW = 1_700_000_000
BUNDLE = {"v": 1, "iss": "inst_main", "aud": ["sp_app", "tok_alice"], "sub": "sp_app", "chain": ["sp_app"],
          "org": "org_acme", "workspace": "ws_eng", "policy_version": 7, "auth_epoch": 3, "iat": NOW,
          "ttl_s": 120, "body": {"role": "member", "projects": ["prj_a", "prj_b"], "name": "Zoë Café",
                                  "budget": {"has_budget": True, "enforce": True, "warn_pct": 80}, "note": None}}
LEASE = {"lease_id": "ls_01", "iss": "inst_main", "aud": ["sp_app"], "workspace": "ws_eng", "micros": 2_000_000,
         "spent_snapshot_micros": 150_000, "limit_micros": 50_000_000, "warn_pct": 80, "enforce": True, "iat": NOW,
         "ttl_s": 60}
EXPECT_B = {"kind": "bundle", "iss": "inst_main", "aud": ["tok_alice", "sp_app"], "now_server": NOW + 5}
EXPECT_L = {"kind": "lease", "iss": "inst_main", "aud": ["sp_app"], "now_server": NOW + 5}
T_BUNDLE = token(SK_A, KID_A, "bundle", BUNDLE)
T_LEASE = token(SK_A, KID_A, "lease", LEASE)
# now_server is 5 s after iat: the answered ttl_s is min(ttl_s, 300) less the bundle's age.
OK_B = {"ok": True, "payload": BUNDLE, "ttl_s": 115}
OK_L = {"ok": True, "payload": LEASE, "ttl_s": 55}
FULL_B = {"ok": True, "payload": BUNDLE, "ttl_s": 120}
INVALID = {"ok": False, "refuse": "invalid_bundle"}
ref = lambda code: {"ok": False, "refuse": code}
err = lambda code: {"ok": False, "error": code}


def verify(tok, keys=None, expect=None):
    return {"token": tok, "keys": keys if keys is not None else [KEY_A], "expect": expect or EXPECT_B}


def flip(s, i):
    c = s[i]
    return s[:i] + ("B" if c != "B" else "C") + s[i + 1:]


def with_(d, **kw):
    out = dict(d)
    for k, v in kw.items():
        if v is ...:
            out.pop(k, None)
        else:
            out[k] = v
    return out


cases = []


def case(slug, name, op, inp, out, also=()):
    cases.append((slug, {"name": name, "op": op, "in": inp, "out": out, **({"also": list(also)} if also else {})}))


# --- keygen ---------------------------------------------------------------------------------------------------------
case("keygen-from-seed", "a 32-byte seed gives its kid (rk_ + 16 hex of SHA-256(public)) and the raw public key",
     "runtime_keygen", {"seed": b64(SEED_A)}, {"ok": True, "kid": KID_A, "public_b64": b64(PUB_A)},
     [{"in": {"seed": b64(SEED_B)}, "out": {"ok": True, "kid": KID_B, "public_b64": b64(PUB_B)}}])
case("keygen-invalid-seed", "a seed that is not standard base64 of exactly 32 bytes is invalid_key",
     "runtime_keygen", {"seed": b64(bytes(31))}, err("invalid_key"),
     [{"in": {"seed": b64(bytes(33))}, "out": err("invalid_key")},
      {"in": {"seed": "not base64!"}, "out": err("invalid_key")},
      {"in": {"seed": b64(SEED_A), "extra": 1}, "out": err("invalid_request")},
      {"in": {}, "out": err("invalid_request")}])

# --- sign -----------------------------------------------------------------------------------------------------------
case("sign-bundle", "signing a bundle is deterministic: ccrt1.bundle.<kid>.<b64url(canonical)>.<b64url(Ed25519)>",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": BUNDLE},
     {"ok": True, "token": T_BUNDLE})
case("sign-lease", "a lease is signed the same way under kind lease",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "lease", "payload": LEASE},
     {"ok": True, "token": T_LEASE},
     [{"in": {"seed": b64(SEED_B), "kid": KID_B, "kind": "lease", "payload": LEASE},
       "out": {"ok": True, "token": token(SK_B, KID_B, "lease", LEASE)}}])
reordered = {k: BUNDLE[k] for k in reversed(list(BUNDLE))}
case("sign-canonical-sorted-keys", "the signed bytes are canonical: keys sorted at every depth, no whitespace, "
     "non-ASCII as UTF-8",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": reordered},
     {"ok": True, "token": T_BUNDLE})
case("sign-refuses-non-integers", "a float anywhere in the payload is invalid_payload (integers only)",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle",
                      "payload": with_(BUNDLE, body={"warn_pct": 0.8})}, err("invalid_payload"),
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "lease", "payload": with_(LEASE, micros=1.0)},
       "out": err("invalid_payload")},
      {"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "lease", "payload": with_(LEASE, micros=1e3)},
       "out": err("invalid_payload")}])
case("sign-refuses-non-nfc", "a string or key that is not already NFC is invalid_payload (never normalised)",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle",
                      "payload": with_(BUNDLE, body={"name": "Café"})}, err("invalid_payload"),
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": with_(BUNDLE, body={"Café": 1})},
       "out": err("invalid_payload")},
      {"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": with_(BUNDLE, body={"name": "Café"})},
       "out": {"ok": True, "token": token(SK_A, KID_A, "bundle", with_(BUNDLE, body={"name": "Café"}))}}])
case("sign-kid-must-match-seed", "a kid that is not the seed's own is kid_mismatch",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_B, "kind": "bundle", "payload": BUNDLE}, err("kid_mismatch"),
     [{"in": {"seed": b64(bytes(5)), "kid": KID_A, "kind": "bundle", "payload": BUNDLE}, "out": err("invalid_key")}])
case("sign-refuses-bad-claims", "iss, aud, iat and ttl_s are required and typed; kid and kind belong to the "
     "signed header, not the payload",
     "runtime_sign", {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": with_(BUNDLE, aud=...)},
     err("invalid_payload"),
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle", "payload": p}, "out": err("invalid_payload")}
      for p in [with_(BUNDLE, iss=...), with_(BUNDLE, iss=""), with_(BUNDLE, aud=[]), with_(BUNDLE, aud="sp_app"),
                with_(BUNDLE, aud=["sp_app", 5]), with_(BUNDLE, aud=["sp_app", "sp_app"]), with_(BUNDLE, iat=-1), with_(BUNDLE, iat="1"),
                with_(BUNDLE, ttl_s=0), with_(BUNDLE, ttl_s=...), with_(BUNDLE, kid=KID_A),
                with_(BUNDLE, kind="bundle"), [BUNDLE], "x"]] +
     [{"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "policy", "payload": BUNDLE}, "out": err("invalid_request")},
      {"in": {"seed": b64(SEED_A), "kid": KID_A, "kind": "bundle"}, "out": err("invalid_request")}])

# --- verify ---------------------------------------------------------------------------------------------------------
case("verify-bundle", "a valid bundle answers its payload and its ttl_s",
     "runtime_verify", verify(T_BUNDLE), OK_B,
     [{"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["sp_app", "tok_alice"])), "out": OK_B},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=...)), "out": FULL_B}])
case("verify-lease", "a valid lease answers its payload", "runtime_verify", verify(T_LEASE, expect=EXPECT_L), OK_L)
hb = T_BUNDLE.split(".")
case("verify-flipped-payload-byte", "one changed character in the payload is invalid_bundle",
     "runtime_verify", verify(".".join(hb[:3] + [flip(hb[3], 40), hb[4]])), INVALID,
     [{"in": verify(".".join(hb[:3] + [flip(hb[3], 0), hb[4]])), "out": INVALID},
      {"in": verify(".".join(hb[:3] + [flip(hb[3], len(hb[3]) - 2), hb[4]])), "out": INVALID}])
case("verify-flipped-signature-byte", "one changed character in the signature is invalid_bundle",
     "runtime_verify", verify(".".join(hb[:4] + [flip(hb[4], 3)])), INVALID,
     [{"in": verify(".".join(hb[:4] + [flip(hb[4], 0)])), "out": INVALID}])
case("verify-other-kid", "a token under a kid the host does not hold is unknown_key",
     "runtime_verify", verify(token(SK_B, KID_B, "bundle", BUNDLE)), ref("unknown_key"),
     [{"in": verify(".".join(hb[:2] + [KID_B] + hb[3:]), keys=[KEY_A, KEY_B]), "out": INVALID},
      {"in": verify(token(SK_B, KID_A, "bundle", BUNDLE)), "out": INVALID}])
case("verify-two-live-keys", "two live keys (rotation): a token under either verifies",
     "runtime_verify", verify(T_BUNDLE, keys=[KEY_B, KEY_A]), OK_B,
     [{"in": verify(token(SK_B, KID_B, "bundle", BUNDLE), keys=[KEY_A, KEY_B]), "out": OK_B},
      {"in": verify(T_BUNDLE, keys=[KEY_A, KEY_A]), "out": err("invalid_request")}])
RT_ONLY = with_(BUNDLE, aud=["sp_app"])
case("verify-wrong-audience", "aud must equal the expected set exactly (order aside): another person's bundle, a "
     "runtime-only bundle under acting_as, or a person's bundle without acting_as is wrong_audience",
     "runtime_verify", verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["sp_app", "tok_bob"])), ref("wrong_audience"),
     [{"in": verify(token(SK_A, KID_A, "bundle", RT_ONLY), expect=with_(EXPECT_B, aud=["sp_app", "tok_bob"])),
       "out": ref("wrong_audience")},
      {"in": verify(token(SK_A, KID_A, "bundle", RT_ONLY), expect=with_(EXPECT_B, aud=["sp_app", "tok_alice"])),
       "out": ref("wrong_audience")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["sp_app"])), "out": ref("wrong_audience")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["tok_alice"])), "out": ref("wrong_audience")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["sp_app", "tok_alice", "tok_bob"])),
       "out": ref("wrong_audience")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["SP_APP", "tok_alice"])), "out": ref("wrong_audience")},
      {"in": verify(token(SK_A, KID_A, "bundle", RT_ONLY), expect=with_(EXPECT_B, aud=["sp_app"])),
       "out": {"ok": True, "payload": RT_ONLY, "ttl_s": 115}},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(with_(BUNDLE, aud=["sp_app", "sp_app"])))),
       "out": INVALID},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=["sp_app", "sp_app", "tok_alice"])),
       "out": err("invalid_request")}])
case("verify-wrong-issuer", "another install's iss is wrong_issuer",
     "runtime_verify", verify(T_BUNDLE, expect=with_(EXPECT_B, iss="inst_other")), ref("wrong_issuer"))
case("verify-lease-as-bundle", "a lease presented as a bundle (and the reverse) is wrong_kind",
     "runtime_verify", verify(T_LEASE, expect=EXPECT_B), ref("wrong_kind"),
     [{"in": verify(T_BUNDLE, expect=EXPECT_L), "out": ref("wrong_kind")},
      {"in": verify(".".join([hb[0], "lease"] + hb[2:]), expect=EXPECT_L), "out": INVALID}])
case("verify-iat-window", "iat more than 300 s from now_server either way is bundle_expired; a bundle whose age "
     "has used up its ttl_s is bundle_expired; a future iat (within 300 s) has age 0",
     "runtime_verify", verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW + 301)), ref("bundle_expired"),
     [{"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW + 300)), "out": ref("bundle_expired")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW + 120)), "out": ref("bundle_expired")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW + 119)), "out": with_(FULL_B, ttl_s=1)},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW)), "out": FULL_B},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW - 300)), "out": FULL_B},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=NOW - 301)), "out": ref("bundle_expired")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=-9223372036854775808)), "out": ref("bundle_expired")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=9223372036854775807)), "out": ref("bundle_expired")}])
long = with_(BUNDLE, ttl_s=3600)
huge = with_(BUNDLE, ttl_s=18446744073709551615)
case("verify-ttl-clamped", "ttl_s above 300 counts as 300, less the bundle's age at now_server (the host adds the "
     "answer to its monotonic fetch time)",
     "runtime_verify", verify(token(SK_A, KID_A, "bundle", long)), {"ok": True, "payload": long, "ttl_s": 295},
     [{"in": verify(token(SK_A, KID_A, "bundle", huge)), "out": {"ok": True, "payload": huge, "ttl_s": 295}},
      {"in": verify(token(SK_A, KID_A, "bundle", with_(BUNDLE, ttl_s=300))),
       "out": {"ok": True, "payload": with_(BUNDLE, ttl_s=300), "ttl_s": 295}},
      {"in": verify(token(SK_A, KID_A, "bundle", huge), expect=with_(EXPECT_B, now_server=...)),
       "out": {"ok": True, "payload": huge, "ttl_s": 300}}])
case("verify-trailing-data", "a fifth dot part, bytes after the JSON or a longer signature are invalid_bundle",
     "runtime_verify", verify(T_BUNDLE + ".x"), INVALID,
     [{"in": verify(T_BUNDLE + "A"), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE) + b" ")), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE) + b"{}")), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE) + b"\n")), "out": INVALID}])
noncanon = json.dumps(BUNDLE, separators=(",", ":"), ensure_ascii=False).encode()  # insertion order, not sorted
spaced = json.dumps(BUNDLE, sort_keys=True, ensure_ascii=False).encode()
escaped = json.dumps(BUNDLE, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
case("verify-non-canonical", "a validly signed payload whose bytes are not canonical (re-ordered keys, whitespace, "
     "escaped non-ASCII) is invalid_bundle",
     "runtime_verify", verify(token_raw(SK_A, "bundle", KID_A, noncanon)), INVALID,
     [{"in": verify(token_raw(SK_A, "bundle", KID_A, spaced)), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, escaped)), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE).replace(b'"ttl_s":120', b'"ttl_s":120.0'))),
       "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE).replace(b'"ttl_s":120', b'"ttl_s":1.2e2'))),
       "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(BUNDLE).replace(b'"auth_epoch":3', b'"auth_epoch":-0'))),
       "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A,
                              canonical(with_(BUNDLE, body={"name": "Café"})))), "out": INVALID}])
c = canonical(BUNDLE)
dup_tail = c.replace(b'"iss":"inst_main"', b'"iss":"inst_other","iss":"inst_main"')
dup_head = c.replace(b'"iss":"inst_main"', b'"iss":"inst_main","iss":"inst_main"')
case("verify-duplicate-keys", "a validly signed payload with a repeated key is invalid_bundle",
     "runtime_verify", verify(token_raw(SK_A, "bundle", KID_A, dup_tail)), INVALID,
     [{"in": verify(token_raw(SK_A, "bundle", KID_A, dup_head)), "out": INVALID},
      {"in": verify(token_raw(SK_A, "bundle", KID_A,
                              c.replace(b'"role":"member"', b'"role":"member","role":"admin"'))), "out": INVALID}])
case("verify-bad-claims", "a validly signed payload without typed iss / aud / iat / ttl_s, or with kid or kind, "
     "is invalid_bundle",
     "runtime_verify", verify(token_raw(SK_A, "bundle", KID_A, canonical(with_(BUNDLE, aud=...)))), INVALID,
     [{"in": verify(token_raw(SK_A, "bundle", KID_A, canonical(p))), "out": INVALID}
      for p in [with_(BUNDLE, iss=5), with_(BUNDLE, aud="sp_app"), with_(BUNDLE, iat=-5), with_(BUNDLE, ttl_s=0),
                with_(BUNDLE, kid=KID_A), with_(BUNDLE, kind="bundle"), [BUNDLE], "bundle"]] +
     [{"in": verify(token_raw(SK_A, "bundle", KID_A, b"\xff\xfe")), "out": INVALID}])
case("verify-malformed", "anything that is not ccrt1.<kind>.<kid>.<payload>.<signature> is invalid_bundle",
     "runtime_verify", verify(""), INVALID,
     [{"in": verify(t), "out": INVALID} for t in [
         "ccrt1", ".".join(hb[:4]), ".".join(["ccrt2"] + hb[1:]), ".".join([hb[0], "policy"] + hb[2:]),
         ".".join(hb[:2] + ["rk_é"] + hb[3:]), ".".join(hb[:2] + [""] + hb[3:]),
         ".".join(hb[:3] + [hb[3] + "="] + hb[4:]), ".".join(hb[:4] + [hb[4] + "=="]),
         ".".join(hb[:4] + [hb[4][:-1]]), ".".join(hb[:3] + ["!!!!", hb[4]]), T_BUNDLE.replace(".", "..", 1),
         " " + T_BUNDLE]])
MAX_TOKEN = 5 + 1 + 6 + 1 + 64 + 1 + (4 * 512 * 1024 + 2) // 3 + 1 + 86
big = f"ccrt1.bundle.{KID_A}." + "A" * (MAX_TOKEN - len(f"ccrt1.bundle.{KID_A}.") - 87 + 1) + "." + hb[4]
assert len(big) == MAX_TOKEN + 1, (len(big), MAX_TOKEN)
case("verify-oversize", "a token longer than a 512 KiB payload can make is invalid_bundle without being read",
     "runtime_verify", verify(big), INVALID)
case("verify-invalid-requests", "a host bug (keys, expect, unknown fields) is an error, never a verdict",
     "runtime_verify", verify(T_BUNDLE, keys=[]), err("invalid_request"),
     [{"in": verify(T_BUNDLE, keys=[{"kid": KID_A, "public": b64(PUB_A[:31])}]), "out": err("invalid_key")},
      {"in": verify(T_BUNDLE, keys=[{"kid": KID_A, "public": "not base64!"}]), "out": err("invalid_key")},
      {"in": verify(T_BUNDLE, keys=[{"kid": "bad kid", "public": b64(PUB_A)}]), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, keys=[with_(KEY_A, extra=1)]), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, keys=[{"kid": f"k{i}", "public": b64(PUB_A)} for i in range(17)]),
       "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=[])), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, aud=...)), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, iss="")), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, kind="policy")), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, extra=1)), "out": err("invalid_request")},
      {"in": verify(T_BUNDLE, expect=with_(EXPECT_B, now_server=None)), "out": err("invalid_request")},
      {"in": with_(verify(T_BUNDLE), extra=1), "out": err("invalid_request")},
      {"in": with_(verify(T_BUNDLE), token=5), "out": err("invalid_request")}])
FF = bytes([0xFF] * 32)
KID_FF = "rk_" + hashlib.sha256(FF).hexdigest()[:16]
case("verify-key-is-not-a-point", "a 32-byte public key that cannot verify anything refuses the token",
     "runtime_verify", verify(token_raw(SK_A, "bundle", KID_FF, canonical(BUNDLE)), keys=[{"kid": KID_FF, "public": b64(FF)}]),
     INVALID,
     [{"in": verify(T_BUNDLE, keys=[{"kid": KID_A, "public": b64(PUB_B)}]), "out": err("invalid_key")},
      {"in": verify(T_BUNDLE, keys=[KEY_A, {"kid": "rk_0000000000000000", "public": b64(PUB_B)}]),
       "out": err("invalid_key")},
      {"in": verify(T_BUNDLE, keys=[{"kid": KID_A, "public": b64(FF)}]), "out": err("invalid_key")}])
case("roundtrip-unicode-and-big-integers", "NFC non-ASCII, escapes and 64-bit integers survive sign and verify",
     "runtime_verify", verify(token(SK_A, KID_A, "bundle", with_(BUNDLE, body={
         "s": "tab\there \"q\" \\ / \u0001 \u007f é 中 \U0001F600", "max": 18446744073709551615,
         "min": -9223372036854775808, "nested": [[[]], {}, [None, True, False]]}))),
     {"ok": True, "ttl_s": 115, "payload": with_(BUNDLE, body={
         "s": "tab\there \"q\" \\ / \u0001 \u007f é 中 \U0001F600", "max": 18446744073709551615,
         "min": -9223372036854775808, "nested": [[[]], {}, [None, True, False]]})})
case("v4-ops-unknown-before-v4", "every contract 4 op is unknown_op at versions 1 to 3; version 5 is unsupported",
     "runtime_keygen", {"v": 3, "seed": b64(SEED_A)}, err("unknown_op"),
     [{"op": op, "in": {"v": v}, "out": err("unknown_op")}
      for v in (1, 2, 3) for op in ("runtime_keygen", "runtime_sign", "runtime_verify")] +
     [{"op": "runtime_keygen", "in": {"v": 8, "seed": b64(SEED_A)}, "out": err("unsupported_version")}])
case("v4-answers-older-ops-unchanged", "contract 4 answers versions 1 to 3's ops as they do",
     "secret_check", {"secret": "scim-token-for-tests-only",
                      "hash": "d9ef4d0e98b534c30422ff869bc36cbb47f5818e420370e0a2fc3fab53716fe4"},
     {"ok": True, "matches": True},
     [{"op": "gateway_hop_verify", "in": {"key": "Z2F0ZXdheS1hc3NlcnRpb24tc2VjcmV0LTMyYnl0ZXM=", "hop": "v1.x",
                                          "now": 0}, "out": {"ok": True, "valid": False, "reason": "malformed"}}])

for i, (slug, c) in enumerate(cases, 1):
    with open(os.path.join(OUT, f"{i:02d}-{slug}.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(c, f, indent=1, ensure_ascii=False)
        f.write("\n")
print(len(cases), "cases;", KID_A, KID_B)
