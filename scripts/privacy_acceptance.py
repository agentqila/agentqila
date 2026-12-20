"""Offline acceptance check of the telemetry privacy modes (Stage 2). No network, no live service.

Builds a THROWAWAY database on the Postgres server named by CC_ACCEPTANCE_DSN (a role that may CREATE DATABASE; the DSN
is never printed or stored), writes the same runs under each mode, and prints for every mode:
  1. what is stored (shape of the stored person/session identifiers, never the raw values);
  2. which routes answer 403 aggregate_only (the same predicate the dashboard's ScopeGuard uses);
  3. what the minimum group size hides;
  4. a re-identification round trip (pseudonymised_controlled with a recipient key): request, two custodians,
     release, offline open; and that an admin and a self-approver are refused.
It exits 1 when a RAW identifier is found in any stored text of a non-standard mode, or when standard mode does not store
today's values, or when a round-trip or 403 expectation fails. It drops the throwaway database before it exits.

Pseudonymised data is personal data (GDPR Art. 4(5)); nothing printed here calls it anonymous. This is a technical
check, not legal advice and not a works agreement. See docs/privacy/telemetry-schema-and-modes.md.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

KEY = bytes(range(32))  # a fixed throwaway install key: the real key file is never read
PEOPLE = 17
MIN_GROUP = 5
GROUPS = (("model-alpha", 10), ("model-beta", 4), ("model-gamma", 3))  # people per group; 4 and 3 are below MIN_GROUP
HEX16 = re.compile(r"[0-9a-f]{16}")
FAILED: list = []
SOURCE: list = [None]  # the connectionless profile source (the proxy registers one); re-registered after each reset


def check(ok: bool, what: str) -> None:
    print(f"    [{'ok' if ok else 'FAIL'}] {what}")
    if not ok:
        FAILED.append(what)


def raw_person(i: int) -> str:
    return f"person{i:02d}@acme-raw.example"


def raw_session(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def raw_sdk_user(i: int) -> str:
    return f"sdk-user-raw-{i:02d}"


def raw_sdk_session(i: int) -> str:
    return f"sdk-session-raw-{i:02d}"


BASE = [0]  # each mode uses its own block of raw identifiers, so the scan of one mode never sees another's rows


def sentinels() -> list:
    out: list = []
    for i in range(BASE[0], BASE[0] + PEOPLE):
        out += [raw_person(i), raw_session(i), raw_sdk_user(i), raw_sdk_session(i)]
    return out


def profile(mode: str, recipient: str | None = None) -> dict:
    from context_compiler import telemetry_rules
    p = {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]), "mode": mode,
         "min_group_size": MIN_GROUP}
    if recipient:
        p["recipients"] = [{"key_id": "custodian-1", "public_key": recipient}]
    return p


def build_schema(c) -> None:
    from context_compiler import attachments_store, runs, runs_turn_repair, tool_decisions_store, trace
    from context_compiler import catalog_store as store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    c.execute(SCHEMA_SQL)
    with c.transaction():
        c.execute(runs.RUN_TABLES_SQL)
    store.ensure_schema(c)
    c.execute(trace.TRACE_TABLE_DDL)
    c.execute(attachments_store.ATTACHMENTS_DDL)
    c.execute(tool_decisions_store.TOOL_DECISIONS_DDL)
    c.execute(runs_turn_repair._CREATE)
    c.execute(runs_turn_repair._CREATE_META)


def make_workspace(c, ws: str, prof: dict | None) -> None:
    from context_compiler import privacy_stage
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s) "
              "ON CONFLICT DO NOTHING", (ws, ws))
    if prof is not None:
        c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) "
                  "VALUES (%s, jsonb_build_object('telemetry_schema', %s::jsonb))", (ws, json.dumps(prof)))
    privacy_stage._reset_for_tests()  # also clears the source
    privacy_stage.set_source(SOURCE[0])


def write_runs(c, ws: str) -> dict:
    """One root run per person through the real write sites; returns {group: [run_id]} and the per-person ids."""
    from context_compiler import runs, tool_access_store, workspace_store
    from context_compiler.metrics.base import TelemetryPacket
    from context_compiler.metrics.postgres import (INSERT_TELEMETRY_SQL, SPAN_END_SQL, SPAN_START_SQL, UPSERT_RUN_SQL,
                                                   PostgresSink)
    from context_compiler.metrics.workspace_queue import workspace_scope
    by_group: dict = {g: [] for g, _ in GROUPS}
    person = BASE[0]
    for group, n in GROUPS:
        for _ in range(n):
            i, rid = person, str(uuid.uuid4())
            person += 1
            ctx = runs.RunContext(run_id=rid, parent_run_id=None, tool_use_id="", session_id=raw_session(i), turn_seq=1,
                                  new_turn=True, first_request=True, title="")
            trace = SimpleNamespace(run=ctx, usage_row={}, identity={"workspace": ws}, policy={}, started_at=None)
            c.execute(UPSERT_RUN_SQL, runs.run_delta(trace, []))
            workspace_store.attribute_run(c, {"run_id": rid, "workspace": ws, "principal": raw_person(i),
                                              "credential": "0123456789abcdef", "chain": [raw_person(i)]})
            c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, request_id, run_id) "
                      "VALUES ('', %s, 1000, 200, %s::uuid, %s::uuid)", (group, str(uuid.uuid4()), rid))
            tool_access_store.insert_decisions(c, [{
                "request_id": str(uuid.uuid4()), "run_id": rid, "workspace_id": ws, "principal_id": raw_person(i),
                "chain": [raw_person(i)], "phase": "request", "tool": "Bash", "outcome": "withheld",
                "reason": "not_granted"}])
            span = str(uuid.uuid4())
            c.execute(SPAN_START_SQL, {"span_id": span, "agent_id": "a", "environment": "", "start_time": 0,
                                       "metadata": "{}", "parent_span_id": None, "conversation_id": "",
                                       "kind": "run", "name": "", "run_id": rid, "turn_seq": None,
                                       "command_head": None})
            pkt = TelemetryPacket(agent_id="a", session_id=raw_sdk_session(i), user_id=raw_sdk_user(i))
            pkt.span_id = span
            with workspace_scope(ws):
                params = PostgresSink._private_ids(PostgresSink._packet_to_params(pkt))
            c.execute(INSERT_TELEMETRY_SQL, params)
            c.execute(SPAN_END_SQL, {"span_id": span, "agent_id": "a", "environment": "", "start_time": 0,
                                     "duration_ms": 1, "is_error": None})
            by_group[group].append(rid)
    return by_group


def scan_raw(c) -> list:
    """Every cc_* table as text, searched for any raw identifier written above. Returns the (table, value) hits."""
    hits = []
    tables = [r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                      "AND tablename LIKE 'cc\\_%'").fetchall()]
    needles = sentinels()
    for t in tables:
        text = "\n".join(r[0] for r in c.execute(f'SELECT row_to_json(x)::text FROM "{t}" x').fetchall())
        if not text:
            continue
        for n in needles:
            if n in text:
                hits.append((t, "<raw identifier #%d>" % needles.index(n)))
                break
    return hits


def describe_stored(c, ws: str) -> dict:
    row = c.execute("SELECT principal_id, chain, principal_sealed FROM cc_run_workspaces WHERE workspace_id = %s "
                    "LIMIT 1", (ws,)).fetchone()
    sess = c.execute("SELECT s.session_id FROM cc_runs s JOIN cc_run_workspaces w ON w.run_id = s.run_id "
                     "WHERE w.workspace_id = %s LIMIT 1", (ws,)).fetchone()[0]
    tel = c.execute("SELECT t.user_id, t.session_id FROM cc_telemetry t JOIN cc_spans s ON s.span_id = t.span_id "
                    "JOIN cc_run_workspaces w ON w.run_id = s.run_id WHERE w.workspace_id = %s LIMIT 1",
                    (ws,)).fetchone()
    tad = c.execute("SELECT principal_id FROM cc_tool_access_decisions WHERE workspace_id = %s LIMIT 1",
                    (ws,)).fetchone()[0]
    distinct = c.execute("SELECT count(DISTINCT principal_id) FROM cc_run_workspaces WHERE workspace_id = %s",
                         (ws,)).fetchone()[0]

    def shape(v):
        if v in (None, ""):
            return "empty" if v == "" else "NULL"
        v = str(v)
        if HEX16.fullmatch(v):
            return "pseudonym (16 hex)"
        return "RAW-LOOKING value (%d chars)" % len(v) if any(s == v for s in sentinels()) else "other (%d chars)" % len(v)
    return {"run principal": shape(row[0]), "run chain[0]": shape((row[1] or [None])[0]),
            "sealed principal copy": "present (enc1 token)" if row[2] else "none",
            "run session id": shape(sess), "sdk user id": shape(tel[0]), "sdk session id": shape(tel[1]),
            "tool-access principal": shape(tad), "distinct stored people": distinct}


def routes_403(mode: str) -> tuple:
    """(blocked, open_) from the dashboard's own route predicate; aggregate_only blocks, the other modes do not."""
    from context_compiler.dashboard import scope
    sample = ["/api/runs", "/api/runs/{run_id}", "/api/sessions", "/api/users", "/api/spans", "/api/trace/graph",
              "/api/series", "/api/models/{model:path}/series", "/api/time-use/daily", "/api/audit", "/api/privacy-mode",
              "/api/telemetry/schema", "/api/clients", "/api/models/summary", "/api/cost"]
    in_set = [p for p in sample if scope.is_aggregate_only_route(("GET", p))]
    blocked = in_set if mode == "aggregate_only" else []
    return blocked, [p for p in sample if p not in blocked]


def floor_view(c, by_group: dict, ws: str) -> dict:
    from context_compiler import privacy_stage
    rows = []
    for group, rids in by_group.items():
        n = c.execute("SELECT count(DISTINCT principal_id) FROM cc_run_workspaces WHERE workspace_id = %s "
                      "AND run_id = ANY(%s::uuid[])", (ws, rids)).fetchone()[0]
        rows.append({"key": group, "people": int(n), "values": {"requests": float(len(rids))}})
    first = privacy_stage.floor_rows(rows, MIN_GROUP)
    hidden = set(first["hidden_keys"])
    rem = c.execute("SELECT count(DISTINCT principal_id) FROM cc_run_workspaces WHERE workspace_id = %s "
                    "AND run_id = ANY(%s::uuid[])", (ws, [r for g, rs in by_group.items() if g in hidden for r in rs])
                    ).fetchone()[0] if hidden else None
    return privacy_stage.floor_rows(rows, MIN_GROUP, remainder_people=rem), rows


def main() -> int:
    dsn = os.environ.get("CC_ACCEPTANCE_DSN", "")
    if not dsn:
        print("set CC_ACCEPTANCE_DSN to a Postgres role that may CREATE DATABASE (it is never printed)", file=sys.stderr)
        return 2
    import psycopg
    from context_compiler import _core, privacy_custody as pc, privacy_stage
    privacy_stage._install_key = lambda: KEY  # type: ignore[assignment] - throwaway key; never reads the install key
    name = "cc_acceptance_" + uuid.uuid4().hex[:10]
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        with psycopg.connect(psycopg.conninfo.make_conninfo(dsn, dbname=name), autocommit=True) as c:
            scratch = psycopg.conninfo.make_conninfo(dsn, dbname=name)

            def source(workspace):  # what the proxy registers: the stored profile, for writers without a connection
                from context_compiler import telemetry_rules
                with psycopg.connect(scratch) as rc:
                    return telemetry_rules.load_all(rc).get(workspace)
            SOURCE[0] = source
            run(c, _core, pc, privacy_stage)
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        print("\nthrowaway database dropped")
    print("\nRESULT:", "FAIL (%d)" % len(FAILED) if FAILED else "all checks passed")
    for f in FAILED:
        print("  failed:", f)
    return 1 if FAILED else 0


def run(c, _core, pc, privacy_stage) -> None:
    build_schema(c)
    priv, pub = _core.telemetry_seal_keypair()[:2]
    print("Telemetry privacy modes, offline acceptance (%d people, groups %s, minimum group size %d)\n"
          % (PEOPLE, ", ".join(f"{g}={n}" for g, n in GROUPS), MIN_GROUP))
    modes = [("standard", None), ("aggregate_only", None), ("pseudonymised_controlled", pub)]
    for index, (mode, recipient) in enumerate(modes):
        BASE[0] = 100 * index
        ws = "ws_" + mode
        print(f"== mode: {mode}")
        make_workspace(c, ws, None if mode == "standard" else profile(mode, recipient))
        by_group = write_runs(c, ws)

        print("  1. stored")
        stored = describe_stored(c, ws)
        for k, v in stored.items():
            print(f"    {k}: {v}")
        if mode == "standard":
            check(stored["run principal"].startswith("RAW"), "standard stores today's values (unchanged)")
        else:
            check(stored["run principal"] == "pseudonym (16 hex)" and stored["run session id"] == "pseudonym (16 hex)"
                  and stored["sdk user id"] == "pseudonym (16 hex)", "person and session identifiers are pseudonyms")
            check(stored["distinct stored people"] == PEOPLE, "pseudonyms still count %d distinct people" % PEOPLE)
        check((stored["sealed principal copy"] != "none") == (mode == "pseudonymised_controlled"),
              "sealed copy only in pseudonymised_controlled with a recipient")

        print("  2. routes")
        blocked, open_ = routes_403(mode)
        print("    answer 403 aggregate_only (%d): %s" % (len(blocked), ", ".join(blocked) or "none"))
        print("    stay open (%d): %s" % (len(open_), ", ".join(open_)))
        check(bool(blocked) == (mode == "aggregate_only"), "403 aggregate_only only in aggregate_only")
        check("/api/audit" in open_ and "/api/privacy-mode" in open_, "audit and mode routes are never blocked")

        print("  3. group floor (minimum %d)" % MIN_GROUP)
        if mode == "standard":
            print("    not applied in standard mode")
        else:
            floored, rows = floor_view(c, by_group, ws)
            for r in floored["rows"]:
                print(f"    shown: {r['key']}: people={r['people']} requests={r['values'].get('requests')}")
            print("    hidden keys:", ", ".join(floored["hidden_keys"]) or "none")
            visible = [r for r in floored["rows"] if r["key"] in dict(GROUPS)]
            check(all(r["people"] >= MIN_GROUP for r in floored["rows"]), "no shown row has fewer than %d people" % MIN_GROUP)
            check(not ({"model-beta", "model-gamma"} & {r["key"] for r in visible}), "groups of 4 and 3 people are hidden")
            total = sum(r["values"].get("requests", 0) for r in floored["rows"])
            check(total == float(PEOPLE), "totals still add up through the hidden remainder (%s of %d)" % (total, PEOPLE))

        print("  4. raw identifier scan of every cc_* table")
        hits = scan_raw(c)
        if mode == "standard":
            check(bool(hits), "standard keeps raw values (expected, nothing to hide)")
        else:
            for h in hits:
                print("    RAW IDENTIFIER in", h[0])
            check(not hits, "no raw identifier in any stored text")

        if mode == "pseudonymised_controlled":
            print("  5. re-identification round trip (dual control)")
            pseudo, = c.execute("SELECT principal_id FROM cc_run_workspaces WHERE workspace_id = %s LIMIT 1",
                                (ws,)).fetchone()
            reason = "acceptance check: simulated incident SEC-0001"
            rid = pc.request(c, ws, "admin-a", pseudo, reason)
            for who, is_c, expect in (("admin-b", False, "not_found"), ("admin-a", True, "self_approval")):
                try:
                    pc.approve(c, ws, rid, who, is_c)
                    check(False, f"{who} (custodian={is_c}) must be refused")
                except pc.CustodyError as e:
                    check(e.code == expect, f"{who} (custodian={is_c}) refused with {e.code}")
            check(pc.approve(c, ws, rid, "custodian-a", True) == "requested", "first custodian approval keeps it pending")
            try:
                pc.release(c, ws, rid, "custodian-a", True)
                check(False, "release before two approvals must be refused")
            except pc.CustodyError as e:
                check(e.code == "not_approved", "release before two approvals refused (%s)" % e.code)
            try:
                pc.approve(c, ws, rid, "custodian-a", True)
                check(False, "the same custodian cannot approve twice")
            except pc.CustodyError as e:
                check(e.code == "already_approved", "same custodian twice refused (%s)" % e.code)
            check(pc.approve(c, ws, rid, "custodian-b", True) == "approved", "second distinct custodian approves")
            try:
                pc.release(c, ws, rid, "admin-b", False)
                check(False, "an admin must not release")
            except pc.CustodyError as e:
                check(e.code == "not_found", "admin release refused (%s)" % e.code)
            tokens = pc.release(c, ws, rid, "custodian-b", True)
            opened = {_core.telemetry_seal_open(t, priv) for t in tokens}
            check(len(opened) == 1 and next(iter(opened)) in sentinels(),
                  "released token opens offline to exactly one raw person (%d token(s))" % len(tokens))
            try:
                pc.release(c, ws, rid, "custodian-b", True)
                check(False, "second release must be refused")
            except pc.CustodyError as e:
                check(e.code == "already_released", "single use: second release refused (%s)" % e.code)
            audit = "\n".join(r[0] for r in c.execute("SELECT row_to_json(x)::text FROM cc_privacy_audit x").fetchall())
            check(not any(s in audit for s in sentinels()) and not any(t in audit for t in tokens),
                  "audit rows hold no raw identifier and no token")
        print()


if __name__ == "__main__":
    raise SystemExit(main())
