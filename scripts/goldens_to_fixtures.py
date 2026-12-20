"""Turn the proxy goldens (python/tests/data/embedded_golden/proxy.json, plan 2026-10-22-c3-r3-embedded-sdk Task 1)
into the fixtures of the embedded runtime (crates/cc-embed/tests/runtime/, Task 4).

What the proxy did for each golden request becomes what `cc_embed::runtime` must do for it:

- `world.json`: the golden world as one bundle payload (the `cc-embed` bundle contract the control plane signs): the
  workspace `ws_fin`, principal `fin`, its personal project and the team project, the two registered tools
  (`search_docs` granted, `delete_repo` not), moderation and vault on, no budget; plus the runtime's config (the
  golden vault key, the clock, the period the budget message names, the workspace's display name) and the moderation
  lexicon the goldens were recorded with (`lexicon.tsv`, copied).
- one file per entry (`<id>.json`): the request (route, client headers, body), the provider's reply, the per-entry
  setup the recording used (c15: an exhausted 1-cent block budget, here an exhausted lease; c16: the blocking guard
  rule), and what is expected:
  - `forwarded_body`: what the provider received, **compression aside** (EM17, plan Task 4: compression off). The
    proxy's compiler appends one newline to a user message string it compressed; that newline is removed where the
    client's own text had none (in every string of the body: message strings, text parts, tool results). Nothing
    else differs with compression off, except for `COMPRESSED` (e19, e21-e23: TOON, a sampled table, folded diff and
    document), where the compression-off body is the client's body.
  - `earlier` (e24 only): the turns sent first on the same runtime, as `{request, provider_reply}`; their answers are
    not compared.
  - `client_reply`: status and JSON body, or the SSE frames (`{event, data}`, data parsed).
  - `steps`: the trace's `[component, action]` in pipeline order, restricted to the components the runtime decides
    (`RUNTIME_COMPONENTS`, the secret guard and the response scan included since Task 4b); compression, prompt
    scoring, ask-first, tool-decision observation and the recording stages stay with the host or are not embedded.
    The goldens carry no step detail, so the out-of-binding `asset_id` masking (Task 3 ruling) has nothing to mask.
  - `decision_summary`: the stored bytes, compared byte for byte.
  - `refused`: null or `{status, component, code}`.

Run from the repository root: `python scripts/goldens_to_fixtures.py` (`--check`: compare, exit 1 on a difference).
"""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "python" / "tests" / "data" / "embedded_golden" / "proxy.json"
LEXICON = GOLDEN.parent / "lexicon.tsv"
OUT = ROOT / "crates" / "cc-embed" / "tests" / "runtime"

#: The components the embedded runtime decides and records, in the proxy's pipeline order (trace.COMPONENTS).
RUNTIME_COMPONENTS = ("attribution", "provider_policy", "tool_filter", "budget", "responses_store", "secret_guard", "content_moderation",
                      "pii_vault", "cache_check", "runaway_guard", "rule_actions", "forward", "tool_withhold",
                      "response_scan", "reply_moderation", "vault_restore", "usage_record", "decision_summary")

WORKSPACE, PRINCIPAL, ORG = "ws_fin", "fin", "org_default"
NOW = 1793000000.0  # 2026-10-26T10:13:20Z: the runtime's clock in every fixture
VAULT_KEY = "7" * 64  # the golden recording's vault key
#: tests/test_gateway_corpus.py GUARD_RULE (c16 runs under it)
GUARD_RULE = {"id": "corpus_secret_pattern", "on": "before_request", "scope": "request",
              "when": {"all": [{"metric": "request.model", "op": "matches", "value": "."}]},
              "then": [{"action": "block"}]}
#: python/context_compiler/vault.py ALL_PII_TYPES: the goldens' client is not Claude Code, so every type
VAULT_TYPES = ["email", "phone_us", "phone_intl", "ssn", "credit_card", "ipv4"]


def digest(workspace: str, name: str) -> str:
    """cc_embed::bundle::tool_digest."""
    return hashlib.sha256(b"cc-embed/tool/v1\0" + workspace.encode() + b"\0" + name.encode()).hexdigest()[:32]


def period(now: float) -> tuple:
    t = datetime.fromtimestamp(now, timezone.utc)
    nxt = (t.year + (t.month == 12), t.month % 12 + 1)
    return f"{t.year:04d}-{t.month:02d}", f"{nxt[0]:04d}-{nxt[1]:02d}-01"


def world() -> dict:
    key, end = period(NOW)
    payload = {
        "v": 1, "iss": "inst_golden", "aud": ["tok_fin"], "sub": PRINCIPAL, "chain": [PRINCIPAL], "org": ORG,
        "workspace": WORKSPACE, "credential_id": "tok_fin", "policy_version": 1, "auth_epoch": 1,
        "iat": int(NOW), "ttl_s": 120,
        "body": {
            "role": "user",
            "projects": {"personal": "prj_personal_fin",
                         "enter": [{"id": "prj_personal_fin", "status": "active"},
                                   {"id": "prj_team", "status": "active"}]},
            "tools": {"in_force": True, "policy": "allow",
                      "exact": {digest(WORKSPACE, "search_docs"): {"allowed": True, "reason": "grant"},
                                digest(WORKSPACE, "delete_repo"): {"reason": "no_grant", "chain_failed": 0}},
                      "servers": {}, "whole": {}},
            "guard": {"rules": "[]", "fail": "open"},
            "moderation": {"fail": "open"},
            "vault": {"enabled": True, "types": VAULT_TYPES},
            # the proxy's effective policy (its interceptor: on_secrets="block", redact_pii=not VAULT_ENABLED; the
            # vault is on): c16's AWS key was blocked by it
            "provider": {"redact_pii": False, "on_secrets": "block"},
            "budget": {"has_budget": False},
            "compression_level": 0,
            "proxy_urls": [],
            "decision_summary_stored": True,
        },
    }
    return {
        "why": "The golden world (tests/test_gateway_corpus.py _world) as the bundle the control plane would sign for "
               "fin in Finance, and the runtime's config for the goldens.",
        "bundle": payload,
        "config": {"now": NOW, "vault_key": VAULT_KEY, "workspace_name": "Finance", "lexicon": "lexicon.tsv"},
        "period": {"key": key, "end": end},
    }


#: The entries that run under the blocking guard rule (c16 and, for OpenAI chat, e18).
GUARDED = ("c16", "e18", "r18")
#: The entries whose forwarded body the proxy's compression rewrote beyond the trailing newline (TOON, folds, a
#: sampled table, a folded document). Their body with compression off is the client's, because nothing else touches
#: them (no secret, no PII, no withheld tool): the request body itself (C3 R3 Task 15).
COMPRESSED = ("e19", "e21", "e22", "e23", "r19")


#: The entries recorded under a workspace Responses API policy (python/tests/embedded_golden.py `responses_policy`).
RESPONSES_POLICY = {"r15": {"server_history": "refuse"}, "r16": {"store": "no_store"}}


def setup(entry: dict) -> dict:
    """The per-entry state the recording ran under."""
    if entry["id"] == "c15":  # an exhausted 1-cent block budget, $0.07 spent: the lease the control plane grants
        key, _ = period(NOW)
        return {"budget": {"has_budget": True, "enforce": "block", "warn_pct": 80},
                "lease": {"workspace": WORKSPACE, "period": key, "micros": 0, "spent_snapshot_micros": 70000,
                          "limit_micros": 10000, "warn_pct": 80, "enforce": "block", "exhausted": True}}
    if entry["id"] in GUARDED:
        return {"guard_rules": json.dumps([GUARD_RULE], separators=(",", ":"))}
    if entry["id"] in RESPONSES_POLICY:  # the workspace's Responses API policy the recording ran under (C3 R4)
        return {"responses": {"v": 1, **RESPONSES_POLICY[entry["id"]]}}
    return {}


def _strip_newlines(forwarded, request):
    """`forwarded` with the compiler's trailing newline removed from every string the client's own text did not end
    with a newline in (the same path in both bodies: object keys and list positions)."""
    if isinstance(forwarded, dict) and isinstance(request, dict):
        return {k: _strip_newlines(v, request[k]) if k in request else v for k, v in forwarded.items()}
    if isinstance(forwarded, list) and isinstance(request, list):
        return [_strip_newlines(f, request[i]) if i < len(request) else f for i, f in enumerate(forwarded)]
    if isinstance(forwarded, str) and isinstance(request, str) and forwarded.endswith("\n") and not request.endswith("\n"):
        return forwarded[:-1]
    return forwarded


#: Text the proxy's guards write into a body; none may occur in a `COMPRESSED` entry's forwarded body.
GUARD_MARKERS = ("[BLOCKED", "withheld_by_content_moderation", "[REDACTED", "[unavailable", "cc_vault")
#: A vault token (cc-safety vault.rs: TYPE_ and 12 hex digits).
VAULT_TOKEN = re.compile(r"\b[A-Z][A-Z_]+_[0-9a-f]{12}\b")
#: The keys whose string value is structure, not text: a difference there is never compression.
STRUCTURAL_KEYS = ("role", "model", "type", "name", "id", "tool_call_id", "tool_use_id", "finish_reason", "object")


def _slot_paths(a, b, path=()):
    """Paths of the strings that differ between `a` and `b` (same shape required), or None if the shapes differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        if a.keys() != b.keys():
            return None
        out = []
        for k in a:
            sub = _slot_paths(a[k], b[k], path + (k,))
            if sub is None:
                return None
            out += sub
        return out
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return None
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            sub = _slot_paths(x, y, path + (i,))
            if sub is None:
                return None
            out += sub
        return out
    if isinstance(a, str) and isinstance(b, str):
        return [] if a == b else [path]
    return [] if a == b else None


def _compression_only(forwarded, request, entry_id):
    """The client's body as the expectation with compression off, after proving compression is the only difference:
    the recorded body has the request's shape, differs only in strings, at least one string differs, no guard,
    vault or moderation marker occurs in the recorded body (unless the request had it), and every other string equal.
    Exits non-zero otherwise, so an entry cannot be added to `COMPRESSED` by mistake."""
    paths = _slot_paths(forwarded, request)
    if paths is None:
        sys.exit(f"{entry_id}: the recorded body and the request differ in shape, not only in compressed text")
    if not paths:
        sys.exit(f"{entry_id}: compression changed nothing, it does not belong in COMPRESSED")
    for path in paths:
        if path and path[-1] in STRUCTURAL_KEYS:
            sys.exit(f"{entry_id}: {'/'.join(map(str, path))} differs and is structure, not text; not compression only")
    fwd, req = json.dumps(forwarded, ensure_ascii=False), json.dumps(request, ensure_ascii=False)
    for marker in GUARD_MARKERS:
        if fwd.count(marker) > req.count(marker):
            sys.exit(f"{entry_id}: the recorded body holds {marker!r}, a guard or vault wrote into it; not compression only")
    if len(VAULT_TOKEN.findall(fwd)) > len(VAULT_TOKEN.findall(req)):
        sys.exit(f"{entry_id}: the recorded body holds a vault token; not compression only")
    return json.loads(json.dumps(request))


def _strip_compiler_newline(forwarded, request, entry_id=""):
    """The forwarded body with compression off: the compiler's added trailing newline removed from the strings whose
    client text had none (message strings, text parts, tool results). For the `COMPRESSED` entries, the client's body."""
    if not isinstance(forwarded, dict) or not isinstance(request, dict):
        return forwarded
    if entry_id in COMPRESSED:
        return _compression_only(forwarded, request, entry_id)
    return _strip_newlines(json.loads(json.dumps(forwarded)), request)


def fixture(entry: dict) -> dict:
    out = {
        "id": entry["id"],
        "name": entry["name"],
        "family": entry["family"],
        "route": entry["request"]["route"],
        "headers": entry["headers"],
        "request": entry["request"]["body"],
        "provider_reply": entry["provider_reply"],
        "setup": setup(entry),
        "expect": {
            "forwarded_body": _strip_compiler_newline(entry["forwarded_body"], entry["request"]["body"], entry["id"]),
            "client_reply": entry["client_reply"],
            "steps": [s for s in entry["steps"] if s[0] in RUNTIME_COMPONENTS],
            "decision_summary": entry["decision_summary"],
            "refused": entry["refused"],
        },
    }
    if entry.get("earlier"):  # the turns sent first on the same runtime (e24); their answers are not checked
        out["earlier"] = [{"request": t["request"], "provider_reply": t["provider_reply"]} for t in entry["earlier"]]
    return out


def files() -> dict:
    doc = json.loads(GOLDEN.read_text(encoding="utf-8"))
    out = {"world.json": dumps(world()), "lexicon.tsv": LEXICON.read_text(encoding="utf-8")}
    for e in doc["entries"]:
        out[f"{e['id']}.json"] = dumps(fixture(e))
    return out


def dumps(doc) -> str:
    return json.dumps(doc, indent=1, ensure_ascii=False) + "\n"


def main(argv: list) -> int:
    want = files()
    if "--check" in argv:
        bad = [n for n, text in want.items() if not (OUT / n).exists() or (OUT / n).read_text(encoding="utf-8") != text]
        for n in bad:
            print(f"differs: {n}")
        return 1 if bad else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for n, text in want.items():
        (OUT / n).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(want)} files to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
