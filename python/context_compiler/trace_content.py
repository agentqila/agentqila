"""Per-content outcomes of the compression passes, folded per request.

`ContentRecord` is what `ContextInterceptor.intercept_value(..., steps=list)`
appends for each piece of content: the Rust `process()` stats (with "output"
removed) plus what Python decided around it (protection, dedup, guardrails).

A Claude Code request resends the whole conversation, so one request holds
hundreds of pieces. They are folded into one trace row per component. The row's
`detail` keeps a summary per source/name group and the packets the component
actually changed, so the Agent Run page can still show one call's outcome.
"""
from __future__ import annotations

from collections import Counter
from typing import NamedTuple, Optional

MAX_PACKETS = 300

CONTENT_COMPONENTS = ("secret_guard", "pii_vault", "json_toon", "html_extract", "log_collapse",
                      "bm25_select", "dictionary", "dedup", "compiler")

# Most significant first: a row's action is the strongest any item had.
_RANK = {"error": 0, "blocked": 1, "applied": 2, "warned": 3, "passed": 4, "skipped": 5}
_LISTED = ("error", "blocked", "applied", "warned")  # per-packet entries are kept for these
_EXTRACT = {"toon": "json_toon", "html_extract": "html_extract", "log_collapse": "log_collapse"}


class ContentRecord(NamedTuple):
    packet_id: str
    source: str
    name: str
    r: Optional[dict]          # Rust process() result without "output"; None if Rust did not run
    skip_reason: str           # why Rust did not run ("" when it did)
    protect_reason: str        # why dictionary/shorthand were off ("" when on)
    dedup_action: str
    dedup_decision: str
    tokens_before_dedup: int   # only when dedup applied
    output_tokens: int
    blocked: bool
    guardrail_rule: str
    secret_action: str = ""    # the secrets guardrail's action for this piece ("block", "warn", ...; "" = none)
    input_tokens: int = 0      # tokens of the piece as it came in (0 = unknown: r["input_tokens"] is used)
    recorded: bool = False     # a telemetry packet was emitted for it (resent history is not recorded again)
    stored: bool = False       # its gate-protected content pair was stored (CC_PROXY_STORE_CONTENT)
    scan_only: bool = False    # a scan-only slot (`scan_value`): only the secret guard and PII outcomes apply


def _secret_outcome(blocked: bool, rule: str, secrets: int, secret_action: str, kinds: list) -> tuple:
    """cc_safety::secret_guard::outcome; a stale _core still gets a truthful row (the action, a short decision)."""
    try:
        from context_compiler._core import secret_guard_outcome
        return secret_guard_outcome(blocked, rule, secrets, secret_action, kinds)
    except Exception:
        if blocked:
            return "blocked", f"blocked by guardrail '{rule}'"
        return ("warned", f"{secrets} secret(s) found") if secrets else ("passed", "no secrets")


def _pii_outcome(pii: int, redacted: bool) -> tuple:
    """cc_safety::secret_guard::pii_outcome, with the same last resort."""
    try:
        from context_compiler._core import secret_guard_pii_outcome
        return secret_guard_pii_outcome(pii, redacted)
    except Exception:
        return ("applied" if redacted else "warned" if pii else "passed"), f"{pii} PII match(es)"


def compression_tokens(records) -> tuple:
    """(tokens saved, tokens added) by the whole compression pipeline over a request's pieces: per piece
    tokens in − tokens out as intercept_value recorded them (every piece, resent history included). A piece
    that grew adds to `added`, never negative savings. Never per-component rows: those would double count."""
    saved = added = 0
    for rec in records or ():
        try:
            tin = int(rec.input_tokens or 0) or int((rec.r or {}).get("input_tokens", 0) or 0)
            diff = tin - int(rec.output_tokens or 0)
        except Exception:
            continue
        if diff > 0:
            saved += diff
        else:
            added -= diff
    return saved, added


def _reverted(outcome: tuple, reverted: bool) -> tuple:
    if not reverted:
        return outcome
    return ("passed", f"{outcome[1]} (reverted: output would have grown)", 0, 0, outcome[4])


def _rust_outcomes(rec: ContentRecord, r: dict) -> dict:
    out: dict = {}
    level = r.get("effective_level", "")
    ct = r.get("content_type", "")
    reverted = bool(r.get("never_grow_reverted", False))
    t0 = int(r.get("tokens_before_extract", r.get("input_tokens", 0)))

    pii = int(r.get("pii_count", 0) or 0)
    action, decision = _pii_outcome(pii, bool(r.get("pii_redacted")))
    out["pii_vault"] = (action, decision, 0, 0, 0.0)

    t1 = t0 - int(r.get("tokens_saved_by_extract", 0))
    applied = _EXTRACT.get(r.get("extract_applied", "none"))
    ems = float(r.get("extract_ms", 0.0))
    for comp, wants in (("json_toon", "json"), ("html_extract", "html"), ("log_collapse", None)):
        if comp == applied:
            if comp == "log_collapse":
                d = f"log collapse: {r.get('extract_lines_before', 0)} lines → {r.get('extract_lines_after', 0)}"
            elif comp == "json_toon":
                d = f"JSON → TOON: {t0:,} → {t1:,} tokens"
            else:
                d = f"HTML extract: {t0:,} → {t1:,} tokens"
            out[comp] = _reverted(("applied", d, t0, t1, ems), reverted)
        elif comp == "log_collapse":
            if rec.source != "tool":
                out[comp] = ("skipped", "not tool output", 0, 0, 0.0)
            elif ct in ("code", "json", "html"):
                out[comp] = ("skipped", f"content type: {ct}", 0, 0, 0.0)
            else:
                out[comp] = ("passed", "no repeated noise", 0, 0, 0.0)
        elif ct == wants:
            out[comp] = ("passed", "no size gain", 0, 0, 0.0)
        else:
            out[comp] = ("skipped", f"content type: {ct}", 0, 0, 0.0)

    t2 = t1 - int(r.get("tokens_saved_by_select", 0))
    sms = float(r.get("select_ms", 0.0))
    if r.get("select_applied"):
        out["bm25_select"] = _reverted(("applied", f"BM25 select: {t1:,} → {t2:,} tokens", t1, t2, sms), reverted)
    else:
        why = r.get("select_skip") or "not applied"
        act = "passed" if why.startswith("under") or why == "no gain" else "skipped"
        out["bm25_select"] = (act, why, 0, 0, sms)

    dsaved = int(r.get("tokens_saved_by_dict", 0)) + int(r.get("tokens_saved_by_shorthand", 0))
    t3 = t2 - dsaved
    dms = float(r.get("dict_ms", 0.0)) + float(r.get("shorthand_ms", 0.0))
    if rec.protect_reason:
        out["dictionary"] = ("skipped", rec.protect_reason, 0, 0, 0.0)
    elif dsaved > 0:
        out["dictionary"] = _reverted(("applied", f"dictionary+shorthand: {t2:,} → {t3:,} tokens", t2, t3, dms),
                                      reverted)
    else:
        out["dictionary"] = ("passed", "no matches", 0, 0, dms)

    method = str(r.get("compile_method", "passthrough"))
    csaved = int(r.get("tokens_saved_by_compile", 0))
    cms = float(r.get("compile_ms", 0.0))
    if rec.source in ("tool", "agent") and method in ("passthrough", "scan_only"):
        out["compiler"] = ("skipped", "tool output is never rewritten (scanned only)", 0, 0, cms)
    elif method == "scan_only":
        out["compiler"] = ("skipped", "level O0: scan only", 0, 0, cms)
    elif reverted:
        out["compiler"] = ("passed", "never-grow guard: original kept", 0, 0, cms)
    elif csaved > 0:
        out["compiler"] = ("applied", f"{method}: {t3:,} → {t3 - csaved:,} tokens", t3, t3 - csaved, cms)
    elif method.endswith("_fallback"):
        out["compiler"] = ("error", f"{method}: compile failed, text kept", 0, 0, cms)
    else:
        out["compiler"] = ("passed", f"{method}: no gain", 0, 0, cms)
    return out


def item_outcomes(rec: ContentRecord) -> dict:
    """{component: (action, decision, tokens_before, tokens_after, duration_ms)} for one piece."""
    r = rec.r
    if rec.scan_only:  # never compressed (C3 R3 CT7): no compression rows, so their counts stay the loop's
        pii = int((r or {}).get("pii_count", 0) or 0)
        out = {"pii_vault": (*_pii_outcome(pii, bool((r or {}).get("pii_redacted"))), 0, 0, 0.0)}
    elif r is None:
        why = f"not processed: {rec.skip_reason or 'unknown'}"
        out = {c: ("skipped", why, 0, 0, 0.0) for c in CONTENT_COMPONENTS if c not in ("dedup", "secret_guard")}
    else:
        out = _rust_outcomes(rec, r)
    if rec.scan_only:
        pass
    elif rec.dedup_action == "applied":
        out["dedup"] = ("applied", rec.dedup_decision, rec.tokens_before_dedup, rec.output_tokens, 0.0)
    else:
        out["dedup"] = (rec.dedup_action, rec.dedup_decision, 0, 0, 0.0)
    # cc_safety::secret_guard::outcome: counts and pattern names only, never the value.
    secrets = int((r or {}).get("secrets_count", 0) or 0)
    kinds = [str(t) for t in ((r or {}).get("secret_types") or [])]
    action, decision = _secret_outcome(bool(rec.blocked), str(rec.guardrail_rule), secrets,
                                       str(rec.secret_action or ""), kinds)
    out["secret_guard"] = (action, decision, 0, 0, 0.0)
    return out


def _top(actions: Counter):
    return min(actions, key=lambda a: _RANK.get(a, 9)) if actions else None


def aggregate_content(records, prefetch: Optional[tuple] = None) -> list[dict]:
    """One step dict per content component that saw at least one piece, in CONTENT_COMPONENTS order.

    `prefetch` = (items computed, wall ms) of the parallel prefetch before the pieces were intercepted: that
    time is the Compiler step's (its pieces then come from the cache with zero stage times)."""
    acc = {c: {"items": 0, "actions": Counter(), "decisions": Counter(), "before": 0, "after": 0, "ms": 0.0,
               "groups": {}, "packets": [], "truncated": 0} for c in CONTENT_COMPONENTS}
    from_cache = 0  # items whose Rust result came from the result cache (resent content: nothing recompiled)
    cache_hits = 0  # other items whose compile the compiler took from its own compile cache (no recompile)
    gated: Counter = Counter()  # compiler passes skipped by the gain gate: expected gain too small
    for rec in records:
        if isinstance(rec.r, dict):
            from_cache += bool(rec.r.get("from_cache"))
            if not rec.r.get("from_cache"):
                gated.update(rec.r.get("passes_gated") or ())
                cache_hits += bool(rec.r.get("compile_cache_hit"))
        try:
            outcomes = item_outcomes(rec)
            key, pid = f"{rec.source}/{rec.name}", rec.packet_id
        except Exception as e:
            outcomes = {c: ("error", f"trace: {type(e).__name__}", 0, 0, 0.0) for c in CONTENT_COMPONENTS}
            key, pid = "unknown", ""
        for comp, (action, decision, before, after, ms) in outcomes.items():
            a = acc[comp]
            a["items"] += 1
            a["actions"][action] += 1
            a["decisions"][(action, decision)] += 1
            a["ms"] += ms
            if action == "applied":
                a["before"] += before
                a["after"] += after
            g = a["groups"].setdefault(key, {"items": 0, "listed": 0, "rest": Counter()})
            g["items"] += 1
            if action in _LISTED:
                g["listed"] += 1
                if len(a["packets"]) < MAX_PACKETS:
                    a["packets"].append({"packet_id": pid, "action": action, "decision": decision,
                                         "tokens_before": before, "tokens_after": after})
                else:
                    a["truncated"] += 1
            else:
                g["rest"][(action, decision)] += 1
    steps = []
    for comp in CONTENT_COMPONENTS:
        a = acc[comp]
        if not a["items"]:
            continue
        action = _top(a["actions"])
        if action == "applied":
            decision = (f"{a['actions']['applied']} of {a['items']} items: "
                        f"{a['before']:,} → {a['after']:,} tokens")
        else:
            decs = Counter({d: n for (act, d), n in a["decisions"].items() if act == action})
            top = ", ".join(f"{d} ×{n}" for d, n in decs.most_common(2))
            decision = f"{a['actions'][action]} of {a['items']} items {action}: {top}"
        if comp == "compiler" and from_cache:
            decision += f"; {from_cache} from cache"
        if comp == "compiler" and cache_hits:
            decision += f"; {cache_hits} from the compile cache"
        pre_n, pre_ms = (prefetch or (0, 0.0)) if comp == "compiler" else (0, 0.0)
        if pre_n:
            decision += f" ({pre_n} computed in parallel first)"
        if comp == "compiler" and gated:
            decision += "; skipped (expected gain too small): " + ", ".join(f"{p} ×{n}" for p, n in gated.most_common(3))
        groups = {}
        for key, g in a["groups"].items():
            rest_actions = Counter()
            for (act, _d), n in g["rest"].items():
                rest_actions[act] += n
            ract = _top(rest_actions)
            rdec = Counter({d: n for (act, d), n in g["rest"].items() if act == ract})
            groups[key] = {"items": g["items"], "listed": g["listed"], "action": ract,
                           "decision": rdec.most_common(1)[0][0] if rdec else "",
                           "mixed": len(g["rest"]) > 1}
        steps.append({"component": comp, "action": action, "decision": decision,
                      "tokens_before": a["before"] if action == "applied" else 0,
                      "tokens_after": a["after"] if action == "applied" else 0,
                      "duration_ms": a["ms"] + float(pre_ms or 0.0),
                      "detail": {"items": a["items"], "actions": dict(a["actions"]), "groups": groups,
                                 "packets": a["packets"], "truncated": a["truncated"],
                                 **({"from_cache": from_cache, "compile_cache_hits": cache_hits,
                                     "passes_gated": dict(gated), "prefetched": int(pre_n or 0),
                                     "prefetch_ms": round(float(pre_ms or 0.0), 1)} if comp == "compiler" else {})}})
    return steps


def _packet_view(detail: dict, packet_id: str, key: str):
    for p in detail.get("packets") or []:
        if p.get("packet_id") == packet_id:
            return {"action": p.get("action"), "decision": p.get("decision", ""),
                    "tokens_before": p.get("tokens_before", 0), "tokens_after": p.get("tokens_after", 0),
                    "approximate": False}
    g = (detail.get("groups") or {}).get(key)
    if not g or not g.get("action"):
        return None
    return {"action": g["action"], "decision": g.get("decision", ""), "tokens_before": 0, "tokens_after": 0,
            "approximate": bool(g.get("mixed") or detail.get("truncated"))}


def steps_for_packet(steps: list, packet_id: str, source_type: str, source_name: str) -> list:
    """Copies of `steps`; each aggregated content row gets "packet": this call's outcome (or None)."""
    key = f"{source_type}/{source_name}"
    out = []
    for s in steps:
        s = dict(s)
        detail = s.get("detail") or {}
        if s.get("component") in CONTENT_COMPONENTS and isinstance(detail, dict) and "items" in detail:
            s["packet"] = _packet_view(detail, packet_id, key)
        out.append(s)
    return out
