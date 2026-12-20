"""Write-time pseudonymisation (telemetry stage 2, task S2): the write sites store what privacy_stage returns.

Standard stores today's values (golden compare); aggregate_only and pseudonymised_controlled (and a degraded,
malformed profile) store no raw principal, session or conversation id. The run tree still reads back, cost by
principal groups by pseudonym with the same sums, a failing helper stores "" and counts, another Standard workspace in
the same process is unaffected, and the proxy-style write (no connection, a registered source) pseudonymises."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

from context_compiler import privacy_stage as ps
from context_compiler import runs, scale, telemetry_rules, workspace_store
from test_proxy_runs import proxy  # noqa: F401 - the proxy module fixture (proxy/cc_proxy.py loaded once)
from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.postgres import (INSERT_TELEMETRY_SQL, SPAN_END_SQL, SPAN_START_SQL, UPSERT_RUN_SQL,
                                               PostgresSink)
from context_compiler.metrics.workspace_queue import workspace_scope

pytestmark = requires_postgres

KEY = bytes(range(32))
PRINCIPAL = "alice@example.com"
DELEGATE = "agent-delegate-7"
SESSION = "11111111-2222-3333-4444-555555555555"
CONVERSATION = "conv-first-message-digest-raw"
SDK_USER = "sdk-user-raw-name"
SDK_SESSION = "sdk-session-raw-id"
RAW = (PRINCIPAL, DELEGATE, SESSION, CONVERSATION, SDK_USER, SDK_SESSION)
MODES = ("aggregate_only", "pseudonymised_controlled", "degraded")
HEX16 = re.compile(r"[0-9a-f]{16}")


def prof(mode):
    return {"version": 1, "catalog_version": str(telemetry_rules.options()["catalog_version"]), "mode": mode}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    ps._reset_for_tests()
    monkeypatch.setattr(ps, "_install_key", lambda: KEY)
    yield
    ps._reset_for_tests()


@pytest.fixture
def db(proxy, monkeypatch):
    """A scratch database with every schema, the proxy module in local mode with a conversation key, and a
    connectionless profile source (S1's set_source; the test's own reader, independent of S2 code)."""
    import psycopg
    from test_rls_inventory_pg import apply_all_schemas
    monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
    monkeypatch.setattr(proxy, "_TRACE_CONV_KEY", ["11" * 32])
    with scratch_dsn("cc_privwrite") as dsn, psycopg.connect(dsn, autocommit=True) as c:
        apply_all_schemas(c)

        def source(ws):  # what the proxy registers: the stored profile, for writers built without a connection
            with psycopg.connect(dsn) as rc:
                return telemetry_rules.load_all(rc).get(ws)
        ps.set_source(source)
        yield SimpleNamespace(dsn=dsn, c=c, proxy=proxy)


def _workspace(c, ws, mode):
    c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES (%s, 'org_default', %s) "
              "ON CONFLICT DO NOTHING", (ws, ws))
    if mode == "standard":
        return
    raw = '[1, 2]' if mode == "degraded" else json.dumps(prof(mode))
    c.execute("INSERT INTO cc_workspace_settings (workspace_id, settings) "
              "VALUES (%s, jsonb_build_object('telemetry_schema', %s::jsonb))", (ws, raw))


def _trace(ws, run_id, parent=None, session=SESSION):
    ctx = runs.RunContext(run_id=run_id, parent_run_id=parent, tool_use_id="", session_id=session, turn_seq=1,
                          new_turn=True, first_request=True, title="")
    return SimpleNamespace(run=ctx, usage_row={}, identity={"workspace": ws}, policy={}, started_at=None)


def _private_ids(params):
    """The telemetry writer's id step (PostgresSink.emit); without S2 the params go through unchanged."""
    return getattr(PostgresSink, "_private_ids", lambda p: p)(params)


def _step(c, run, conv, detail, component="x"):
    c.execute("INSERT INTO cc_trace_steps (request_id, conversation_id, agent_id, seq, component, action, decision, "
              "tokens_before, tokens_after, duration_ms, detail, run_id) VALUES (%s::uuid, %s, '', 1, %s, 'passed', "
              "'', 0, 0, 0, %s::jsonb, %s::uuid)", (str(uuid.uuid4()), conv, component, json.dumps(detail), run))


def _write_all(env, ws, principal=PRINCIPAL, delegate=DELEGATE, session=SESSION, conversation=CONVERSATION,
               sdk_user=SDK_USER, sdk_session=SDK_SESSION):
    """One run through every S2 writer path for one workspace; returns (root, child, conv, span)."""
    from context_compiler import tool_access_store
    c = env.c
    root, child = str(uuid.uuid4()), str(uuid.uuid4())
    for rid, parent in ((root, None), (child, root)):  # cc_runs (runs.run_delta, no connection)
        c.execute(UPSERT_RUN_SQL, runs.run_delta(_trace(ws, rid, parent, session), []))
    workspace_store.attribute_run(c, {"run_id": root, "workspace": ws, "principal": principal,
                                      "credential": "0123456789abcdef", "chain": [principal, delegate]})
    c.execute("INSERT INTO cc_llm_usage (agent_id, model, input_tokens, output_tokens, request_id, run_id) "
              "VALUES ('', 'claude-sonnet-4-5', 1000, 200, %s::uuid, %s::uuid)", (str(uuid.uuid4()), child))
    # the conversation id trace rows / spans carry (proxy._stored_conversation, local mode)
    conv = env.proxy._stored_conversation(conversation, ws)
    span = str(uuid.uuid4())
    # the proxy's attribution step (CCProxyHandler._identified) as the trace writer stores it
    steps = []
    trace = SimpleNamespace(step=lambda *a, **kw: steps.append(kw.get("detail")))
    ident = {"workspace": ws, "principal": principal, "chain": [principal, delegate],
             "credential_id": "0123456789abcdef", "unattributed": False}
    env.proxy.CCProxyHandler._identified(SimpleNamespace(), trace, ident, "token")
    _step(c, root, conv, steps[0], "attribution")
    # tool access decisions (proxy trace writer and embedded runtime both call insert_decisions)
    tool_access_store.insert_decisions(c, [{"request_id": str(uuid.uuid4()), "run_id": root, "workspace_id": ws,
                                            "principal_id": principal, "chain": [principal, delegate],
                                            "phase": "request", "tool": "Bash", "outcome": "withheld",
                                            "reason": "not_granted"}])
    # SDK telemetry rows and their span (cc_spans aggregates user_id / session_id from cc_telemetry)
    c.execute(SPAN_START_SQL, {"span_id": span, "agent_id": "a", "environment": "", "start_time": 0, "metadata": "{}",
                               "parent_span_id": None, "conversation_id": conv, "kind": "run", "name": "",
                               "run_id": root, "turn_seq": None, "command_head": None})
    pkt = TelemetryPacket(agent_id="a", session_id=sdk_session, user_id=sdk_user)
    pkt.span_id = span
    with workspace_scope(ws):
        params = _private_ids(PostgresSink._packet_to_params(pkt))
    c.execute(INSERT_TELEMETRY_SQL, params)
    c.execute(SPAN_END_SQL, {"span_id": span, "agent_id": "a", "environment": "", "start_time": 0, "duration_ms": 1,
                             "is_error": None})
    return root, child, conv, span


def _stored(c, root, child, span):
    rw = c.execute("SELECT principal_id, credential_id, chain FROM cc_run_workspaces WHERE run_id = %s::uuid",
                   (root,)).fetchone()
    sessions = [r[0] for r in c.execute("SELECT session_id FROM cc_runs WHERE run_id = ANY(%s::uuid[]) "
                                        "ORDER BY parent_run_id NULLS FIRST", ([root, child],)).fetchall()]
    conv, step = c.execute("SELECT conversation_id, detail FROM cc_trace_steps WHERE run_id = %s::uuid "
                           "AND component = 'attribution'", (root,)).fetchone()
    tad = c.execute("SELECT principal_id, chain FROM cc_tool_access_decisions WHERE run_id = %s::uuid",
                    (root,)).fetchone()
    tel = c.execute("SELECT user_id, session_id FROM cc_telemetry WHERE span_id = %s::uuid", (span,)).fetchone()
    sp = c.execute("SELECT user_id, session_id, conversation_id FROM cc_spans WHERE span_id = %s::uuid",
                   (span,)).fetchone()
    return {"principal": rw[0], "credential": rw[1], "chain": rw[2], "sessions": sessions, "conv": conv,
            "step": (step["principal_id"], step["chain"]), "tool_access": (tad[0], tad[1]),
            "telemetry": tuple(tel), "span": tuple(sp)}


def _dump(c):
    """Every row of the tables the write sites reach, as text (raw-value scan)."""
    out = []
    for t in ("cc_run_workspaces", "cc_runs", "cc_trace_steps", "cc_telemetry", "cc_spans", "cc_run_projects",
              "cc_exec_events", "cc_llm_usage", "cc_tool_access_decisions"):
        out += [json.dumps(r, default=str) for r in c.execute(f"SELECT row_to_json(x) FROM {t} x").fetchall()]
    return "\n".join(out)


# --- per site: Standard is today's value; pseudonymous modes store no raw identifier -----------------------------

def test_standard_stores_todays_values(db):
    _workspace(db.c, "ws_std", "standard")
    root, child, conv, span = _write_all(db, "ws_std")
    s = _stored(db.c, root, child, span)
    assert s == {"principal": PRINCIPAL, "credential": "0123456789abcdef", "chain": [PRINCIPAL, DELEGATE],
                 "sessions": [SESSION, SESSION], "conv": CONVERSATION,
                 "step": (PRINCIPAL, [PRINCIPAL, DELEGATE]), "tool_access": (PRINCIPAL, [PRINCIPAL, DELEGATE]),
                 "telemetry": (SDK_USER, SDK_SESSION), "span": (SDK_USER, SDK_SESSION, CONVERSATION)}
    assert ps.status()["pseudonym_failures"] == 0


def _pseudo(db, mode):
    _workspace(db.c, "ws_p", mode)
    root, child, conv, span = _write_all(db, "ws_p")
    return _stored(db.c, root, child, span), root, child


@pytest.mark.parametrize("mode", MODES)
def test_site_run_workspaces_principal_and_chain(db, mode):
    s, *_ = _pseudo(db, mode)
    assert s["principal"] != PRINCIPAL and HEX16.fullmatch(s["principal"]), s["principal"]
    assert s["chain"] != [PRINCIPAL, DELEGATE] and all(HEX16.fullmatch(p) for p in s["chain"]), s["chain"]
    assert s["chain"][0] == s["principal"]
    # the token id is 1:1 with the principal: pseudonymised in its own domain, never the raw id or the person's
    cred = ps.credential(db.c, "ws_p", "0123456789abcdef")
    assert s["credential"] == cred != "0123456789abcdef" and HEX16.fullmatch(cred) and cred != s["principal"]


@pytest.mark.parametrize("mode", MODES)
def test_credential_id_is_not_stored_raw_in_the_namespace_row_or_the_proxy_step(db, mode):
    _workspace(db.c, "ws_p", mode)
    db.c.execute("UPDATE cc_workspaces SET runs_schema_id = 'ns_default' WHERE workspace_id = 'ws_p'")
    _write_all(db, "ws_p")
    cred = ps.credential(db.c, "ws_p", "0123456789abcdef")
    assigned = [r[0] for r in db.c.execute("SELECT assigned_by FROM cc_run_namespaces").fetchall()]
    steps = db.c.execute("SELECT detail->>'credential_id', decision FROM cc_trace_steps "
                         "WHERE component = 'attribution'").fetchall()
    assert assigned and all(a == f"token:{cred}" for a in assigned), assigned
    assert steps and all(d == cred for d, _n in steps), steps
    notes = []  # the note the proxy stores with the step (the test helper does not keep it)
    trace = SimpleNamespace(step=lambda comp, st, note, detail=None: notes.append(note))
    ident = {"workspace": "ws_p", "principal": PRINCIPAL, "chain": [PRINCIPAL], "credential_id": "0123456789abcdef",
             "unattributed": False}
    db.proxy.CCProxyHandler._identified(SimpleNamespace(), trace, ident, "token")
    assert "0123456789abcdef" not in notes[0] and PRINCIPAL not in notes[0] and f"token {cred}:" in notes[0], notes


def test_credential_domain_differs_from_person_and_session(db):
    _workspace(db.c, "ws_p", "aggregate_only")
    v = "0123456789abcdef"
    assert len({ps.credential(db.c, "ws_p", v), ps.person(db.c, "ws_p", v), ps.session(db.c, "ws_p", v)}) == 3


@pytest.mark.parametrize("mode", MODES)
def test_site_runs_session_id(db, mode):
    s, *_ = _pseudo(db, mode)
    assert SESSION not in s["sessions"] and all(HEX16.fullmatch(x) for x in s["sessions"]), s["sessions"]
    assert s["sessions"][0] == s["sessions"][1] != s["principal"]  # one session; domain separated from the person


@pytest.mark.parametrize("mode", MODES)
def test_site_conversation_id(db, mode):
    s, *_ = _pseudo(db, mode)
    assert s["conv"] != CONVERSATION and HEX16.fullmatch(s["conv"]), s["conv"]
    assert s["span"][2] == s["conv"]


@pytest.mark.parametrize("mode", MODES)
def test_site_telemetry_and_spans_user_session(db, mode):
    s, *_ = _pseudo(db, mode)
    assert SDK_USER not in s["telemetry"] and SDK_SESSION not in s["telemetry"], s["telemetry"]
    assert all(HEX16.fullmatch(x) for x in s["telemetry"] + s["span"][:2]), (s["telemetry"], s["span"])


@pytest.mark.parametrize("mode", MODES)
def test_site_proxy_attribution_step_detail(db, mode):
    s, *_ = _pseudo(db, mode)
    principal, chain = s["step"]
    assert principal != PRINCIPAL and HEX16.fullmatch(principal), principal
    assert chain == s["chain"], chain


@pytest.mark.parametrize("mode", MODES)
def test_site_tool_access_decisions(db, mode):
    s, *_ = _pseudo(db, mode)
    principal, chain = s["tool_access"]
    assert principal != PRINCIPAL and HEX16.fullmatch(principal), principal
    assert chain == s["chain"], chain


@pytest.mark.parametrize("mode", ("standard",) + MODES)
def test_tool_access_member_filter_finds_own_rows(db, mode):
    from context_compiler import tool_access_store
    _workspace(db.c, "ws_p", mode)
    root = _write_all(db, "ws_p")[0]
    rows = tool_access_store.workspace_access(db.c, "ws_p", principal_id=PRINCIPAL)["rows"]
    assert [r["run_id"] for r in rows] == [root], rows
    assert tool_access_store.workspace_access(db.c, "ws_p", principal_id=DELEGATE)["rows"] == []


@pytest.mark.parametrize("mode", ("standard",) + MODES)
def test_runtime_run_ownership_matches_through_the_pseudonym(db, mode):
    from context_compiler import runtime_api
    _workspace(db.c, "ws_p", mode)
    root = _write_all(db, "ws_p")[0]
    owner = db.c.execute(runtime_api.OWNER_SQL, (root,)).fetchone()
    assert runtime_api._owns(db.c, owner, SimpleNamespace(workspace="ws_p", principal=PRINCIPAL)), owner
    assert not runtime_api._owns(db.c, owner, SimpleNamespace(workspace="ws_p", principal=DELEGATE))
    assert not runtime_api._owns(db.c, owner, SimpleNamespace(workspace="ws_x", principal=PRINCIPAL))


@pytest.mark.parametrize("mode", MODES)
def test_pseudonymous_modes_store_no_raw_identifier_and_tree_reads_back(db, mode):
    s, root, child = _pseudo(db, mode)
    dump = _dump(db.c)
    for raw in RAW:
        assert raw not in dump, raw
    assert db.c.execute("SELECT parent_run_id::text FROM cc_runs WHERE run_id = %s::uuid", (child,)).fetchone()[0] \
        == root


def test_cost_by_principal_groups_by_pseudonym_with_equal_sums(db):
    from context_compiler import cost_store
    since = datetime.now(timezone.utc) - timedelta(days=1)
    _workspace(db.c, "ws_std", "standard")
    _workspace(db.c, "ws_p", "pseudonymised_controlled")
    _write_all(db, "ws_std")
    _write_all(db, "ws_p")
    std = cost_store.principal_spend(db.c, since, "ws_std")
    pse = cost_store.principal_spend(db.c, since, "ws_p")
    assert list(std) == [PRINCIPAL]
    (key,) = pse
    assert HEX16.fullmatch(key)
    assert json.dumps(pse[key], sort_keys=True, default=str) == json.dumps(std[PRINCIPAL], sort_keys=True,
                                                                         default=str)


def test_failing_helper_stores_empty_and_counts(db, monkeypatch):
    monkeypatch.setattr(ps, "_install_key", lambda: None)
    _workspace(db.c, "ws_p", "aggregate_only")
    root, child, conv, span = _write_all(db, "ws_p")
    s = _stored(db.c, root, child, span)
    assert s["principal"] == "" and s["chain"] == ["", ""] and s["sessions"] == ["", ""]
    assert s["step"] == ("", ["", ""]) and s["tool_access"] == ("", ["", ""])
    assert s["telemetry"] == ("", "") and s["span"][:2] == ("", "")
    assert ps.status()["pseudonym_failures"] >= 10
    dump = _dump(db.c)
    for raw in (PRINCIPAL, DELEGATE, SESSION, SDK_USER, SDK_SESSION):
        assert raw not in dump, raw


def test_other_standard_workspace_unaffected_in_same_process(db):
    _workspace(db.c, "ws_p", "aggregate_only")
    _workspace(db.c, "ws_std", "standard")
    p = _write_all(db, "ws_p")
    s = _write_all(db, "ws_std")
    sp, ss = _stored(db.c, p[0], p[1], p[3]), _stored(db.c, s[0], s[1], s[3])
    assert HEX16.fullmatch(sp["principal"])
    assert ss["principal"] == PRINCIPAL and ss["sessions"] == [SESSION, SESSION] and ss["conv"] == CONVERSATION
    assert ss["telemetry"] == (SDK_USER, SDK_SESSION) and ss["step"][0] == PRINCIPAL
    assert ss["tool_access"][0] == PRINCIPAL


# --- catch-all: no sentinel survives in any text/JSON column of the scratch database ------------------------------

S_PRINCIPAL = "SENTINEL_PERSON_alice@example.test"
S_DELEGATE = "SENTINEL_DELEGATE_q7"
S_SESSION = "SENTINEL_SESSION_5b1f"
S_CONV = "SENTINEL_CONV_c42"
S_USER = "SENTINEL_SDKUSER_x9"
S_SDK_SESSION = "SENTINEL_SDKSESSION_k3"
SENTINELS = ("BHWSXHON_AGLPCN", "SENTINEL_")
#: Raw by decision (spec Stage 2 decisions 4-5): admin audit and identity/configuration tables, runtime hosts.
RAW_BY_DECISION = {"cc_audit_log", "cc_principals", "cc_workspace_members", "cc_workspace_tokens",
                   "cc_idp_user_attrs", "cc_sso_accounts", "cc_group_members", "cc_runtime_hosts"}


def test_catch_all_no_sentinel_survives_in_any_column(db):
    for ws, mode in (("ws_agg", "aggregate_only"), ("ws_pc", "pseudonymised_controlled")):
        _workspace(db.c, ws, mode)
        _write_all(db, ws, S_PRINCIPAL, S_DELEGATE, S_SESSION, S_CONV, S_USER, S_SDK_SESSION)
    cols = db.c.execute("""SELECT table_name, column_name FROM information_schema.columns
                           WHERE table_schema = 'public' AND data_type IN ('text', 'character varying', 'jsonb',
                                 'json', 'ARRAY', 'character')""").fetchall()
    assert len(cols) > 100  # the walk sees the whole schema
    found = []
    for table, col in cols:
        if table in RAW_BY_DECISION:
            continue
        for s in SENTINELS:
            n = db.c.execute(f'SELECT count(*) FROM "{table}" WHERE "{col}"::text LIKE %s', (f"%{s}%",)).fetchone()[0]
            if n:
                found.append((table, col, s, n))
    assert found == []


# --- the connectionless source -------------------------------------------------------------------------------------

def test_proxy_style_write_without_connection_uses_registered_source(db):
    """The proxy builds run records and telemetry rows without a connection: privacy_stage reads the registered
    polled source (as proxy/cc_proxy.py registers it over telemetry_rules.load_all)."""
    import psycopg
    _workspace(db.c, "ws_p", "pseudonymised_controlled")
    _workspace(db.c, "ws_std", "standard")

    def read_all():
        with psycopg.connect(db.dsn) as c:
            return telemetry_rules.load_all(c)
    ps.set_source(ps.polled_source(read_all))
    row = runs.run_delta(_trace("ws_p", str(uuid.uuid4())), [])
    assert HEX16.fullmatch(row["session_id"]) and SESSION not in json.dumps(row, default=str)
    assert runs.run_delta(_trace("ws_std", str(uuid.uuid4())), [])["session_id"] == SESSION
    pkt = TelemetryPacket(session_id=SDK_SESSION, user_id=SDK_USER)
    with workspace_scope("ws_p"):
        params = _private_ids(PostgresSink._packet_to_params(pkt))
    assert HEX16.fullmatch(params["user_id"]) and HEX16.fullmatch(params["session_id"])
    assert ps.status()["source_missing"] == 0


def test_proxy_registers_the_polled_source_and_primes_it_at_startup(proxy, monkeypatch):
    got, reads = [], []
    monkeypatch.setattr(proxy, "_privacy_profile_reader",
                        lambda: (lambda: reads.append(1) or {"w": prof("aggregate_only")}))
    monkeypatch.setattr(ps, "set_source", got.append)
    assert proxy._register_privacy_source() is True
    assert reads == [1]  # the first poll ran at registration, before any writer
    assert got[0]("w")["mode"] == "aggregate_only" and got[0]("other") is None


def test_proxy_without_database_is_standard_immediately(proxy, monkeypatch):
    import time as _t
    monkeypatch.setattr(proxy, "_privacy_profile_reader", lambda: None)
    assert proxy._register_privacy_source() is False
    t0 = _t.monotonic()
    assert ps.session(None, "ws_p", SESSION) == SESSION and _t.monotonic() - t0 < 0.5


def test_slow_first_poll_concurrent_writers_all_get_pseudonyms_within_the_bound():
    import threading
    import time as _t
    gate = threading.Event()

    def read_all():
        gate.wait(1.0)  # a slow first poll
        return {"ws_p": prof("pseudonymised_controlled")}
    ps.set_source(ps.polled_source(read_all, first_wait_s=6.0))
    out, took = [], []

    def writer(i):
        t0 = _t.monotonic()
        out.append(ps.session(None, "ws_p", f"{SESSION}-{i}"))
        took.append(_t.monotonic() - t0)
    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    _t.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert len(out) == 8 and all(HEX16.fullmatch(x) for x in out), out
    assert max(took) <= 6.0


def test_first_poll_failure_is_degraded_then_a_retry_within_2s_flips_to_the_real_modes():
    t, calls = [0.0], []

    def read_all():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
        return {"ws_p": prof("aggregate_only")}
    src = ps.polled_source(read_all, interval_s=15, clock=lambda: t[0])
    src.prime()
    ps.set_source(src)
    a = ps.session(None, "ws_std", SESSION)
    assert HEX16.fullmatch(a) and ps.of(None, "ws_std").degraded  # fail closed, even a Standard workspace
    assert ps.status()["profile_read_failures"] == 1 and ps.status()["source_unready"] >= 1
    assert "ws_std" not in ps._last_good  # the degraded value is never kept as good
    t[0] = 2.0  # the retry is due after ~2 s, not 15 s
    assert ps.session(None, "ws_std", SESSION) == SESSION  # Standard workspace raw again
    assert ps.of(None, "ws_p").mode == "aggregate_only" and len(calls) == 2


def test_first_poll_slower_than_the_bound_is_degraded_not_raw():
    import threading
    import time as _t
    gate = threading.Event()

    def read_all():
        gate.wait(5)
        return {}
    src = ps.polled_source(read_all, first_wait_s=0.5)
    ps.set_source(src)
    threading.Thread(target=src.prime, daemon=True).start()
    _t.sleep(0.05)
    out, took = [], []

    def writer(i):
        t0 = _t.monotonic()
        out.append(ps.session(None, "ws_std", f"{SESSION}-{i}"))
        took.append(_t.monotonic() - t0)
    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(5)
    gate.set()
    assert len(out) == 4 and all(HEX16.fullmatch(x) for x in out), out
    assert max(took) <= 1.5  # one shared deadline, not lock wait + event wait
    assert ps.status()["source_unready"] >= 1 and "ws_std" not in ps._last_good


def test_member_filter_fails_closed_when_the_pseudonym_cannot_be_made(db, monkeypatch):
    """No key: rows are stored with principal "" and a member's own query must return nothing (never another
    member's "" rows)."""
    from context_compiler import tool_access_store
    monkeypatch.setattr(ps, "_install_key", lambda: None)
    _workspace(db.c, "ws_p", "aggregate_only")
    _write_all(db, "ws_p", principal="someone-else@x.y", delegate="d2")
    assert db.c.execute("SELECT principal_id FROM cc_tool_access_decisions").fetchone()[0] == ""
    assert tool_access_store.workspace_access(db.c, "ws_p", principal_id=PRINCIPAL)["rows"] == []
    assert len(tool_access_store.workspace_access(db.c, "ws_p")["rows"]) == 1  # the unfiltered admin view


def test_polled_source_keeps_previous_snapshot_on_failure():
    t = [0.0]
    calls = []

    def read_all():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("db down")
        return {"w": prof("aggregate_only")}
    src = ps.polled_source(read_all, interval_s=10, clock=lambda: t[0])
    assert src("w")["mode"] == "aggregate_only"
    t[0] = 5
    src("w")
    assert len(calls) == 1  # within the interval: no read
    t[0] = 11
    assert src("w")["mode"] == "aggregate_only" and len(calls) == 2  # failed read keeps the snapshot
    assert ps.status()["profile_read_failures"] == 1
    assert src("other") is None


def test_no_source_and_no_connection_is_standard():
    row = runs.run_delta(_trace("ws_x", str(uuid.uuid4())), [])
    assert row["session_id"] == SESSION
    assert scale.stored_conversation("w", CONVERSATION, "k", shared=False) == CONVERSATION


def test_standard_namespace_row_and_proxy_step_carry_the_raw_token_id(db):
    _workspace(db.c, "ws_std", "standard")
    db.c.execute("UPDATE cc_workspaces SET runs_schema_id = 'ns_default' WHERE workspace_id = 'ws_std'")
    _write_all(db, "ws_std")
    assert [r[0] for r in db.c.execute("SELECT assigned_by FROM cc_run_namespaces").fetchall()] ==         ["token:0123456789abcdef"]
    d = db.c.execute("SELECT detail->>'credential_id' FROM cc_trace_steps WHERE component = 'attribution'").fetchone()[0]
    assert d == "0123456789abcdef"
    notes = []
    trace = SimpleNamespace(step=lambda comp, st, note, detail=None: notes.append(note))
    ident = {"workspace": "ws_std", "principal": PRINCIPAL, "chain": [PRINCIPAL], "credential_id": "0123456789abcdef",
             "unattributed": False}
    db.proxy.CCProxyHandler._identified(SimpleNamespace(), trace, ident, "token")
    assert notes[0] == f"token 0123456789abcdef: workspace ws_std, principal {PRINCIPAL}"


@pytest.mark.parametrize("ws_mode", ["standard", "record_nothing"])
def test_standard_tool_access_row_is_byte_identical_to_a_plain_insert(db, ws_mode):
    """M2: in Standard the S2 write path changes nothing: the stored row equals the row inserted with the same values
    without privacy_stage (principal and chain as given, JSON text identical)."""
    from context_compiler import tool_access_store
    _workspace(db.c, "ws_std", ws_mode)
    chain = [PRINCIPAL, DELEGATE]
    row = {"run_id": None, "workspace_id": "ws_std", "principal_id": PRINCIPAL, "chain": chain, "phase": "request",
           "tool": "Bash", "outcome": "withheld", "reason": "not_granted"}
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    tool_access_store.insert_decisions(db.c, [{**row, "request_id": a}])
    values = tool_access_store._decision_row({**row, "request_id": b})  # the pre-stage values, as written before S2
    cols = ", ".join(tool_access_store.DECISION_COLUMNS)
    db.c.execute(f"INSERT INTO cc_tool_access_decisions ({cols}) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, "
                 "%s, %s, %s)", values)
    sel = ("SELECT principal_id, chain::text, workspace_id, phase, tool, asset_id, outcome, reason, chain_failed, "
           "policy_version FROM cc_tool_access_decisions WHERE request_id = %s::uuid")
    assert db.c.execute(sel, (a,)).fetchone() == db.c.execute(sel, (b,)).fetchone()
    assert db.c.execute(sel, (a,)).fetchone()[0] == PRINCIPAL
