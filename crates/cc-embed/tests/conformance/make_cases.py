"""Generate the cc-embed contract 1 conformance cases independently of the Rust code.

Usage (needs `cryptography`): python make_cases.py crates/cc-embed/tests/conformance
Writes bundle/, ingest/ and lease/ case files `{name, why, op, in, out, exact?, absent?}`: the request is
`{"v": 1, "op": op, ...in}`; the answer must equal `out` (`exact: true`) or contain it (objects compared key by key,
arrays and scalars exactly); `absent` lists strings that must not appear in the answer (case-insensitive).
Every expected value below is written out by hand from the plan's rules; digests, canonical sizes and signatures are
computed here with hashlib / json / cryptography, never by the crate under test.
"""
import base64, copy, hashlib, json, os, sys
from datetime import datetime, timezone
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

OUT = sys.argv[1]


def canonical(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(ws, name):
    return hashlib.sha256(b"cc-embed/tool/v1\0" + ws.encode() + b"\0" + name.encode()).hexdigest()[:32]


def write(sub, n, slug, why, op, inp, out, exact=True, absent=None):
    d = os.path.join(OUT, sub)
    os.makedirs(d, exist_ok=True)
    case = {"name": slug, "why": why, "op": op, "in": inp, "out": out, "exact": exact}
    if absent:
        case["absent"] = absent
    with open(os.path.join(d, f"{n:02d}-{slug}.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(case, f, indent=1, ensure_ascii=False)
        f.write("\n")


# --- the install's facts: workspace ws_a, plus another tenant's rows marked ZZ_OTHER everywhere --------------------

NODES = [
    {"id": "org_default", "name": "Default org"},
    {"id": "cat_eng", "parent": "org_default", "name": "Engineering"},
    {"id": "ns_eng", "parent": "cat_eng", "name": "Eng"},
    {"id": "ns_ops", "parent": "cat_eng", "name": "Ops"},
    {"id": "ns_data", "parent": "cat_eng", "name": "Data"},
    {"id": "cat_zz_other", "parent": "org_default", "name": "ZZ_OTHER catalog"},
    {"id": "ns_zz_other", "parent": "cat_zz_other", "name": "ZZ_OTHER namespace"},
]
WORKSPACES = {
    "workspaces": [
        {"id": "ws_a", "name": "Alpha"},
        {"id": "ws_zz_other", "name": "ZZ_OTHER workspace"},
        {"id": "ws_old", "name": "Old", "status": "archived"},
    ],
    "bindings": [
        {"workspace": "ws_a", "catalog": "cat_eng"},
        {"workspace": "ws_zz_other", "catalog": "cat_zz_other"},
    ],
}
TOOLS = {
    "registry": [
        {"asset_id": "asset_search", "kind": "tool", "name": "search", "namespace": "ns_eng"},
        {"asset_id": "asset_deploy", "kind": "tool", "name": "deploy", "namespace": "ns_ops"},
        {"asset_id": "asset_query", "kind": "tool", "name": "query", "namespace": "ns_data"},
        {"asset_id": "asset_github", "kind": "mcp_server", "name": "github", "namespace": "ns_eng"},
        {"asset_id": "asset_zz_other_tool", "kind": "tool", "name": "ZZ_OTHER_secret_tool", "namespace": "ns_zz_other"},
        {"asset_id": "asset_zz_other_srv", "kind": "mcp_server", "name": "ZZ_OTHER_srv", "namespace": "ns_zz_other"},
    ],
    "unregistered": "allow",
}
PROJECTS = {
    "projects": [
        {"id": "prj_alpha", "workspace": "ws_a", "name": "Alpha", "kind": "team", "members": ["alice", "sp_app"]},
        {"id": "prj_ops", "workspace": "ws_a", "name": "Ops", "kind": "team", "members": ["alice"]},
        {"id": "prj_old", "workspace": "ws_a", "name": "Old", "kind": "team", "status": "archived",
         "members": ["alice", "sp_app"]},
        {"id": "prj_alice_home", "workspace": "ws_a", "name": "Alice", "kind": "personal", "owner": "alice"},
        {"id": "prj_sp_app_home", "workspace": "ws_a", "name": "App", "kind": "personal", "owner": "sp_app"},
        {"id": "prj_bob_home", "workspace": "ws_a", "name": "Bob", "kind": "personal", "owner": "bob"},
        {"id": "prj_zz_other", "workspace": "ws_zz_other", "name": "ZZ_OTHER project", "kind": "team",
         "members": ["alice", "sp_app"]},
    ]
}


def rule(rid, name, value):
    return {"id": rid, "name": name, "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": value}]}, "then": [{"action": "warn"}]}


RULES = [
    {"level": "workspace", "scope": "ws_a", "rule": rule("ws-guard", "Alpha over $5", 5)},
    {"level": "install", "rule": rule("spend-warn", "Session over $1", 1)},
    {"level": "org", "scope": "org_default", "rule": rule("spend-warn", "Session over $2.50", 2.5)},
    {"level": "org", "scope": "org_zz_other", "rule": rule("ZZ_OTHER_org_rule", "ZZ_OTHER org", 9)},
    {"level": "workspace", "scope": "ws_zz_other", "rule": rule("ZZ_OTHER_ws_rule", "ZZ_OTHER ws", 7)},
]
BUDGETS = [
    {"workspace": "ws_a", "limit_usd": "10.00", "warn_pct": 75, "enforce": "block"},
    {"workspace": "ws_zz_other", "limit_usd": "99.00"},
]
SETTINGS = {
    "install": {"proxy_urls": ["https://cc.example.internal"]},
    "workspaces": [
        {"workspace": "ws_a", "placement": "proxy_or_embedded", "ttl_s": 90, "compression_level": 2,
         "guard_fail": "closed", "vault": {"enabled": True, "types": ["email", "phone"]}, "redact_pii": True,
         "on_secrets": "block", "decision_summary_stored": True},
        {"workspace": "ws_zz_other", "placement": "proxy_or_embedded", "ttl_s": 300,
         "vault": {"types": ["zz_other_type"]}},
    ],
}
FACTS = {"catalog": {"nodes": NODES, "workspaces": WORKSPACES, "tools": TOOLS, "projects": PROJECTS},
         "rules": RULES, "budgets": BUDGETS, "settings": SETTINGS}

SP_APP = {"sub": "sp_app", "kind": "service_principal", "role": "operator",
          "grants": [{"scope": "ns_eng", "privilege": "read"}, {"scope": "ns_data", "privilege": "read"}],
          "memberships": [{"workspace": "ws_a"}]}
ALICE = {"sub": "alice", "role": "operator", "groups": ["grp_zz_other_team"],
         "grants": [{"scope": "ns_eng", "privilege": "read"}, {"scope": "ns_ops", "privilege": "read"},
                    {"scope": "ns_zz_other", "privilege": "read", "via": "grp_zz_other_team"}],
         "memberships": [{"workspace": "ws_a"}, {"workspace": "ws_zz_other", "via": "grp_zz_other_team"}]}
ISSUE = {"iss": "inst_main", "aud": ["tok_sp_app"], "credential_id": "tok_sp_app", "iat": 1_793_000_000,
         "policy_version": 7, "auth_epoch": 3}
ISSUE2 = dict(ISSUE, aud=["tok_sp_app", "tok_alice"])

GRANT = {"allowed": True, "reason": "grant"}
NOT_BOUND = {"reason": "not_bound", "chain_failed": 0}
RULES_TEXT = canonical([rule("spend-warn", "Session over $2.50", 2.5), rule("ws-guard", "Alpha over $5", 5)])


def body(role, projects, exact):
    w = lambda n: digest("ws_a", n)
    return {
        "role": role,
        "projects": projects,
        "tools": {"in_force": True, "policy": "allow", "exact": {w(k): v for k, v in exact.items()},
                  "servers": {w("github"): GRANT, w("ZZ_OTHER_srv"): NOT_BOUND},
                  "whole": {w("github"): GRANT, w("ZZ_OTHER_srv"): NOT_BOUND}},
        "guard": {"rules": RULES_TEXT, "fail": "closed"},
        "moderation": {"fail": "open"},
        "vault": {"enabled": True, "types": ["email", "phone"]},
        # the vault tokenizes, so PII redaction is capped off (the proxy never runs both, Task 4b)
        "provider": {"redact_pii": False, "on_secrets": "block"},
        "budget": {"has_budget": True, "enforce": "block", "warn_pct": 75},
        "compression_level": 2,
        "proxy_urls": ["https://cc.example.internal"],
        "decision_summary_stored": True,
    }


def payload(chain, issue, b):
    return {"v": 1, "iss": issue["iss"], "aud": issue["aud"], "sub": chain[0], "chain": chain, "org": "org_default",
            "workspace": "ws_a", "credential_id": issue["credential_id"], "policy_version": 7, "auth_epoch": 3,
            "iat": issue["iat"], "ttl_s": 90, "body": b}


P1 = payload(["sp_app"], ISSUE, body("operator", {
    "personal": "prj_sp_app_home",
    "enter": [{"id": "prj_alpha", "status": "active"}, {"id": "prj_old", "status": "archived"},
              {"id": "prj_sp_app_home", "status": "active"}]},
    {"search": GRANT, "deploy": {"reason": "no_grant", "asset_id": "asset_deploy", "chain_failed": 0},
     "query": GRANT, "ZZ_OTHER_secret_tool": NOT_BOUND}))
P2 = payload(["alice", "sp_app"], ISSUE2, body("operator", {
    "personal": "prj_alice_home",
    "enter": [{"id": "prj_alice_home", "status": "active"}, {"id": "prj_alpha", "status": "active"},
              {"id": "prj_old", "status": "archived"}, {"id": "prj_ops", "status": "active"}]},
    {"search": GRANT, "deploy": {"reason": "no_grant", "asset_id": "asset_deploy", "chain_failed": 1},
     "query": {"reason": "no_grant", "asset_id": "asset_query", "chain_failed": 0}, "ZZ_OTHER_secret_tool": NOT_BOUND}))
OTHER = ["zz_other", "org_zz_other", "99.00"]


def compile_in(**over):
    base = {"workspace": "ws_a", "org": "org_default", "chain": [SP_APP], "issue": ISSUE,
            "workspace_facts": copy.deepcopy(FACTS)}
    base.update(over)
    return base


def ok_compile(p):
    return {"ok": True, "payload": p, "bytes": len(canonical(p).encode())}


def refuse(code, status):
    return {"ok": False, "refuse": code, "status": status}


def error(code):
    return {"ok": False, "error": code}


# --- bundle compile ------------------------------------------------------------------------------------------------
n = 0


def bc(slug, why, inp, out, **kw):
    global n
    n += 1
    write("bundle", n, slug, why, "bundle_compile", inp, out, **kw)


bc("compile-single-link", "the runtime's own chain: its verdicts, its projects, the workspace's merged rules, budget "
   "facts and settings; tool names only as workspace-salted digests; nothing of ws_zz_other or org_zz_other",
   compile_in(), ok_compile(P1), absent=OTHER + ["ZZ_OTHER_secret_tool", "asset_zz_other", "grp_zz_other", "ns_eng",
                                                 "cat_eng"])
bc("compile-two-link-intersection", "acting_as: chain [alice, sp_app]; a tool passes only when both links may use it "
   "(deploy: alice yes, app no; query: app yes, alice no); projects are the origin's (as the proxy's prj_enter)",
   compile_in(chain=[ALICE, SP_APP], issue=ISSUE2), ok_compile(P2),
   absent=OTHER + ["ZZ_OTHER_secret_tool", "asset_zz_other", "grp_zz_other"])
f = copy.deepcopy(FACTS)
f["catalog"]["projects"]["projects"].append(
    {"id": "prj_zz_other_alice", "workspace": "ws_zz_other", "name": "ZZ_OTHER alice", "kind": "personal",
     "owner": "alice"})
bc("compile-other-tenant-rows-never-leak", "every row of another workspace or org in the input (catalog, binding, "
   "tool registrations, projects incl. the person's own personal project there, rules, budget, settings, the "
   "person's grants and memberships there) leaves no byte in the bundle",
   compile_in(chain=[ALICE, SP_APP], issue=ISSUE2, workspace_facts=f), ok_compile(P2),
   absent=OTHER + ["ZZ_OTHER", "prj_zz", "asset_zz", "grp_zz", "ws_zz", "cat_zz", "ns_zz"])
bc("compile-not-a-member", "the runtime principal asks for a workspace it is not a member of",
   compile_in(workspace="ws_zz_other"), refuse("workspace_not_permitted", 403), absent=OTHER + ["ZZ_OTHER"])
bad = dict(SP_APP, sub="sp_stranger", memberships=[{"workspace": "ws_zz_other"}])
bc("compile-chain-link-not-a-member", "acting_as: the person is a member, the runtime principal is not",
   compile_in(chain=[ALICE, bad], issue=ISSUE2), refuse("workspace_not_permitted", 403))
bc("compile-unknown-workspace", "a workspace the catalog does not know answers as a non-member",
   compile_in(workspace="ws_nowhere", chain=[dict(SP_APP, memberships=[{"workspace": "ws_nowhere"}])]),
   refuse("workspace_not_permitted", 403))
bc("compile-archived-workspace", "an archived workspace answers as a non-member",
   compile_in(workspace="ws_old", chain=[dict(SP_APP, memberships=[{"workspace": "ws_old"}])]),
   refuse("workspace_not_permitted", 403))
f = copy.deepcopy(FACTS)
f["settings"]["workspaces"][0]["placement"] = "proxy_only"
bc("compile-proxy-only", "the workspace allows the proxy only", compile_in(workspace_facts=f),
   refuse("embedded_not_permitted", 403))
f = copy.deepcopy(FACTS)
del f["settings"]["workspaces"][0]
bc("compile-no-settings-row-is-proxy-only", "no settings row for the workspace: the default, proxy only",
   compile_in(workspace_facts=f), refuse("embedded_not_permitted", 403))
cap = len(canonical(P1).encode())
bc("compile-size-cap", "a canonical payload over the cap is refused 413; exactly at the cap it is issued",
   compile_in(max_bundle_bytes=cap - 1), refuse("bundle_too_large", 413))
bc("compile-size-cap-exact", "a payload exactly at the cap is issued", compile_in(max_bundle_bytes=cap), ok_compile(P1))
bc("compile-group-link", "a group never acts", compile_in(chain=[dict(SP_APP, kind="group")]), error("invalid_chain"))
bc("compile-empty-chain", "no chain", compile_in(chain=[]), error("invalid_chain"))
f = copy.deepcopy(FACTS)
f["grants"] = []
bc("compile-unknown-fact-field", "an unknown field in the facts is refused", compile_in(workspace_facts=f),
   error("invalid_request"))
f = copy.deepcopy(FACTS)
f["rules"].append({"level": "workspace", "scope": "ws_a", "rule": {"id": "broken", "name": "x"}})
bc("compile-invalid-rule", "a rule of the workspace that does not load: nothing is issued", compile_in(workspace_facts=f),
   error("invalid_facts"))
f = copy.deepcopy(FACTS)
f["rules"].append({"level": "workspace", "scope": "ws_zz_other", "rule": {"id": "broken", "name": "x"}})
bc("compile-other-workspace-broken-rule-ignored", "another workspace's rules are never read",
   compile_in(workspace_facts=f), ok_compile(P1))
f = copy.deepcopy(FACTS)
f["budgets"].append({"workspace": "ws_a", "limit_usd": "1.00"})
bc("compile-duplicate-budget", "two budget rows for the workspace", compile_in(workspace_facts=f), error("invalid_facts"))
f = copy.deepcopy(FACTS)
f["settings"]["workspaces"][0]["ttl_s"] = 10
bc("compile-ttl-out-of-range", "a bundle lifetime under 30 s", compile_in(workspace_facts=f), error("invalid_facts"))
bc("compile-aud-without-credential", "the credential id must be in the audience",
   compile_in(issue=dict(ISSUE, aud=["tok_other"])), error("invalid_request"))
f = copy.deepcopy(FACTS)
f["catalog"]["tools"]["registry"].append(dict(TOOLS["registry"][0], namespace="ns_missing"))
bc("compile-catalog-does-not-build", "a catalog that does not build issues nothing", compile_in(workspace_facts=f),
   error("invalid_facts"))

# --- bundle parse / tools / open (host side) -----------------------------------------------------------------------
# (numbering continues)


def bp(slug, why, op, inp, out, **kw):
    global n
    n += 1
    write("bundle", n, slug, why, op, inp, out, **kw)


def summary(p):
    b = p["body"]
    return {"iss": p["iss"], "aud": p["aud"], "sub": p["sub"], "chain": p["chain"], "org": p["org"],
            "workspace": p["workspace"], "credential_id": p["credential_id"], "policy_version": 7, "auth_epoch": 3,
            "iat": p["iat"], "ttl_s": p["ttl_s"], "role": b["role"], "projects": b["projects"],
            "tools": {"in_force": True, "policy": "allow"}, "guard": {"rules": 2, "fail": "closed"},
            "moderation": {"fail": "open"}, "vault": b["vault"], "provider": b["provider"], "budget": b["budget"],
            "compression_level": 2, "proxy_urls": b["proxy_urls"], "decision_summary_stored": True}


bp("parse-valid", "a verified payload parses into the runtime's facts", "bundle_parse", {"payload": canonical(P2)},
   {"ok": True, "facts": summary(P2)})
for slug, why, mutate, code in [
    ("parse-unknown-top-field", "an unknown envelope field", lambda p: p.update(extra=1), "invalid_bundle"),
    ("parse-kid-in-payload", "kid lives in the signed header, never in the payload", lambda p: p.update(kid="rk_x"),
     "invalid_bundle"),
    ("parse-unknown-body-field", "an unknown body field", lambda p: p["body"].update(grants=[]), "invalid_bundle"),
    ("parse-unknown-verdict-field", "an unknown field in a verdict",
     lambda p: next(iter(p["body"]["tools"]["exact"].values())).update(name="search"), "invalid_bundle"),
    ("parse-contract-mismatch", "a bundle of another contract", lambda p: p.update(v=2), "unsupported_contract"),
    ("parse-no-contract", "no contract", lambda p: p.pop("v"), "invalid_bundle"),
    ("parse-missing-field", "a missing body field", lambda p: p["body"].pop("budget"), "invalid_bundle"),
    ("parse-bad-digest", "a tool key that is not a digest (a plain name)",
     lambda p: p["body"]["tools"]["exact"].update(search=GRANT), "invalid_bundle"),
    ("parse-unknown-reason", "a verdict reason the gate does not know",
     lambda p: p["body"]["tools"]["exact"].update({digest("ws_a", "x"): {"reason": "because"}}), "invalid_bundle"),
    ("parse-rules-do-not-load", "rules that do not load", lambda p: p["body"]["guard"].update(rules="[{}]"),
     "invalid_bundle"),
    ("parse-personal-not-enterable", "a personal project the chain may not enter",
     lambda p: p["body"]["projects"].update(personal="prj_bob_home"), "invalid_bundle"),
    ("parse-budget-without-enforce", "a budget without its enforce mode",
     lambda p: p["body"]["budget"].pop("enforce"), "invalid_bundle"),
    ("parse-chain-origin-not-sub", "the chain's origin must be the subject", lambda p: p.update(sub="sp_app"),
     "invalid_bundle"),
]:
    p = copy.deepcopy(P2)
    mutate(p)
    bp(slug, why, "bundle_parse", {"payload": canonical(p)}, error(code))
bp("parse-not-json", "not JSON", "bundle_parse", {"payload": "{"}, error("invalid_bundle"))


def v(allowed, reason, asset_id=None, chain_failed=None, unregistered=False, key=None):
    return {"key": key, "allowed": allowed, "reason": reason, "asset_id": asset_id, "chain_failed": chain_failed,
            "unregistered": unregistered}


KEYS = ["search", "deploy", "query", "ZZ_OTHER_secret_tool", "mcp__github__create_issue", "mcp__ZZ_OTHER_srv__x",
        "unknown_tool", "bad key!"]
SERVERS = ["github", "ZZ_OTHER_srv", "other_srv", "github__sub", "bad name"]
KEYS_OUT = [v(True, "grant", key="search"), v(False, "no_grant", "asset_deploy", 1, key="deploy"),
            v(False, "no_grant", "asset_query", 0, key="query"), v(False, "not_bound", None, 0, key="ZZ_OTHER_secret_tool"),
            v(True, "grant", key="mcp__github__create_issue"), v(False, "not_bound", None, 0, key="mcp__ZZ_OTHER_srv__x"),
            v(True, "unregistered", unregistered=True, key="unknown_tool"), v(False, "invalid_tool", key="-")]
SERVERS_OUT = [v(True, "grant", key="github"), v(False, "not_bound", None, 0, key="ZZ_OTHER_srv"),
               v(True, "unregistered", unregistered=True, key="other_srv"), v(True, "grant", key="github__sub"),
               v(False, "invalid_tool", key="-")]
bp("tools-decide", "the host decides keys and whole servers from the bundle alone: exact digest, then the MCP server "
   "readings shortest first, then the policy; a whole server by its own verdict, else a registered shorter reading",
   "bundle_tools", {"payload": canonical(P2), "keys": KEYS, "servers": SERVERS},
   {"ok": True, "keys": KEYS_OUT, "servers": SERVERS_OUT})
p = copy.deepcopy(P2)
p["body"]["tools"]["policy"] = "withhold"
bp("tools-withhold-policy", "under the withhold policy an unregistered key or server is withheld `unregistered`",
   "bundle_tools", {"payload": canonical(p), "keys": ["unknown_tool", "search"], "servers": ["other_srv"]},
   {"ok": True, "keys": [v(False, "unregistered", unregistered=True, key="unknown_tool"), v(True, "grant", key="search")],
    "servers": [v(False, "unregistered", unregistered=True, key="other_srv")]})
p = copy.deepcopy(P2)
p["workspace"] = "ws_b"
bp("tools-digest-is-workspace-salted", "the same bundle under another workspace id finds none of its digests",
   "bundle_tools", {"payload": canonical(p), "keys": ["search"]},
   {"ok": True, "keys": [v(True, "unregistered", unregistered=True, key="search")], "servers": []})

# open: verify (cc-identity contract 4) and parse in one call
sk = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
kid = "rk_" + hashlib.sha256(pub).hexdigest()[:16]
b64u = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
KEY = {"kid": kid, "public": base64.b64encode(pub).decode()}


def token(kind, p):
    raw = canonical(p).encode()
    prefix = f"ccrt1.{kind}.{kid}."
    return f"{prefix}{b64u(raw)}.{b64u(sk.sign(prefix.encode() + raw))}"


T2 = token("bundle", P2)
OPEN = {"token": T2, "keys": [KEY], "iss": "inst_main", "aud": ["tok_alice", "tok_sp_app"],
        "now_server": ISSUE["iat"] + 10}
bp("open-valid", "a signed bundle verifies and parses; ttl_s is the workspace's 90 s less 10 s of age",
   "bundle_open", OPEN, {"ok": True, "facts": summary(P2), "ttl_s": 80})
bp("open-other-audience", "A's bundle presented for the runtime alone", "bundle_open", dict(OPEN, aud=["tok_sp_app"]),
   {"ok": False, "refuse": "wrong_audience"})
bp("open-lease-as-bundle", "a lease is never a bundle", "bundle_open", dict(OPEN, token=token("lease", P2)),
   {"ok": False, "refuse": "wrong_kind"})
p = copy.deepcopy(P2)
p["v"] = 2
bp("open-contract-mismatch", "a correctly signed bundle of another contract", "bundle_open", dict(OPEN, token=token("bundle", p)),
   {"ok": False, "refuse": "unsupported_contract"})
p = copy.deepcopy(P2)
p["body"]["grants"] = ["x"]
bp("open-unknown-field-signed", "a correctly signed bundle with an unknown field", "bundle_open",
   dict(OPEN, token=token("bundle", p)), {"ok": False, "refuse": "invalid_bundle"})
flipped = T2[:-3] + ("A" if T2[-3] != "A" else "B") + T2[-2:]
bp("open-flipped-signature", "a flipped signature byte", "bundle_open", dict(OPEN, token=flipped),
   {"ok": False, "refuse": "invalid_bundle"})
bp("open-bad-key", "a key that does not load", "bundle_open", dict(OPEN, keys=[dict(KEY, public="AAAA")]),
   error("invalid_key"))
bp("open-null-now", "an explicit null now_server is refused", "bundle_open", dict(OPEN, now_server=None),
   error("invalid_request"))

def renamed(v, old, new):
    """`v` with every principal id `old` (a whole JSON string) renamed `new`."""
    return json.loads(json.dumps(v).replace(f'"{old}"', f'"{new}"'))


# principals are user names (USERNAME_RE: an email or UPN has '@'), not ids
AT_APP, AT_ALICE = "app@corp.example", "alice.smith@corp.example"
bc("compile-runtime-principal-with-at", "a runtime credential whose principal is a user name with '@'",
   renamed(compile_in(), "sp_app", AT_APP), ok_compile(renamed(P1, "sp_app", AT_APP)))
two = renamed(renamed(compile_in(chain=[ALICE, SP_APP], issue=ISSUE2), "alice", AT_ALICE), "sp_app", AT_APP)
P2_AT = renamed(renamed(P2, "alice", AT_ALICE), "sp_app", AT_APP)
bc("compile-acting-as-principal-with-at", "acting_as a person whose principal id is their UPN", two, ok_compile(P2_AT))
bp("parse-principals-with-at", "a bundle for principals with '@' parses", "bundle_parse", {"payload": canonical(P2_AT)},
   {"ok": True, "facts": summary(P2_AT)})
f = copy.deepcopy(FACTS)
f["rules"][0]["rule"]["name"] = "Alpha cafe\u0301 over $5"  # decomposed: e + COMBINING ACUTE ACCENT
p = copy.deepcopy(P1)
p["body"]["guard"]["rules"] = canonical([rule("spend-warn", "Session over $2.50", 2.5),
                                         rule("ws-guard", "Alpha caf\u00e9 over $5", 5)])
bc("compile-rule-text-normalised-to-nfc", "rule text that is not NFC is normalised (one rule never stops every bundle "
   "from being signed)", compile_in(workspace_facts=f), ok_compile(p))
bc("compile-principal-bad-char", "a principal id outside the user-name alphabet is refused",
   renamed(compile_in(), "sp_app", "app corp"), error("invalid_chain"))

# C3 R4 Task 7 fix round 1: a bundle compiled under a delegation ticket (`issue.not_after` = the ticket's expiry) lives
# at most 5 s and never past the ticket
DELEG = compile_in(chain=[ALICE, SP_APP], issue=dict(ISSUE2, not_after=ISSUE2["iat"] + 600))
bc("compile-delegated-ttl-capped", "under a delegation ticket the bundle lives at most 5 s (each fetch admits the "
   "ticket again)", DELEG, ok_compile(dict(P2, ttl_s=5)))
bc("compile-delegated-ttl-ticket-expiry", "under a ticket that expires sooner the bundle ends with the ticket",
   compile_in(chain=[ALICE, SP_APP], issue=dict(ISSUE2, not_after=ISSUE2["iat"] + 3)), ok_compile(dict(P2, ttl_s=3)))
bc("compile-delegated-ticket-expired", "a ticket already expired at iat issues nothing",
   compile_in(chain=[ALICE, SP_APP], issue=dict(ISSUE2, not_after=ISSUE2["iat"])), error("invalid_request"))


# --- ingest --------------------------------------------------------------------------------------------------------
n = 0
FACTS_I = {"org": "org_default", "workspace": "ws_a", "principal": "sp_app", "chain": ["sp_app"],
           "user_chain": ["alice", "sp_app"]}
SCOPE = {"org": "org_default", "workspace": "ws_a", "principal": "sp_app", "chain": ["sp_app"]}
SCOPE_U = {"org": "org_default", "workspace": "ws_a", "principal": "alice", "chain": ["alice", "sp_app"]}
USAGE = {"kind": "usage", "request_id": "req_1", "ts": 1_793_000_000_000, "model": "claude-sonnet-5-5",
         "input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 50, "lease_id": "ls_1", "family": "anthropic"}
SUMMARY_IN = {"forwarded": True,
              "tools": {"withheld": [{"key": "deploy", "reason": "no_grant"}, {"key": "deploy", "reason": "no_grant"}],
                        "allowed": ["search", "github", "search"]},
              "identify": {"outcome": "passed", "principal": "sp_app", "workspace": "ws_a", "project": "prj_alpha"},
              "budget": {"action": "allow", "reason": "within"},
              "guard": {"action": "passed", "rules": ["ws-guard", "spend-warn", "ws-guard"]},
              "moderation": None}
SUMMARY_OUT = canonical({"budget": {"action": "allow", "reason": "within"}, "forwarded": True,
                         "guard": {"action": "passed", "rules": ["spend-warn", "ws-guard"]},
                         "identify": {"outcome": "passed", "principal": "sp_app", "project": "prj_alpha",
                                      "workspace": "ws_a"},
                         "moderation": None,
                         "tools": {"allowed": ["github", "search"], "withheld": [{"key": "deploy", "reason": "no_grant"}]}})


def row(index, rec, scope=SCOPE, **over):
    r = dict(rec)
    r.update(scope)
    r.update(over)
    r["index"] = index
    return r


def ing(slug, why, batch, accepted, refused, facts=FACTS_I, absent=None):
    global n
    n += 1
    write("ingest", n, slug, why, "ingest_check", {"batch": batch, "facts": facts},
          {"ok": True, "accepted": accepted, "refused": refused}, absent=absent)


ing("usage-bound-to-token", "a usage row gets the credential's org, workspace, principal and chain", [USAGE],
    [row(0, USAGE)], [])
ing("scope-claims-that-match-are-kept", "claims equal to the facts are accepted (and set from the facts)",
    [dict(USAGE, org="org_default", workspace="ws_a", principal="sp_app", chain=["sp_app"])], [row(0, USAGE)], [])
ing("scope-mismatch-refused", "a record naming another workspace, org, principal or chain is refused",
    [dict(USAGE, workspace="ws_zz_other"), dict(USAGE, org="org_zz_other"), dict(USAGE, principal="alice"),
     dict(USAGE, chain=["bob", "sp_app"]), dict(USAGE, workspace=None), dict(USAGE, chain="sp_app")], [],
    [{"index": i, "code": "record_scope_mismatch"} for i in range(6)])
ing("user-chain-claim", "a record of an acting_as call names the person's chain, presented again on upload",
    [dict(USAGE, chain=["alice", "sp_app"]), dict(USAGE, chain=["alice", "sp_app"], principal="alice")],
    [row(0, USAGE, SCOPE_U), row(1, USAGE, SCOPE_U)], [])
ing("user-chain-claim-without-user-token", "without the person's token on upload the person's chain is a mismatch",
    [dict(USAGE, chain=["alice", "sp_app"])], [], [{"index": 0, "code": "record_scope_mismatch"}],
    facts={k: v for k, v in FACTS_I.items() if k != "user_chain"})
RUN = {"kind": "run_begin", "run_id": "run_7", "ts": 1_793_000_000_000, "parent_run_id": "run_6", "project": "prj_alpha"}
ing("run-id-namespaced", "run ids are namespaced by the token's workspace; an id with a slash is refused",
    [RUN, {"kind": "run_end", "run_id": "run_7", "ts": 1_793_000_000_500, "outcome": "completed"},
     dict(RUN, run_id="ws:ws_zz_other/run_9"), dict(USAGE, run_id="r1")],
    [row(0, RUN, run_id="ws:ws_a/run_7", parent_run_id="ws:ws_a/run_6"),
     row(1, {"kind": "run_end", "run_id": "ws:ws_a/run_7", "ts": 1_793_000_000_500, "outcome": "completed"}),
     row(3, USAGE, run_id="ws:ws_a/r1")],
    [{"index": 2, "code": "invalid_field"}], absent=["ws_zz_other"])
ing("field-not-allowed", "a cost figure, free text or any field outside the kind's allow-list is refused",
    [dict(USAGE, cost_usd=1.5), dict(USAGE, micros=10), dict(USAGE, prompt="hi"),
     {"kind": "tool_decision", "request_id": "r", "ts": 1, "key": "search", "outcome": "allowed", "reason": "grant",
      "direction": "request", "input": {"q": "x"}},
     {"kind": "step", "request_id": "r", "ts": 1, "component": "forward", "action": "forwarded", "decision": "sent"}],
    [], [{"index": i, "code": "field_not_allowed"} for i in range(5)])
LONG = "word " * 60
ing("content-shaped-strings-refused", "a string with content's shape in an id or label field is refused",
    [{"kind": "step", "request_id": "r", "ts": 1, "component": LONG.strip(), "action": "passed"},
     {"kind": "step", "request_id": "r", "ts": 1, "component": "tool  filter", "action": "passed"},
     {"kind": "step", "request_id": "r", "ts": 1, "component": "guard", "action": "line\nbreak"},
     {"kind": "tool_decision", "request_id": "r", "ts": 1, "key": "hello world", "outcome": "allowed",
      "reason": "grant", "direction": "request"},
     dict(USAGE, request_id="x" * 257), dict(USAGE, model="claude sonnet"),
     {"kind": "event", "ts": 1, "family": "guard", "action": "blocked", "rule_id": " lead"}],
    [], [{"index": i, "code": "invalid_field"} for i in range(7)])
ing("usage-incomplete", "usage without a model or token counts is refused",
    [{k: v for k, v in USAGE.items() if k != "model"}, {k: v for k, v in USAGE.items() if k != "output_tokens"},
     {k: v for k, v in USAGE.items() if k != "input_tokens"}, dict(USAGE, model=None)], [],
    [{"index": i, "code": "usage_incomplete"} for i in range(4)])
ing("types-and-ranges", "negative or fractional counts, an unknown enum word, a chain link out of range",
    [dict(USAGE, input_tokens=-1), dict(USAGE, output_tokens=1.5), dict(USAGE, family="gemini"),
     dict(USAGE, input_tokens=10 ** 13), dict(USAGE, ts=253_402_300_800_000),
     {"kind": "tool_decision", "request_id": "r", "ts": 1, "key": "k", "outcome": "withheld", "reason": "no_grant",
      "direction": "request", "chain_failed": 8}], [],
    [{"index": i, "code": "invalid_field"} for i in range(6)])
DEC = {"kind": "decision", "request_id": "req_1", "ts": 1_793_000_000_000, "summary": SUMMARY_IN}
ing("decision-summary-recanonicalised", "a decision summary is re-built canonically (sorted, unique) and stored as text",
    [DEC], [row(0, dict(DEC, summary=SUMMARY_OUT))], [])
bad_summary = copy.deepcopy(SUMMARY_IN)
bad_summary["identify"]["workspace"] = "ws_zz_other"
s2 = copy.deepcopy(SUMMARY_IN)
s2["guard"]["rules"] = ["a  b"]
s3 = copy.deepcopy(SUMMARY_IN)
s3["tools"]["note"] = "x"
s4 = copy.deepcopy(SUMMARY_IN)
s4["identify"]["principal"] = "alice"
ing("decision-summary-refused", "a summary naming another workspace or principal, with a content-shaped string, or "
    "with an unknown field is refused",
    [dict(DEC, summary=bad_summary), dict(DEC, summary=s2), dict(DEC, summary=s3), dict(DEC, summary=s4),
     dict(DEC, summary="text")], [],
    [{"index": 0, "code": "record_scope_mismatch"}, {"index": 1, "code": "invalid_summary"},
     {"index": 2, "code": "invalid_summary"}, {"index": 3, "code": "record_scope_mismatch"},
     {"index": 4, "code": "invalid_field"}])
s5 = copy.deepcopy(SUMMARY_IN)
s5["identify"]["principal"] = "alice"
ing("decision-summary-of-person", "under the person's chain the summary names the person",
    [dict(DEC, chain=["alice", "sp_app"], summary=s5)],
    [row(0, dict(DEC, summary=SUMMARY_OUT.replace('"principal":"sp_app"', '"principal":"alice"')), SCOPE_U)], [])
EV = {"kind": "event", "ts": 5, "family": "moderation", "action": "blocked", "rule_id": "builtin.moderation.hate",
      "category": "hate", "severity": "high", "count": 2, "request_id": "req_1"}
OC = {"kind": "outcomes", "minute": 29_883_333, "counts": {"passed": 3, "budget_exhausted": 1}}
TD = {"kind": "tool_decision", "request_id": "req_1", "ts": 5, "key": "deploy", "outcome": "withheld",
      "reason": "no_grant", "direction": "request", "asset_id": "asset_deploy", "chain_failed": 0, "policy_version": 7}
ST = {"kind": "step", "request_id": "req_1", "ts": 5, "component": "tool_filter", "action": "applied",
      "duration_us": 120, "tokens_before": 10, "tokens_after": 10}
ing("other-kinds", "events, outcome counts, tool decisions and steps pass with their allow-listed fields",
    [EV, OC, TD, ST], [row(0, EV), row(1, OC), row(2, TD), row(3, ST)], [])
ing("unknown-kind", "an unknown kind, a record that is not an object, a kind that is not a string",
    [{"kind": "transcript", "text": "x"}, 1, {"kind": 3}, {}], [],
    [{"index": i, "code": "unknown_kind"} for i in range(4)])
n += 1
write("ingest", n, "too-many-rows", "more than 2,000 rows refuses the whole batch", "ingest_check",
      {"batch": [{}] * 2001, "facts": FACTS_I}, error("batch_too_large"))
n += 1
write("ingest", n, "exactly-2000-rows", "2,000 rows are checked one by one", "ingest_check",
      {"batch": [{}] * 2000, "facts": FACTS_I},
      {"ok": True, "accepted": [], "refused": [{"index": i, "code": "unknown_kind"} for i in range(2000)]})
n += 1
write("ingest", n, "invalid-facts", "facts whose principal is not the chain's origin", "ingest_check",
      {"batch": [USAGE], "facts": dict(FACTS_I, principal="alice")}, error("invalid_facts"))
n += 1
write("ingest", n, "user-chain-must-end-with-runtime", "a user chain the runtime is not the actor of", "ingest_check",
      {"batch": [USAGE], "facts": dict(FACTS_I, user_chain=["alice", "sp_other"])}, error("invalid_facts"))
s6 = copy.deepcopy(SUMMARY_IN)
s6["tools"]["allowed"] = ["search", "deploy now"]
s7 = copy.deepcopy(SUMMARY_IN)
s7["tools"]["withheld"] = [{"key": "a/b", "reason": "no_grant"}]
s8 = copy.deepcopy(SUMMARY_IN)
s8["tools"]["allowed"] = ["k" * 129]
n += 1
write("ingest", n, "decision-summary-tool-keys", "tool keys in a summary must be tool keys (as the gate shows them)",
      "ingest_check", {"batch": [dict(DEC, summary=s6), dict(DEC, summary=s7), dict(DEC, summary=s8)], "facts": FACTS_I},
      {"ok": True, "accepted": [], "refused": [{"index": i, "code": "invalid_summary"} for i in range(3)]})
n += 1
write("ingest", n, "batch-not-array", "a batch that is not an array", "ingest_check",
      {"batch": {"records": []}, "facts": FACTS_I}, error("invalid_batch"))

AT_FACTS = renamed(renamed(FACTS_I, "alice", AT_ALICE), "sp_app", AT_APP)
n += 1
write("ingest", n, "principals-with-at", "the runtime's and the person's principals are user names with '@'",
      "ingest_check", {"batch": [USAGE, dict(USAGE, chain=[AT_ALICE, AT_APP])], "facts": AT_FACTS},
      {"ok": True, "accepted": [row(0, USAGE, renamed(SCOPE, "sp_app", AT_APP)),
                                row(1, USAGE, renamed(renamed(SCOPE_U, "alice", AT_ALICE), "sp_app", AT_APP))],
       "refused": []})
TDX = dict(TD, direction="execute", run_id="fw_0123456789abcdef0123456789abcdef")
TDA = dict(TDX, key="search", outcome="allowed", reason="grant")
del TDA["asset_id"], TDA["chain_failed"]
n += 1
write("ingest", n, "tool-decision-execute", "a tool decision taken when the tool runs (`direction: execute`, R5 FM31) "
      "passes, withheld or allowed; a direction outside the allow-list is refused",
      "ingest_check", {"batch": [TDX, TDA, dict(TDX, direction="invoke")], "facts": FACTS_I},
      {"ok": True, "accepted": [row(0, TDX, run_id="ws:ws_a/fw_0123456789abcdef0123456789abcdef"),
                                row(1, TDA, run_id="ws:ws_a/fw_0123456789abcdef0123456789abcdef")],
       "refused": [{"index": 2, "code": "invalid_field"}]})

# --- lease ---------------------------------------------------------------------------------------------------------
n = 0
SIZE = {"workspace": "ws_a", "period": "2026-10", "limit_micros": 10_000_000, "warn_pct": 75, "enforce": "block",
        "spent_micros": 2_000_000, "reserved_micros": 1_000_000}


def lease(micros, snap, limit=10_000_000, enforce="block", warn_pct=75, period="2026-10", exhausted=False):
    return {"workspace": "ws_a", "period": period, "micros": micros, "spent_snapshot_micros": snap,
            "limit_micros": limit, "warn_pct": warn_pct, "enforce": enforce, "exhausted": exhausted}


def ls(slug, why, inp, out):
    global n
    n += 1
    write("lease", n, slug, why, "lease_size", inp, out)


ls("size-share-of-remaining", "10% of what remains after spend and other leases",
   SIZE, {"ok": True, "reason": "granted", "lease": lease(700_000, 3_000_000)})
ls("size-max", "never more than the workspace's largest lease ($2 by default)",
   dict(SIZE, limit_micros=100_000_000, spent_micros=0, reserved_micros=0),
   {"ok": True, "reason": "granted", "lease": lease(2_000_000, 0, limit=100_000_000)})
ls("size-max-configured", "a configured largest lease",
   dict(SIZE, limit_micros=100_000_000, spent_micros=0, reserved_micros=0, max_lease_micros=5_000_000),
   {"ok": True, "reason": "granted", "lease": lease(5_000_000, 0, limit=100_000_000)})
ls("size-small-remainder", "a remainder under 10 micros is granted whole (the share rounds up)",
   dict(SIZE, spent_micros=9_999_997, reserved_micros=0),
   {"ok": True, "reason": "granted", "lease": lease(1, 9_999_997)})
ls("size-exhausted", "a blocking budget spent to its limit grants 0: the host refuses budget_exhausted",
   dict(SIZE, spent_micros=10_000_000, reserved_micros=600_000),
   {"ok": True, "reason": "budget_exhausted", "lease": lease(0, 10_600_000, exhausted=True)})
ls("size-reserved-only", "other hosts' leases hold what remains but the ledger is under the limit: a transient 0 "
   "lease, never sticky (exhausted false, the snapshot is the ledger's); the host answers budget_unavailable and asks "
   "again once those leases settle or expire",
   dict(SIZE, spent_micros=9_500_000, reserved_micros=600_000),
   {"ok": True, "reason": "budget_unavailable", "lease": lease(0, 9_500_000)})
ls("size-sticky", "a period known exhausted stays exhausted even if the ledger reads lower",
   dict(SIZE, spent_micros=0, reserved_micros=0, exhausted=True),
   {"ok": True, "reason": "budget_exhausted", "lease": lease(0, 0, exhausted=True)})
ls("size-warn-over-limit", "a warn-only budget never stops calls: past the limit the share is of the limit",
   dict(SIZE, enforce="warn", spent_micros=12_000_000, exhausted=True),
   {"ok": True, "reason": "granted", "lease": lease(1_000_000, 13_000_000, enforce="warn")})
ls("size-warn-within", "a warn-only budget within its limit",
   dict(SIZE, enforce="warn"), {"ok": True, "reason": "granted", "lease": lease(700_000, 3_000_000, enforce="warn")})
ls("size-limit-not-cents", "a limit that is not whole cents", dict(SIZE, limit_micros=10_000_001), error("invalid_lease"))
ls("size-negative-spend", "negative spend", dict(SIZE, spent_micros=-1), error("invalid_lease"))
ls("size-unknown-field", "an unknown field", dict(SIZE, cost=1), error("invalid_request"))

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc).timestamp()
RESET = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
NOV = datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp()


def verdict(action, reason, spent, first=False, limit=10_000_000, period="2026-10", resets=RESET, stale=0.0):
    return {"action": action, "reason": reason, "workspace": "ws_a", "period": period, "spent_micros": spent,
            "limit_micros": limit, "pct": spent * 100 / limit, "resets_at_s": resets, "stale_s": stale,
            "first": first}


def la(slug, why, inp, out):
    global n
    n += 1
    write("lease", n, slug, why, "lease_admit", inp, out)


L = lease(700_000, 3_000_000)
la("admit-within", "a fresh lease: the proxy's verdict for the snapshot's spend", {"lease": L, "now": NOW},
   {"ok": True, "verdict": verdict("allow", "within", 3_000_000), "debited_micros": 0, "remaining_micros": 700_000,
    "refresh": False})
la("admit-debits-and-refresh", "own debits add to the snapshot; half the lease used asks for a refresh",
   {"lease": L, "debits": [{"micros": 150_000}, {"micros": 250_000}], "now": NOW},
   {"ok": True, "verdict": verdict("allow", "within", 3_400_000), "debited_micros": 400_000,
    "remaining_micros": 300_000, "refresh": True})
la("admit-priced-usage", "usage is priced with the proxy's table for the verdict (gpt-4.1: $2 in, $8 out per million)",
   {"lease": L, "debits": [{"model": "gpt-4.1", "usage": {"prompt_tokens": 100_000, "completion_tokens": 25_000}}],
    "now": NOW},
   {"ok": True, "verdict": verdict("allow", "within", 3_400_000), "debited_micros": 400_000,
    "remaining_micros": 300_000, "refresh": True})
la("admit-warning", "crossing warn_pct warns once, as the proxy does",
   {"lease": lease(1_000_000, 7_400_000), "debits": [{"micros": 200_000}], "now": NOW},
   {"ok": True, "verdict": verdict("warn", "budget_warning", 7_600_000, first=True), "debited_micros": 200_000,
    "remaining_micros": 800_000, "refresh": False})
la("admit-exhausted", "reaching the limit blocks, as the proxy does",
   {"lease": lease(100_000, 9_900_000), "debits": [{"micros": 100_000}], "now": NOW},
   {"ok": True, "verdict": verdict("block", "budget_exhausted", 10_000_000, first=True), "debited_micros": 100_000,
    "remaining_micros": 0, "refresh": True})
la("admit-zero-lease", "a zero grant (exhausted) blocks",
   {"lease": lease(0, 10_100_000), "now": NOW},
   {"ok": True, "verdict": verdict("block", "budget_exhausted", 10_100_000, first=True), "debited_micros": 0,
    "remaining_micros": 0, "refresh": True})
la("admit-lease-used-up", "a used-up lease below the limit needs a new one: budget_unavailable",
   {"lease": L, "debits": [{"micros": 700_000}], "now": NOW},
   {"ok": True, "verdict": verdict("unavailable", "budget_unavailable", 3_700_000), "debited_micros": 700_000,
    "remaining_micros": 0, "refresh": True})
la("admit-warn-budget-over-limit", "a warn-only budget past its limit warns budget_exceeded, as the proxy does",
   {"lease": lease(1_000_000, 13_000_000, enforce="warn"), "now": NOW},
   {"ok": True, "verdict": verdict("warn", "budget_exceeded", 13_000_000, first=True), "debited_micros": 0,
    "remaining_micros": 1_000_000, "refresh": False})
la("admit-other-period", "a lease of October says nothing about November: budget_unavailable",
   {"lease": L, "now": NOV},
   {"ok": True, "verdict": verdict("unavailable", "budget_unavailable", 0, period="2026-11", stale=None,
                                    resets=datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()),
    "debited_micros": 0, "remaining_micros": 700_000, "refresh": True})
la("admit-reserved-only-lease", "a transient 0 lease (reservations hold the rest): budget_unavailable, ask again",
   {"lease": lease(0, 9_500_000), "now": NOW},
   {"ok": True, "verdict": verdict("unavailable", "budget_unavailable", 9_500_000), "debited_micros": 0,
    "remaining_micros": 0, "refresh": True})
la("admit-sticky-exhausted", "a lease granted on a period known exhausted blocks like the proxy (its spend floor), "
   "even when the ledger reads lower, and does not ask for a new lease on every check",
   {"lease": lease(0, 0, exhausted=True), "now": NOW},
   {"ok": True, "verdict": verdict("block", "budget_exhausted", 10_000_000, first=True), "debited_micros": 0,
    "remaining_micros": 0, "refresh": False})
la("admit-sticky-exhausted-over-limit", "known exhausted with the snapshot over the limit: its spend is shown",
   {"lease": lease(0, 10_100_000, exhausted=True), "now": NOW},
   {"ok": True, "verdict": verdict("block", "budget_exhausted", 10_100_000, first=True), "debited_micros": 0,
    "remaining_micros": 0, "refresh": False})
la("admit-exhausted-warn-lease-invalid", "a warn-only budget is never exhausted: such a lease is refused",
   {"lease": lease(0, 0, enforce="warn", exhausted=True), "now": NOW}, error("invalid_lease"))
la("admit-exhausted-with-micros-invalid", "an exhausted lease grants nothing: one with micros is refused",
   {"lease": lease(5, 0, exhausted=True), "now": NOW}, error("invalid_lease"))
la("admit-lease-without-exhausted", "the exhausted flag is part of the signed body: a lease without it is refused",
   {"lease": {k: v for k, v in lease(700_000, 3_000_000).items() if k != "exhausted"}, "now": NOW},
   error("invalid_request"))
la("admit-bad-debit", "a debit that is neither usage nor micros", {"lease": L, "debits": [{"micros": -5}], "now": NOW},
   error("invalid_request"))
la("admit-unknown-lease-field", "a lease with an unknown field", {"lease": dict(L, kid="rk_x"), "now": NOW},
   error("invalid_request"))

# --- tool_execute (C3 R5 FM5): the verdict for running one tool, from the bundle held now ------------------------
# `{payload, request_id, run_id?, key, server?, now}` -> `{outcome: allowed | withheld, reason, records: [one
# tool_decision record, direction execute]}`. The verdict is the bundle decider's (the request and reply gates' own);
# `server` names the MCP server of a plain tool name (the key is then `mcp__<server>__<key>`, as the reply gate keys
# an `mcp_tool_use` block). An invalid key is withheld `invalid_tool` and recorded as `-`. There is no argument field.
n = 0
NOW_X = 1_793_000_000.5
RUN_X = "fw_0123456789abcdef0123456789abcdef"


def xrec(key, outcome, reason, p=P2, asset_id=None, chain_failed=None, request_id="req_x1", run_id=RUN_X):
    r = {"kind": "tool_decision", "request_id": request_id, "key": key, "outcome": outcome, "reason": reason,
         "direction": "execute", "policy_version": p["policy_version"], "run_id": run_id,
         "ts": 1_793_000_000_500, "chain": p["chain"]}
    if asset_id is not None:
        r["asset_id"] = asset_id
    if chain_failed is not None:
        r["chain_failed"] = chain_failed
    return r


def te(slug, why, inp, out, absent=None):
    global n
    n += 1
    write("tool_execute", n, slug, why, "tool_execute", inp, out, absent=absent)


def tex(slug, why, key, outcome, reason, p=P2, server=None, rec_key=None, asset_id=None, chain_failed=None,
        absent=None):
    inp = {"payload": canonical(p), "request_id": "req_x1", "run_id": RUN_X, "key": key, "now": NOW_X}
    if server is not None:
        inp["server"] = server
    rk = rec_key if rec_key is not None else key
    te(slug, why, inp, {"ok": True, "outcome": outcome, "reason": reason,
                        "records": [xrec(rk, outcome, reason, p, asset_id, chain_failed)]}, absent)


tex("allowed-grant", "a key every chain link may use executes; the record says so", "search", "allowed", "grant")
tex("person-lacks-grant", "a two-link chain [alice, sp_app]: the app may use `query`, alice may not, so it never runs "
    "(chain_failed 0, the person)", "query", "withheld", "no_grant", asset_id="asset_query", chain_failed=0)
tex("app-lacks-grant", "a two-link chain: alice may use `deploy`, the app may not (chain_failed 1)", "deploy",
    "withheld", "no_grant", asset_id="asset_deploy", chain_failed=1)
tex("single-link-no-grant", "the app alone: no grant on `deploy`", "deploy", "withheld", "no_grant", p=P1,
    asset_id="asset_deploy", chain_failed=0)
tex("not-bound", "a tool registered in a catalog the workspace is not bound to is withheld `not_bound`",
    "ZZ_OTHER_secret_tool", "withheld", "not_bound", chain_failed=0)
tex("server-grant-by-key", "an MCP tool key is decided by its server's grant", "mcp__github__create_issue",
    "allowed", "grant")
tex("server-grant-by-server", "a plain tool name with its server: decided as `mcp__github__create_issue`",
    "create_issue", "allowed", "grant", server="github", rec_key="mcp__github__create_issue")
tex("server-not-bound-by-server", "a plain tool name of a server outside the bound catalogs", "x", "withheld",
    "not_bound", server="ZZ_OTHER_srv", rec_key="mcp__ZZ_OTHER_srv__x", chain_failed=0)
tex("server-shortest-reading", "`mcp__github__sub__t`: the shortest server reading (`github`) is registered",
    "mcp__github__sub__t", "allowed", "grant")
tex("server-unregistered-by-server", "an unregistered server under the allow policy",
    "t", "allowed", "unregistered", server="other_srv", rec_key="mcp__other_srv__t")
tex("server-invalid-name", "a server name that is not one: withheld `invalid_tool`, recorded as `-`, never echoed",
    "create_issue", "withheld", "invalid_tool", server="bad name SECRET_SRV_77", rec_key="-",
    absent=["SECRET_SRV_77"])
tex("server-empty", "an empty server name", "create_issue", "withheld", "invalid_tool", server="", rec_key="-")
tex("server-empty-tool", "a server with an empty tool name", "", "withheld", "invalid_tool", server="github",
    rec_key="-")
tex("server-key-too-long", "a server and tool whose key is longer than 128 bytes", "t" * 120, "withheld",
    "invalid_tool", server="github", rec_key="-")
tex("unregistered-allow", "an unregistered key under the allow policy executes", "unknown_tool", "allowed",
    "unregistered")
p = copy.deepcopy(P2)
p["body"]["tools"]["policy"] = "withhold"
tex("unregistered-withhold", "an unregistered key under the withhold policy never runs", "unknown_tool", "withheld",
    "unregistered", p=p)
tex("invalid-key", "a name that is not a tool key: withheld `invalid_tool`, recorded as `-`, never echoed",
    "bad key! SECRET_ARG_42", "withheld", "invalid_tool", rec_key="-", absent=["SECRET_ARG_42"])
tex("empty-key", "an empty name", "", "withheld", "invalid_tool", rec_key="-")
tex("key-too-long", "a 129-byte name", "k" * 129, "withheld", "invalid_tool", rec_key="-")
tex("key-with-slash", "a path-shaped name", "tools/run", "withheld", "invalid_tool", rec_key="-")
ASSET_RULES = [("capped", "asset_cap"), ("browse_only", "asset_browse"), ("insufficient", "asset_ins"),
               ("not_member", None), ("denied", "asset_denied"), ("unknown_scope", None)]
pa = copy.deepcopy(P2)
for reason, asset in ASSET_RULES:
    pa["body"]["tools"]["exact"][digest("ws_a", "t_" + reason)] = dict(
        {"reason": reason, "chain_failed": 0}, **({"asset_id": asset} if asset else {}))
pa["body"]["tools"]["exact"][digest("ws_a", "t_admin")] = {"allowed": True, "reason": "org_admin"}
for reason, asset in ASSET_RULES:
    tex("asset-rule-" + reason.replace("_", "-"), "an asset rule verdict (`" + reason + "`) withholds the execution, "
        "as the request gate withholds the tool", "t_" + reason, "withheld", reason, p=pa, asset_id=asset,
        chain_failed=0)
tex("org-admin-allowed", "an allowed verdict for another reason (`org_admin`) executes", "t_admin", "allowed",
    "org_admin", p=pa)
p8 = copy.deepcopy(P2)
p8["policy_version"] = 8
p8["body"]["tools"]["exact"][digest("ws_a", "query")] = GRANT
p8["body"]["tools"]["exact"][digest("ws_a", "search")] = {"reason": "no_grant", "asset_id": "asset_search",
                                                          "chain_failed": 0}
tex("verdict-replaced-by-newer-bundle", "the bundle held now decides: `query`, withheld under policy 7, was granted "
    "in policy 8 and executes (the record carries policy 8)", "query", "allowed", "grant", p=p8)
tex("grant-revoked-in-newer-bundle", "a grant revoked since the model asked for the tool (policy 8) stops the "
    "execution", "search", "withheld", "no_grant", p=p8, asset_id="asset_search", chain_failed=0)
pn = copy.deepcopy(P2)
pn["body"]["tools"] = {"in_force": False, "policy": "allow", "exact": {}, "servers": {}, "whole": {}}
tex("tools-not-in-force", "a workspace with no registrations and the allow policy: every tool executes, the record "
    "is kept", "anything", "allowed", "unregistered", p=pn)
pw = copy.deepcopy(P2)
pw["workspace"] = "ws_b"
tex("digest-is-workspace-salted", "the same verdicts under another workspace id find none of their digests",
    "query", "allowed", "unregistered", p=pw)
te("run-defaults-to-request", "without a run id the record's run is the request id (as a call's)",
   {"payload": canonical(P2), "request_id": "req_x1", "key": "search", "now": NOW_X},
   {"ok": True, "outcome": "allowed", "reason": "grant",
    "records": [xrec("search", "allowed", "grant", run_id="req_x1")]})
BASE_X = {"payload": canonical(P2), "request_id": "req_x1", "run_id": RUN_X, "key": "search", "now": NOW_X}
for slug, why, over, code, absent in [
    ("bad-request-id", "a request id that is not an id", {"request_id": "req x1 SECRET_RID"}, "invalid_request",
     ["SECRET_RID"]),
    ("bad-run-id", "a run id that is not an id", {"run_id": "ws/run SECRET_RUN"}, "invalid_request", ["SECRET_RUN"]),
    ("long-request-id", "a 129-byte request id", {"request_id": "r" * 129}, "invalid_request", None),
    ("null-run-id", "an explicit null run id (absent means not given)", {"run_id": None}, "invalid_request", None),
    ("null-server", "an explicit null server", {"server": None}, "invalid_request", None),
    ("key-not-a-string", "a key that is not a string", {"key": 5}, "invalid_request", None),
    ("now-not-a-number", "a time that is not a number", {"now": "soon"}, "invalid_request", None),
    ("arguments-refused", "there is no argument field: a tool's input is never given to the decision",
     {"input": {"cmd": "SECRET_INPUT_9"}}, "invalid_request", ["SECRET_INPUT_9"]),
    ("payload-not-a-bundle", "a payload that is not a bundle", {"payload": "{}"}, "invalid_bundle", None),
]:
    te(slug, why, dict(BASE_X, **over), error(code), absent)
te("missing-key", "no key", {k: v for k, v in BASE_X.items() if k != "key"}, error("invalid_request"))
te("missing-now", "no time", {k: v for k, v in BASE_X.items() if k != "now"}, error("invalid_request"))

# --- conversation_id (C3 R5 FM10): the keyed digest of a framework's thread id -----------------------------------
# `{key (64 hex), framework, thread}` -> `{conversation: "fw" + hex(BLAKE3-keyed(derive_key(ctx, key), framework || 0x00 ||
# thread))[..30]}`. framework: 1..=32 bytes of [a-z0-9_-]; thread: 1..=1024 bytes of UTF-8 (any text). Computed here
# with the `blake3` package, never by the crate under test.
import blake3  # noqa: E402

n = 0
CK = bytes(range(32))
CK_HEX = CK.hex()


def conv(key, framework, thread):
    # the vault key is key material: the hashing key is derived from it for this one purpose, never used directly
    derived = blake3.blake3(key, derive_key_context="context-compiler conversation-id v1").digest()
    return "fw" + blake3.blake3(framework.encode() + b"\0" + thread.encode(), key=derived).hexdigest()[:30]


def cv(slug, why, inp, out, absent=None):
    global n
    n += 1
    write("conversation", n, slug, why, "conversation_id", inp, out, absent=absent)


def cvok(slug, why, framework, thread, key=CK, absent=None):
    cv(slug, why, {"key": key.hex(), "framework": framework, "thread": thread},
       {"ok": True, "conversation": conv(key, framework, thread)}, absent)


cvok("ascii", "an ASCII thread id", "langgraph", "thread-1")
cvok("utf8", "a UTF-8 thread id (its bytes are hashed)", "langgraph", "für-会话-\U0001f9f5")
cvok("email-never-shown", "a thread id that is an email: only the digest leaves", "openai_agents",
     "dana.smith@example.com", absent=["otnj.fsnje", "kbgwrco.cch"])
cvok("same-thread-other-framework", "the same thread under another framework is another conversation",
     "openai_agents", "thread-1")
cvok("boundary-a", "framework and thread are separated (`a` + `bc`)", "a", "bc")
cvok("boundary-b", "framework and thread are separated (`ab` + `c`): not `a` + `bc`", "ab", "c")
cvok("other-key", "another install's key gives another id for the same thread", "langgraph", "thread-1",
     key=bytes([7] * 32))
cvok("thread-1024", "a 1 KiB thread id is the largest taken", "strands", "t" * 1024)
cvok("thread-control-chars", "any text, control characters too", "ai_sdk", "a\tb\nc")
cvok("framework-32", "a 32-byte framework name", "f" * 32, "x")
for slug, why, inp, code in [
    ("empty-thread", "an empty thread id", {"framework": "langgraph", "thread": ""}, "invalid_request"),
    ("thread-1025", "a thread id over 1 KiB", {"framework": "langgraph", "thread": "t" * 1025}, "invalid_request"),
    ("thread-4k", "a 4 KiB thread id", {"framework": "langgraph", "thread": "t" * 4096}, "invalid_request"),
    ("empty-framework", "no framework name", {"framework": "", "thread": "x"}, "invalid_request"),
    ("framework-33", "a 33-byte framework name", {"framework": "f" * 33, "thread": "x"}, "invalid_request"),
    ("framework-upper", "a framework name outside [a-z0-9_-]", {"framework": "LangGraph", "thread": "x"},
     "invalid_request"),
    ("framework-nul", "a framework name holding the separator", {"framework": "a\u0000b", "thread": "x"},
     "invalid_request"),
    ("thread-not-a-string", "a thread id that is not a string", {"framework": "langgraph", "thread": 7},
     "invalid_request"),
    ("unknown-field", "an unknown field", {"framework": "langgraph", "thread": "x", "user": "u"}, "invalid_request"),
    ("short-key", "a key of 63 hex characters", {"framework": "langgraph", "thread": "x", "key": CK_HEX[:63]},
     "invalid_key"),
    ("non-hex-key", "a key that is not hex", {"framework": "langgraph", "thread": "x", "key": "z" * 64},
     "invalid_key"),
]:
    cv(slug, why, dict({"key": CK_HEX}, **inp), error(code))
