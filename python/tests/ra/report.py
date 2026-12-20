"""The measure's report: the gates (spec section 1, RM1 / RM2 / RM3 / RM4 / RM5 / RM8 / RM9 / RM10), each with its
threshold, what was measured and pass / fail. Pure data shaping: no gate is decided anywhere else, and a missing or
malformed measurement fails its gate (fail closed). A step that could not run is a failed gate with the reason."""
from __future__ import annotations

import json
from pathlib import Path

SCHEMA_VERSION = 1
EXAMPLE = Path(__file__).with_name("report_example.json")
#: Thresholds (the spec's, never relaxed here).
RM8_RATIO = 0.99
RM9_ADDED_MS = 5.0  # bodies up to RM9_SMALL_BYTES: added p95
RM9_SMALL_BYTES = 32_000
RM9_RATE_MS_PER_KB = 0.1  # bodies over RM9_SMALL_BYTES: added p95 per KB (the CT ruling, kept for parity)
#: Smallest corpora the gates accept (a gate that passes over a handful of cases proves nothing).
MIN_RM1_CASES = 1000
MIN_RM2_BLOCK_CASES = 30  # RM2 asks for >= 60 cases over {block, warn}; the block half is measured here
MIN_RM2_SECRET_CASES = 20
MIN_RM4_CASES = 30
MIN_RM8_SLOTS = 200


def _gate(gid: str, title: str, threshold: str, measured, ok: bool, notes=None) -> dict:
    return {"id": gid, "title": title, "threshold": threshold, "measured": measured, "pass": bool(ok),
            "notes": list(notes or [])}


def _ext(external: dict, key: str, label: str, notes: list, required: bool = True) -> bool:
    """One external verdict (cargo / node test): True when it ran and passed. A step that did not run fails a required
    gate and is named in the notes; a step that ran and failed always fails."""
    r = (external or {}).get(key)
    if not isinstance(r, dict):
        notes.append(f"{label}: not run")
        return not required
    if not r.get("ran"):
        notes.append(f"{label}: not run ({r.get('reason')})")
        return not required
    if not r.get("passed"):
        notes.append(f"{label}: FAILED ({r.get('summary')})")
        return False
    notes.append(f"info: {label}: {r.get('summary')}")
    return True


def gate_rm1(r: dict, external: dict) -> dict:
    notes = list((r or {}).get("first_failures") or [])
    try:
        ok = (r["cases"] >= MIN_RM1_CASES and r["failures"] == 0 and r["live_http"]["leaks"] == 0
              and r["live_http"]["requests"] >= 7 and r["benign_stream_whole"] is True)
        ok = _ext(external, "rm1_every_offset", "Rust observer, every secret x every offset x every place", notes) and ok
        ok = _ext(external, "rm1_node", "Node embedded (stream-guard.test.js, embedded.test.js)", notes, False) and ok
    except (KeyError, TypeError):
        ok = False
        notes.append("the RM1 measurement is missing or malformed")
    return _gate("RM1", "Responses stream leak suite (proxy, embedded Python, live HTTP, Rust every offset, Node)",
                 f">= {MIN_RM1_CASES} cases, 0 secret bytes at the client, SDK output_text equal, benign stream whole",
                 r, ok, notes)


def gate_rm2(r: dict) -> dict:
    try:
        ok = (r["cases"] >= MIN_RM2_BLOCK_CASES and r["secret_cases"] >= MIN_RM2_SECRET_CASES and r["proxy_leaks"] == 0
              and r["embedded_leaks"] == 0 and r["pii_leaks"] == 0 and r["clean_changed"] == 0)
    except (KeyError, TypeError):
        ok = False
    return _gate("RM2", "Responses request leak corpus, block mode (proxy and embedded Python)",
                 f">= {MIN_RM2_BLOCK_CASES} block cases, 0 secrets or e-mails forwarded, clean bodies byte-identical",
                 r, ok, (r or {}).get("first_failures"))


def gate_rm3(r: dict, external: dict) -> dict:
    notes = list((r or {}).get("first_failures") or [])
    try:
        ok = (r["places"] > 0 and not r["places_not_slots"] and r["unknown_forwarded"] == 0 and r["unknown_not_400"] == 0)
        if r["places_not_slots"]:
            notes.append(f"places that are not slots: {r['places_not_slots']}")
        ok = _ext(external, "rm3_property", "cc-shape property tests (a marker in every string position)", notes) and ok
    except (KeyError, TypeError):
        ok = False
        notes.append("the RM3 measurement is missing or malformed")
    return _gate("RM3", "Every Responses string position is a slot or never text; unknown item types refused",
                 "0 uncovered positions, 100% of unknown item types refused 400 and not forwarded", r, ok, notes)


def gate_rm4(r: dict, rm8: dict, external: dict) -> dict:
    notes = list((r or {}).get("first_failures") or [])
    try:
        cost = rm8["cost"]
        ok = (r["corpus_cases"] >= MIN_RM4_CASES and r["responses_cases"] > 0
              and r["families"] == ["anthropic", "openai_chat", "openai_responses"]
              and r["row_mismatches"] == 0 and r["price_mismatches"] == 0
              and r["traffic_calls"] == 2 * r["responses_cases"] and r["streamed_calls"] == r["responses_cases"]
              and r["streamed_not_charged_once"] == 0 and r["whole_not_charged_once"] == 0
              and r["traffic_row_mismatches"] == 0 and r["traffic_price_mismatches"] == 0
              and r["stream_whole_rows_differ"] == 0
              and cost["calls"] == cost["rows"] > 0 and cost["row_mismatches"] == 0 and cost["price_mismatches"] == 0
              and cost["not_charged_once"] == 0)
        ok = _ext(external, "rm4_rust", "Rust usage corpus (cc-rules)", notes) and ok
        ok = _ext(external, "rm4_node", "Node usage corpus (budget.test.js)", notes, False) and ok
    except (KeyError, TypeError):
        ok = False
        notes.append("the RM4 measurement is missing or malformed")
    return _gate("RM4", "Responses spend: usage corpus and corpus traffic priced to the micro-dollar",
                 f">= {MIN_RM4_CASES} usage objects equal the hand-computed figure exactly in Python, Rust and Node; "
                 "100% of streamed calls charged once with the whole call's row; corpus traffic cost equals hand price",
                 {"usage_corpus": r, "corpus_traffic": (rm8 or {}).get("cost")}, ok, notes)


def gate_rm5(r: dict) -> dict:
    notes = []
    ok = False
    if not isinstance(r, dict) or not r.get("ran"):
        notes.append(f"RM5 not measured: {(r or {}).get('reason', 'not run')}")
    elif not r.get("passed"):
        notes.append(f"RM5 FAILED: {r.get('summary')}")
    else:
        ok = r.get("passed_count", 0) >= 4
        notes.append(f"info: {r.get('summary')}")
    return _gate("RM5", "Attribution: 10 calls in 3 conversations are 3 runs, 100% attributed, unattributed $0",
                 "3 runs with the right turns, every usage row has a run and workspace, org unattributed row $0", r,
                 ok, notes)


def gate_rm8(r: dict) -> dict:
    try:
        ok = (r["slots"] >= MIN_RM8_SLOTS and r["identical"] == r["slots"] and r["shape_mismatches"] == 0
              and r["saved_tokens_chat"] > 0 and r["ratio"] >= RM8_RATIO)
    except (KeyError, TypeError):
        ok = False
    return _gate("RM8", "Paired conversations: stateless Responses compresses as chat does",
                 f"100% of paired slots byte-identical, Responses saved >= {RM8_RATIO:.0%} of chat", r, ok)


def rm9_nonstream_ok(r: dict) -> tuple:
    """The non-stream gates (the CT ruling: <= RM9_ADDED_MS p95 for bodies up to 32 KB, <= RM9_RATE_MS_PER_KB p95 per
    KB above): (passed, notes). A side with no bodies is not measured; at least one side must be."""
    try:
        small, rate = r["bodies_up_to_32kb"], r["bodies_over_32kb"]
    except (KeyError, TypeError):
        return False, [(r or {}).get("error") or "the non-stream measurement has no body-size split"]
    if small == 0 and rate == 0:
        return False, ["no non-streamed Responses bodies were measured"]
    notes, ok = [], True
    if small and r["added_p95_ms_up_to_32kb"] > RM9_ADDED_MS:
        ok = False
        notes.append(f"added p95 (bodies <= 32 KB) is {r['added_p95_ms_up_to_32kb']} ms (limit {RM9_ADDED_MS:g})")
    if rate and r["rate_p95_ms_per_kb_over_32kb"] > RM9_RATE_MS_PER_KB:
        ok = False
        notes.append(f"added p95 per KB (bodies > 32 KB) is {r['rate_p95_ms_per_kb_over_32kb']} ms/KB "
                     f"(limit {RM9_RATE_MS_PER_KB:g})")
    return ok, notes


def gate_rm9(nonstream: dict, stream: dict, http: dict) -> dict:
    notes, ok = [], True
    try:
        good, why = rm9_nonstream_ok(nonstream)
        ok = ok and good
        notes += why
        notes.append(f"info: added p95 over all {nonstream['requests']} requests {nonstream['added_p95_ms']} ms "
                     f"(max {nonstream['added_max_ms']}); largest body {nonstream['body_bytes_max']} bytes; "
                     f"{nonstream['bodies_up_to_32kb']} bodies <= 32 KB: p95 {nonstream['added_p95_ms_up_to_32kb']} ms; "
                     f"{nonstream['bodies_over_32kb']} above: p95 {nonstream['rate_p95_ms_per_kb_over_32kb']} ms/KB")
        notes.append(f"info: the compiler step (the compression, which is the saving) is {nonstream.get('compile_step_p95_ms')} ms "
                     f"p95 of that; without it added p95 is {nonstream.get('added_without_compile_p95_ms')} ms overall, "
                     f"{nonstream.get('added_without_compile_p95_ms_up_to_32kb')} ms up to 32 KB, "
                     f"{nonstream.get('added_without_compile_rate_p95_ms_per_kb_over_32kb')} ms/KB above")
        notes.append(f"info: {len(nonstream.get('passes_added_p95_ms', []))} steady-state passes, the median stands; added p95 "
                     f"per pass {nonstream.get('passes_added_p95_ms')} ms overall, "
                     f"{nonstream.get('passes_added_p95_ms_up_to_32kb')} ms up to 32 KB, "
                     f"{nonstream.get('passes_rate_p95_ms_per_kb_over_32kb')} ms/KB above; the cold first pass: {nonstream.get('cold_first_pass')}")
        od = nonstream["over_direct"]
        notes.append(f"info: proxy minus direct upstream p50/p95 {od['session']['p50_ms']}/{od['session']['p95_ms']} ms "
                     f"(session), {od['cold']['p50_ms']}/{od['cold']['p95_ms']} ms (cold cache); this includes the "
                     "proxy's fixed per-request cost of all families")
        if stream.get("equal") is not True:
            ok = False
            notes.append(f"first text after {stream.get('first_text_after_chars')} deltas: not the common holdback")
        else:
            notes.append(f"info: first text after {stream['first_text_after_chars']['proxy']} one-character deltas "
                         f"(holdback {stream['holdback_chars']}), the same as chat and Anthropic")
        if isinstance(http, dict) and "error" not in http:
            notes.append(f"info: first text frame at the client p50/p95 {http['proxy_first_text_p50_ms']}/"
                         f"{http['proxy_first_text_p95_ms']} ms through the proxy, {http['direct_first_text_p50_ms']} ms "
                         f"direct (added p50/p95 {http['added_p50_ms']}/{http['added_p95_ms']} ms, provider streaming at "
                         "once; a real provider's speed is not measured)")
        else:
            ok = False
            notes.append("the first-token wall-clock measurement failed")
    except (KeyError, TypeError, AttributeError):
        ok = False
        notes.append("the RM9 measurement is missing or malformed")
    return _gate("RM9", "Latency: non-stream added p95, stream first text at the holdback",
                 f"added p95 <= {RM9_ADDED_MS:g} ms for bodies <= 32 KB and <= {RM9_RATE_MS_PER_KB:g} ms/KB above; "
                 "first text at the holdback release point (reported)",
                 {"nonstream_added": nonstream, "stream_first_text": stream, "stream_http": http}, ok, notes)


def gate_rm10(off: dict) -> dict:
    notes, ok = [], False
    try:
        if "error" in off:
            notes.append(off["error"])
        else:
            rm1_fail = off["rm1"]["failures"] > 0
            rm2_fail = off["rm2"]["proxy_leaks"] + off["rm2"]["embedded_leaks"] + off["rm2"]["pii_leaks"] > 0
            r4 = off["rm4"]
            rm4_rows = r4["row_mismatches"] + r4["traffic_row_mismatches"] > 0
            rm4_price = r4["price_mismatches"] + r4["traffic_price_mismatches"] > 0
            rm4_stream = r4["streamed_not_charged_once"] > 0
            built = "ra" in str(off.get("features", "")).lower() and off.get("ra_off_active") is True
            ok = rm1_fail and rm2_fail and rm4_rows and rm4_price and rm4_stream and built
            if not rm1_fail:
                notes.append("RM1 passed with the switch on: the leak suite does not exercise the stream hold")
            if not rm2_fail:
                notes.append("RM2 passed with the switch on: the leak corpus does not exercise the Responses slots")
            if not (rm4_rows and rm4_price):
                notes.append("RM4 found no cached-token pricing error with the switch on: the usage corpus does not exercise it")
            if not rm4_stream:
                notes.append("RM4 found no uncharged streamed call with the switch on: the traffic does not exercise it")
            if not built:
                notes.append("the child did not load a ra-off build with the switch on")
            notes.append(f"info: with the switch on RM1 failed {off['rm1']['failures']} of {off['rm1']['cases']} cases, "
                         f"RM2 leaked in {off['rm2']['proxy_leaks']} (proxy) and {off['rm2']['embedded_leaks']} "
                         f"(embedded) of {off['rm2']['cases']} cases, RM4 mis-mapped "
                         f"{r4['row_mismatches'] + r4['traffic_row_mismatches']} rows and mis-priced "
                         f"{r4['price_mismatches'] + r4['traffic_price_mismatches']}, left "
                         f"{r4['streamed_not_charged_once']} streamed calls not charged once")
    except (KeyError, TypeError):
        notes.append("the RM10 measurement is missing or malformed")
    return _gate("RM10", "Honesty: RM1, RM2 and RM4 re-run with CC_RA_OFF=1 (ra-off build)",
                 "RM1 and RM2 fail, RM4 reports the cached-token and uncharged-stream errors", off, ok, notes)


def build(results: dict) -> dict:
    """The report of a run: `results` holds the raw measures (`rm1`, `rm2`, `rm3`, `rm4`, `rm5`, `rm8`, `rm9_*`, `rm10`,
    `external`)."""
    ext = results.get("external") or {}
    gates = [gate_rm1(results.get("rm1"), ext), gate_rm2(results.get("rm2")), gate_rm3(results.get("rm3"), ext),
             gate_rm4(results.get("rm4"), results.get("rm8"), ext), gate_rm5(results.get("rm5")),
             gate_rm8(results.get("rm8")),
             gate_rm9(results.get("rm9_nonstream") or {}, results.get("rm9_stream") or {},
                      results.get("rm9_stream_http") or {}),
             gate_rm10(results.get("rm10") or {"error": "not run"})]
    return {"schema": SCHEMA_VERSION, "gates": gates, "pass": all(g["pass"] for g in gates),
            "failed": [g["id"] for g in gates if not g["pass"]], "core": results.get("core")}


def lines(report: dict) -> list:
    out = ["gate  result  threshold"]
    for g in report["gates"]:
        out.append(f"{g['id']:<5} {'PASS' if g['pass'] else 'FAIL':<6}  {g['title']}: {g['threshold']}")
        for n in g["notes"]:
            out.append(f"        - {n}")
    return out


def check_schema(report: dict) -> list:
    """What differs between `report` and the shape `report_example.json` documents (keys only; no values)."""
    example = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    problems = []
    for k in example:
        if k not in report:
            problems.append(f"missing key {k}")
    gate_keys = set(example["gates"][0])
    for g in report.get("gates", []):
        if set(g) != gate_keys:
            problems.append(f"gate {g.get('id')} has keys {sorted(g)}")
    return problems
