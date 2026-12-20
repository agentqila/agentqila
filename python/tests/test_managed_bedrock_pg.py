"""Managed Bedrock Agents routes (spec 2026-12-03, Track 5) on a scratch Postgres database, shared mode:
`POST /api/runtime/managed/bedrock/tool-check` (the Lambda asks "may this tool run?", the same tool decider as the proxy
and the SDK answers, a denied call is recorded with its key and reason code only) and `.../traces` (an `InvokeAgent`
trace the customer forwards becomes an observe-only run; a re-import writes nothing).

Needs CC_TEST_POSTGRES_DSN (skipped without it)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _embedded_pg import text_columns_containing  # noqa: E402
from context_compiler import tool_access_store  # noqa: E402
from test_runtime_api_pg import _events, _h, _sql, w  # noqa: E402,F401  (w: the shared-mode fixture)

FIX = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "fixtures" / "managed"
MARKER = "SECRET_MARKER_7f3a"
CHECK = "/api/runtime/managed/bedrock/tool-check"
TRACES = "/api/runtime/managed/bedrock/traces"
TOOL = "orders.cancel_order"  # the function fixture's key: <actionGroup>.<function>


def _event() -> dict:
    return json.loads((FIX / "bedrock_function_event.json").read_text())


def _check(w, event=None, who="sp", **kw):
    return w.c.post(CHECK, json=event or _event(), headers=_h(w, who=who, host=False), **kw)


def _register(w):
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        tool_access_store.register_tool(conn, "ns_default", "tool", TOOL, "", "setup")
        conn.commit()


def _trace_body(**extra) -> dict:
    doc = json.loads((FIX / "bedrock_trace_full.json").read_text())
    return {"session_id": "sess-0001", "agent_id": "AGENT12345", "agent_alias_id": "TSTALIASID", "trace": doc["trace"],
            **extra}


def _import(w, body=None, who="sp", gz=False, raw=None):
    data = raw if raw is not None else json.dumps(body or _trace_body()).encode()
    headers = {**_h(w, who=who, host=False), "Content-Type": "application/json"}
    if gz:
        data, headers["Content-Encoding"] = gzip.compress(data), "gzip"
    return w.c.post(TRACES, content=data, headers=headers)


# --- tool check ----------------------------------------------------------------------------------------------------------

def test_tool_check_allowed_for_listed_tool(w):
    r = _check(w)  # not registered anywhere: the workspace's unregistered policy (allow) applies
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["allowed"], out["tool"], out["text"], out["response"]) == (True, TOOL, None, None)
    assert _sql(w, "SELECT count(*) FROM cc_tool_access_decisions") == [(0,)]  # an allowed call is counted, not a row


def test_tool_check_denied_recorded_in_tool_access_decisions(w):
    _register(w)  # registered org-wide and not bound to workspace A: withheld
    r = _check(w)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["allowed"] is False and out["tool"] == TOOL and out["code"]
    assert out["response"]["response"]["functionResponse"]["responseState"] == "FAILURE"
    assert out["text"] == f"AgentQila refused this tool call ({out['code']})."
    rows = _sql(w, "SELECT workspace_id, tool, outcome, phase, reason FROM cc_tool_access_decisions")
    assert rows == [(w.a, TOOL, "refused", "execute", out["code"])]
    # no parameter, body, session attribute or input text anywhere
    assert text_columns_containing(w.dsn, MARKER) == []


def test_tool_check_counts_as_managed_decision(w):
    assert _check(w).status_code == 200
    _register(w)
    assert _check(w).status_code == 200
    minutes = {(t, o): n for t, o, n in _sql(w, "SELECT tool, outcome, count FROM cc_tool_access_minutes")}
    assert minutes == {(TOOL, "allowed"): 1, (TOOL, "refused"): 1}
    assert _events(w, "managed_tool_check") == 2


def test_tool_check_wrapped_event_with_agent_and_bad_input(w):
    r = _check(w, {"event": _event(), "agent": "order_agent"})
    assert r.status_code == 200 and r.json()["allowed"] in (True, False), r.text
    assert _sql(w, "SELECT workspace_id, agent, count FROM cc_managed_checks") == [(w.a, "order_agent", 1)]
    r = _check(w, {"event": _event(), "agent": "bad agent!"})
    assert (r.status_code, r.json()) == (400, {"error": "invalid_agent"})
    r = w.c.post(CHECK, content=b"[1]", headers=_h(w, host=False))
    assert (r.status_code, r.json()) == (400, {"error": "bad_event"})
    r = _check(w, {"actionGroup": "g"})
    assert (r.status_code, r.json()) == (400, {"error": "bad_event"})
    big = {**_event(), "pad": "x" * (256 * 1024 + 1)}
    r = _check(w, big)
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})


# --- trace import --------------------------------------------------------------------------------------------------------

def test_trace_import_creates_run_with_observe_only_label(w):
    r = _import(w)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["accepted"] > 0 and out["duplicates"] == 0 and out["refusals"] == []
    assert _sql(w, "SELECT count(*) FROM cc_runs") == [(1,)]
    assert _sql(w, "SELECT count(*) FROM cc_exec_events WHERE type = 'model_call'") == [(2,)]
    assert _sql(w, "SELECT count(*) FROM cc_exec_events WHERE type = 'tool'")[0][0] >= 1
    assert _sql(w, "SELECT count(*) FROM cc_trace_steps WHERE component = 'observe_only'") == [(1,)]
    assert _sql(w, "SELECT count(*) FROM cc_llm_usage") == [(2,)]
    assert float(_sql(w, "SELECT cost_usd FROM cc_runs")[0][0]) >= 0
    assert _import(w, gz=True).status_code == 200  # gzip accepted (a re-import)


def test_trace_reimport_noop(w):
    assert _import(w).status_code == 200
    before = (_sql(w, "SELECT count(*) FROM cc_exec_events"), _sql(w, "SELECT count(*) FROM cc_llm_usage"),
              _sql(w, "SELECT count(*) FROM cc_trace_steps"),
              _sql(w, "SELECT count(*), sum(micros) FROM cc_runtime_charges WHERE workspace_id = %s", (w.a,)))
    r = _import(w)
    assert r.status_code == 200 and r.json()["duplicates"] > 0, r.text
    after = (_sql(w, "SELECT count(*) FROM cc_exec_events"), _sql(w, "SELECT count(*) FROM cc_llm_usage"),
             _sql(w, "SELECT count(*) FROM cc_trace_steps"),
             _sql(w, "SELECT count(*), sum(micros) FROM cc_runtime_charges WHERE workspace_id = %s", (w.a,)))
    assert after == before


def test_trace_content_off_no_marker(w):
    assert _import(w).status_code == 200
    assert text_columns_containing(w.dsn, MARKER) == []
    assert _sql(w, "SELECT count(*) FROM cc_content") == [(0,)]


def test_trace_over_1mib_413(w):
    r = _import(w, raw=b"{" + b" " * (1024 * 1024 + 1))
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})
    pad = json.dumps({**_trace_body(), "pad": "x" * (1024 * 1024 + 1)}).encode()
    assert _import(w, raw=pad, gz=True).status_code == 413  # decoded size is the limit
    assert _sql(w, "SELECT count(*) FROM cc_runs") == [(0,)]


def test_trace_bad_body_is_a_fixed_code(w):
    r = _import(w, raw=b"not json")
    assert (r.status_code, r.json()) == (400, {"error": "bad_body"})
    r = _import(w, {"session_id": "s", "agent_id": "a"})
    assert (r.status_code, r.json()) == (400, {"error": "bad_body"})
    r = _import(w, {**_trace_body(), "session_id": "bad id!"})
    assert r.status_code == 400 and "bad id" not in r.text


def test_token_required(w):
    for path, body in ((CHECK, _event()), (TRACES, _trace_body())):
        r = w.c.post(path, json=body)
        assert (r.status_code, r.json()) == (401, {"error": "credential_required"}), path
    assert _sql(w, "SELECT count(*) FROM cc_runs") == [(0,)]
