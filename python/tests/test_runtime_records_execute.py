"""Tool decisions taken when a framework runs a tool (C3 R5 FM5, FM31) on a scratch Postgres database, shared mode:
the embedded runtime's `tool_execute` over a bundle the control plane signed gives one content-free `tool_decision`
record (`direction: "execute"`); uploaded, a withheld one is stored in cc_tool_access_decisions with phase `execute`
and every outcome is counted per minute. The phase CHECK migration is idempotent (run twice) and widens an older
install's CHECK in place."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import embedded_core, tool_access_store  # noqa: E402
from test_runtime_api_pg import _keys, _policy, _sql, _upload, w  # noqa: E402,F401  (w: the shared-mode fixture)

CONFIG = {"vault_key": "07" * 32}
RUN = "fw_" + "ab" * 16


def _runtime(w):
    r = _policy(w)
    assert r.status_code == 200, r.text
    k = _keys(w)
    rt, answer = embedded_core.open_runtime(r.json()["bundle"], [{"kid": x["kid"], "public": x["public"]}
                                                                 for x in k["keys"]], k["iss"],
                                            [w.toks["sp"]["token_id"]], CONFIG)
    assert rt is not None, answer
    return rt


def test_execute_records_are_stored_with_phase_execute_and_counted(w):
    rt = _runtime(w)
    now = 1_793_000_000.0
    denied = rt.tool_execute("x1", now, "ZZ_OTHER_tool", run_id=RUN)
    free = rt.tool_execute("x2", now, "free_tool", run_id=RUN)
    bad = rt.tool_execute("x3", now, "rm -rf SECRET_ARG", run_id=RUN)
    assert (denied["outcome"], free["outcome"], bad["outcome"], bad["reason"]) == (
        "withheld", "allowed", "withheld", "invalid_tool")
    batch = denied["records"] + free["records"] + bad["records"]
    assert all(r["direction"] == "execute" and r["run_id"] == RUN for r in batch)
    assert "SECRET_ARG" not in json.dumps(batch)
    r = _upload(w, batch)
    assert r.status_code == 200 and r.json()["accepted"] == 3, r.text
    rows = _sql(w, "SELECT tool, outcome, phase, reason, workspace_id FROM cc_tool_access_decisions ORDER BY tool")
    assert rows == [("-", "withheld", "execute", "invalid_tool", w.a),
                    ("ZZ_OTHER_tool", "withheld", "execute", denied["reason"], w.a)]
    minutes = {(t, o): n for t, o, n in _sql(w, "SELECT tool, outcome, count FROM cc_tool_access_minutes")}
    assert minutes == {("ZZ_OTHER_tool", "withheld"): 1, ("free_tool", "allowed"): 1, ("-", "withheld"): 1}
    assert "SECRET_ARG" not in json.dumps(_sql(w, "SELECT * FROM cc_tool_access_decisions"), default=str)


def test_a_direction_outside_the_allow_list_is_refused(w):
    rec = {"kind": "tool_decision", "request_id": "r1", "ts": 1_793_000_000_000, "key": "search",
           "outcome": "allowed", "reason": "grant", "direction": "invoke"}
    r = _upload(w, [rec])
    assert r.status_code == 200 and r.json()["accepted"] == 0, r.text
    assert _sql(w, "SELECT count(*) FROM cc_tool_access_minutes") == [(0,)]


def _phase_check(w):
    (d,) = _sql(w, """SELECT pg_get_constraintdef(oid) FROM pg_constraint
                      WHERE conname = 'cc_tool_access_decisions_phase_check'""")[0]
    return d


def test_the_phase_check_migration_is_idempotent_and_widens_an_older_install(w):
    import psycopg
    assert "execute" in tool_access_store.PHASES
    assert "SET LOCAL lock_timeout = '5s'" in store.PHASE_MIGRATION_SQL
    # an install from before R5: the CHECK of R3 (no execute)
    _sql(w, """ALTER TABLE cc_tool_access_decisions DROP CONSTRAINT cc_tool_access_decisions_phase_check;
               ALTER TABLE cc_tool_access_decisions ADD CONSTRAINT cc_tool_access_decisions_phase_check
                   CHECK (phase IN ('request', 'reply', 'mcp_list', 'mcp_call'))""")
    assert "'execute'" not in _phase_check(w)
    for _ in range(2):
        with psycopg.connect(w.dsn) as conn:
            conn.execute(store.PHASE_MIGRATION_SQL)
            conn.commit()
    d = _phase_check(w)
    assert all(f"'{p}'" in d for p in ("request", "reply", "mcp_list", "mcp_call", "execute")), d
    with psycopg.connect(w.dsn) as conn:
        rid = "22222222-2222-2222-2222-222222222222"
        row = {"request_id": rid, "workspace_id": w.a, "phase": "execute", "tool": "deploy", "outcome": "withheld",
               "reason": "no_grant"}
        assert tool_access_store.insert_decisions(conn, [row]) == 1
        conn.commit()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("""INSERT INTO cc_tool_access_decisions (request_id, workspace_id, phase, tool, outcome,
                            reason, chain, policy_version) VALUES (%s, %s, 'invoke', 't', 'withheld', 'x', '[]', 0)""",
                         ("33333333-3333-3333-3333-333333333333", w.a))
