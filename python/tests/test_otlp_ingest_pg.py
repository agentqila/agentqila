"""Observe-only ingest (spec 2026-12-03, Tracks 5 and 6) on a scratch Postgres database, shared mode: the span claim table
(`cc_otlp_spans_seen`, ids only, workspace scoped), the shared writer, and the OTLP/HTTP traces route (`POST /v1/traces`,
`POST /api/otlp/v1/traces`): JSON and protobuf give the same rows, a replay writes and charges nothing, content is off by
default and never in a table, limits and refusals are fixed codes.

Needs CC_TEST_POSTGRES_DSN (skipped without it)."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import _core, runtime_api  # noqa: E402
from test_runtime_api_pg import _h, _sql, w  # noqa: E402,F401  (w: the shared-mode fixture)

FIX = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "fixtures" / "managed"
MARKER = "SECRET_MARKER_7f3a"


def _fix(name: str) -> bytes:
    return (FIX / name).read_bytes()


def _caller(w, who="sp", ws=None):
    ws = ws or w.a
    org = _sql(w, "SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,))[0][0]
    name = _sql(w, "SELECT name FROM cc_workspaces WHERE workspace_id = %s", (ws,))[0][0]
    return runtime_api.Caller(w.sp, w.toks[who]["token_id"], ws, org, name)


def _mapped(ws, name="otlp_genai.json", media="application/json"):
    out = json.loads(_core.embed_otlp_map(ws, _fix(name), media, False))
    assert "error" not in out, out
    return out


def _conn(w):
    import psycopg
    return psycopg.connect(w.dsn)


# --- the claim table -------------------------------------------------------------------------------------------------

def test_claim_spans_second_time_returns_empty(w):
    keys = [("a" * 32, "b" * 16), ("a" * 32, "c" * 16)]
    with _conn(w) as conn:
        assert runtime_api._claim_spans(conn, w.a, keys) == set(keys)
        conn.commit()
        assert runtime_api._claim_spans(conn, w.a, keys) == set()
        # a partly new batch claims only the new pair; a repeated pair inside one call counts once
        more = keys + [("a" * 32, "d" * 16), ("a" * 32, "d" * 16)]
        assert runtime_api._claim_spans(conn, w.a, more) == {("a" * 32, "d" * 16)}
        conn.commit()
    assert _sql(w, "SELECT count(*) FROM cc_otlp_spans_seen WHERE workspace_id = %s", (w.a,)) == [(3,)]


def test_spans_seen_is_workspace_scoped(w):
    keys = [("e" * 32, "f" * 16)]
    with _conn(w) as conn:
        assert runtime_api._claim_spans(conn, w.a, keys) == set(keys)
        assert runtime_api._claim_spans(conn, w.b, keys) == set(keys)  # the same ids in another workspace are new
        conn.commit()
    rows = _sql(w, "SELECT workspace_id FROM cc_otlp_spans_seen ORDER BY workspace_id")
    assert rows == sorted([(w.a,), (w.b,)])


def test_writer_skips_unclaimed_records(w):
    mapped = _mapped(w.a)
    keys = [tuple(k) for k in mapped["span_keys"]]
    usage = [r for r in mapped["batch"] if r["kind"] == "usage"]
    assert len(usage) == 2
    caller = _caller(w)
    with _conn(w) as conn:
        # only the first chat span (span index 1) is claimed: the second chat's usage is skipped, run-level rows are kept
        first_chat = keys[1]
        out = runtime_api._write_observe_batch(conn, w.a, mapped, {first_chat}, caller=caller)
        conn.commit()
    assert out["skipped"] > 0 and out["accepted"] > 0
    assert _sql(w, "SELECT count(*) FROM cc_llm_usage") == [(1,)]
    assert _sql(w, "SELECT count(*) FROM cc_runs") == [(1,)]
    # a replay with nothing claimed writes no new usage and nothing is charged twice
    before = _sql(w, "SELECT count(*), COALESCE(sum(micros), 0) FROM cc_runtime_charges WHERE workspace_id = %s", (w.a,))
    with _conn(w) as conn:
        out = runtime_api._write_observe_batch(conn, w.a, mapped, set(), caller=caller)
        conn.commit()
    assert out["skipped"] == sum(1 for s in mapped["record_span"] if s is not None)
    assert _sql(w, "SELECT count(*), COALESCE(sum(micros), 0) FROM cc_runtime_charges WHERE workspace_id = %s",
                (w.a,)) == before


def test_writer_refuses_another_workspaces_caller(w):
    mapped = _mapped(w.a)
    with _conn(w) as conn, pytest.raises(runtime_api.Refused):
        runtime_api._write_observe_batch(conn, w.b, mapped, set(), caller=_caller(w))


# --- the OTLP/HTTP route -----------------------------------------------------------------------------------------------

from _embedded_pg import text_columns_containing  # noqa: E402


def _post(w, body, media="application/json", who="sp", path="/v1/traces", gz=False, **extra):
    headers = {"Authorization": "Bearer " + w.toks[who]["token"], "Content-Type": media, **extra}
    if gz:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    return w.c.post(path, content=body, headers=headers)


def _rows(w):
    """What an ingest wrote, content free: counts and the usage / exec facts."""
    return {
        "runs": _sql(w, "SELECT count(*) FROM cc_runs")[0][0],
        "usage": _sql(w, "SELECT model, input_tokens, output_tokens FROM cc_llm_usage ORDER BY input_tokens"),
        "exec": _sql(w, "SELECT type, label FROM cc_exec_events ORDER BY type, label"),
        "steps": _sql(w, "SELECT component, action FROM cc_trace_steps ORDER BY component, action"),
    }


#: What the fixture's spans become (tokens of the two chat spans, the tool and the agent): the same from both encodings.
EXPECT_TOKENS = [(900, 60), (1100, 140)]
EXPECT_EXEC = [("agent", "support"), ("model_call", "claude-3-5-sonnet"), ("model_call", "claude-3-5-sonnet-20241022"),
               ("tool", "lookup_order")]


def _check_fixture_rows(w):
    rows = _rows(w)
    assert rows["runs"] == 1
    assert [u[1:] for u in rows["usage"]] == EXPECT_TOKENS
    assert rows["exec"] == EXPECT_EXEC
    assert ("observe_only", "imported") in rows["steps"]
    # cost is the server's price for the tokens, never the span's own cost attribute (99.5 in the fixture)
    cost = _sql(w, "SELECT cost_usd FROM cc_runs")[0][0]
    assert 0 < float(cost) < 50
    assert _sql(w, "SELECT count(*) FROM cc_run_workspaces WHERE workspace_id = %s", (w.a,)) == [(1,)]


def test_otlp_json_ingest_creates_run_usage_tool(w):
    r = _post(w, _fix("otlp_genai.json"))
    assert (r.status_code, r.json()) == (200, {"partialSuccess": {}}), r.text
    _check_fixture_rows(w)


def test_otlp_protobuf_same_rows_as_json(w):
    r = _post(w, _fix("otlp_genai.pb"), "application/x-protobuf")
    assert r.status_code == 200, r.text
    _check_fixture_rows(w)


def test_replay_is_noop_and_not_charged_twice(w):
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    charged = _sql(w, "SELECT count(*), sum(micros) FROM cc_runtime_charges WHERE workspace_id = %s", (w.a,))
    before = _rows(w)
    r = _post(w, _fix("otlp_genai.pb"), "application/x-protobuf")  # the same spans in the other encoding: a replay too
    assert r.status_code == 200, r.text
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    assert _rows(w) == before
    assert _sql(w, "SELECT count(*), sum(micros) FROM cc_runtime_charges WHERE workspace_id = %s", (w.a,)) == charged
    assert charged[0][0] == 2 and charged[0][1] > 0


def test_no_token_401_fixed_code(w):
    r = w.c.post("/v1/traces", content=_fix("otlp_genai.json"), headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (401, {"error": "credential_required"})
    r = w.c.post("/api/otlp/v1/traces", content=b"{}", headers={"Content-Type": "application/json",
                                                              "Authorization": "Bearer ccwt_" + "0" * 16 + "_" + "x" * 40})
    assert (r.status_code, r.json()) == (401, {"error": "invalid_credential"})
    assert _rows(w)["runs"] == 0


def test_other_workspace_header_ignored(w):
    r = _post(w, _fix("otlp_genai.json"), **{"X-CC-Workspace": w.b})
    assert r.status_code == 200, r.text
    assert _sql(w, "SELECT workspace_id FROM cc_run_workspaces") == [(w.a,)]
    assert _sql(w, "SELECT workspace_id FROM cc_otlp_spans_seen GROUP BY workspace_id") == [(w.a,)]
    # a workspace named in the query that is not the credential's is refused, as on every runtime route
    r = _post(w, _fix("otlp_genai.json"), path=f"/v1/traces?workspace={w.b}")
    assert (r.status_code, r.json()) == (403, {"error": "workspace_not_permitted"})


def test_gzip_accepted(w):
    r = _post(w, _fix("otlp_genai.json"), gz=True)
    assert r.status_code == 200, r.text
    assert _rows(w)["runs"] == 1
    r = w.c.post("/v1/traces", content=b"not gzip", headers={"Authorization": "Bearer " + w.toks["sp"]["token"],
                                                           "Content-Type": "application/json",
                                                           "Content-Encoding": "gzip"})
    assert (r.status_code, r.json()) == (400, {"error": "bad_body"})
    r = w.c.post("/v1/traces", content=b"{}", headers={"Authorization": "Bearer " + w.toks["sp"]["token"],
                                                      "Content-Type": "application/json", "Content-Encoding": "br"})
    assert (r.status_code, r.json()) == (415, {"error": "unsupported_encoding"})


def test_over_4mib_decoded_413(w):
    pad = " " * (4 * 1024 * 1024 + 1)
    assert _post(w, b"{}" + pad.encode(), gz=True).json() == {"error": "too_large"}  # small encoded, large decoded
    r = _post(w, b"{}" + pad.encode())
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})
    assert _post(w, b"{}" + pad.encode(), gz=True).status_code == 413
    assert _rows(w)["runs"] == 0


def test_too_many_spans_partial_success_rejected(w):
    """Deviation from spec ruling 11 (decisions note 2026-12-03): a body past 10,000 spans is refused whole with the
    fixed code `too_many_spans` (400), nothing written."""
    span = {"traceId": "a" * 32, "spanId": "b" * 16, "name": "n", "attributes": []}
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span] * 10_001}]}]}).encode()
    r = _post(w, body)
    assert (r.status_code, r.json()) == (400, {"error": "too_many_spans"})
    assert _rows(w)["runs"] == 0 and _sql(w, "SELECT count(*) FROM cc_otlp_spans_seen") == [(0,)]


def test_bad_media_and_bad_ids_are_fixed_codes(w):
    r = _post(w, b"x", "text/plain")
    assert (r.status_code, r.json()) == (415, {"error": "unsupported_media"})
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [{"traceId": "zz", "spanId": "00"}]}]}]}).encode()
    r = _post(w, body)
    assert (r.status_code, r.json()) == (400, {"error": "bad_trace_id"})
    r = _post(w, b"{not json")
    assert (r.status_code, r.json()) == (400, {"error": "bad_json"})
    assert "not json" not in r.text


def test_rate_limit_429_retry_after(w):
    w.app.state.runtime_limiter.limits["otlp"] = 2
    w.app.state.runtime_limiter._clock = lambda: 1_000_000.0  # one fixed window: slow requests cannot cross a minute edge
    codes = [_post(w, b'{"resourceSpans": []}').status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = _post(w, b'{"resourceSpans": []}')
    assert r.json() == {"error": "rate_limited"} and 1 <= int(r.headers["Retry-After"]) <= 60
    assert _post(w, b'{"resourceSpans": []}', who="alice").status_code == 200  # per credential


def test_content_off_no_marker_in_any_table(w):
    for media, name in (("application/json", "otlp_genai.json"), ("application/x-protobuf", "otlp_genai.pb")):
        assert _post(w, _fix(name), media).status_code == 200
    assert text_columns_containing(w.dsn, MARKER) == []
    assert _sql(w, "SELECT count(*) FROM cc_content") == [(0,)]
    assert _sql(w, "SELECT count(*) FROM cc_embedded_content") == [(0,)]


def test_content_on_marker_redacted_in_cc_content_only(w, monkeypatch):
    import psycopg
    from context_compiler import privacy_mode as pm, protection_settings as ps
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")  # the install floor: the control plane's own env
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ab" * 32)
    with psycopg.connect(w.dsn) as conn:
        pm.ensure_schema(conn)
        ps.save(conn, w.a, {"privacy_mode": None, "content_storage": "on", "debug_logs": None}, "test")
        conn.commit()
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    hits = {t for t, _ in text_columns_containing(w.dsn, MARKER)}
    assert hits and hits <= {"cc_content"}, hits


def test_response_is_otlp_shape_json_and_protobuf(w):
    r = _post(w, _fix("otlp_genai.json"))
    assert r.json() == {"partialSuccess": {}} and r.headers["content-type"].startswith("application/json")
    r = _post(w, _fix("otlp_genai.pb"), "application/x-protobuf")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-protobuf") and r.content == b""
    # a partial success: ExportTraceServiceResponse{partial_success{rejected_spans: 2, error_message}}
    msg = b"invalid_field"
    inner = b"\x08\x02\x12" + bytes([len(msg)]) + msg
    assert runtime_api._otlp_response("application/x-protobuf", 2, "invalid_field").body == b"\x0a" + bytes([len(inner)]) + inner
    assert json.loads(runtime_api._otlp_response("application/json", 2, "invalid_field").body) == {
        "partialSuccess": {"rejectedSpans": 2, "errorMessage": "invalid_field"}}


def test_local_mode_route_live_but_token_required(monkeypatch):
    from _dash import remote_client
    from _scratch_pg import scratch_dsn
    from context_compiler.dashboard import server
    from test_runtime_api_pg import _env, _schema
    _env(monkeypatch, runtime_api.new_seed())
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    with scratch_dsn("cc_otlp_local") as dsn:
        _schema(dsn)
        c = remote_client(server.create_app(dsn))
        for path in ("/v1/traces", "/api/otlp/v1/traces"):
            r = c.post(path, content=b'{"resourceSpans": []}', headers={"Content-Type": "application/json"})
            assert (r.status_code, r.json()) == (401, {"error": "credential_required"}), path  # live, not a 404
        # the Bedrock routes keep the shared-mode rule
        r = c.post("/api/runtime/managed/bedrock/traces", content=b"{}")
        assert (r.status_code, r.json()) == (404, {"error": "runtime_shared_only"})


def test_v1_traces_alias(w):
    r = _post(w, _fix("otlp_genai.json"), path="/api/otlp/v1/traces")
    assert r.status_code == 200, r.text
    assert _rows(w)["runs"] == 1
    r = _post(w, _fix("otlp_genai.json"), path="/v1/traces")  # the same spans through the other path: a replay
    assert r.status_code == 200 and _rows(w)["runs"] == 1
    assert len(_rows(w)["usage"]) == 2


def test_unknown_agent_becomes_a_pending_proposal_never_registered(w):
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    rows = _sql(w, "SELECT agent, state FROM cc_agent_proposals WHERE workspace_id = %s", (w.a,))
    assert rows in ([("support", "pending")], [])  # [] only when the credential has no registered application


def test_concurrent_first_imports_write_the_source_step_once(w):
    """Two imports of one run with non-overlapping spans, in two connections at once: the run's observe_only step is
    written once (the claim row decides in the unique index)."""
    import threading
    mapped = _mapped(w.a)
    keys = [tuple(k) for k in mapped["span_keys"]]
    caller = _caller(w)
    barrier, errors = threading.Barrier(2), []

    def one(claimed):
        try:
            with _conn(w) as conn:
                barrier.wait(timeout=20)
                runtime_api._write_observe_batch(conn, w.a, mapped, claimed, caller=caller)
                conn.commit()
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=one, args=({keys[1]},)), threading.Thread(target=one, args=({keys[4]},))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    assert _sql(w, "SELECT count(*) FROM cc_trace_steps WHERE component = 'observe_only'") == [(1,)]
    assert _sql(w, "SELECT count(*) FROM cc_llm_usage") == [(2,)]


def test_refusals_are_counted_with_the_observe_prefix(w):
    import copy
    mapped = copy.deepcopy(_mapped(w.a))
    for r in mapped["batch"]:
        if r["kind"] == "usage":
            r["input_tokens"] = 2**31  # over the INT4 column: the writer refuses it
    keys = {tuple(k) for k in mapped["span_keys"]}
    with _conn(w) as conn:
        out = runtime_api._write_observe_batch(conn, w.a, mapped, keys, caller=_caller(w))
        conn.commit()
    assert out["refusals"], out
    from context_compiler import identity
    identity.close_auth_events()
    codes = {c for (c,) in _sql(w, "SELECT outcome FROM cc_auth_events")}
    assert codes and all(c.startswith("observe_") for c in codes), codes
    assert not ({r["code"] for r in out["refusals"]} & codes)


def test_runs_say_observe_only_from_the_source_step(w):
    """`observe_only` on the run list and the run detail comes from the observe_only source step, not from the client label
    (an application profile replaces it)."""
    from context_compiler.dashboard.server import _DashboardDB
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    run = _sql(w, "SELECT run_id::text FROM cc_runs")[0][0]
    _sql(w, "UPDATE cc_runs SET client = 'claude_code'")
    db = _DashboardDB(w.dsn, read_only=True)
    try:
        assert db.observed_runs([run, "00000000-0000-4000-8000-000000000000"]) == {run}
        assert db.observed_runs([]) == set()
    finally:
        db._pool.close()


def _own_application(w):
    import psycopg
    from context_compiler import application_store
    with psycopg.connect(w.dsn) as conn:
        app = application_store.create(conn, w.a, {"name": "Observed", "client_profile": "codex", "agents": {"known": {}}},
                                       "setup")
        conn.execute("UPDATE cc_applications SET principal_id = %s WHERE application_id = %s", (w.sp, app["application_id"]))
        conn.commit()
    return app


def test_agent_proposal_is_pending_once_and_a_replay_does_not_count(w):
    _own_application(w)
    assert _post(w, _fix("otlp_genai.json")).status_code == 200
    assert _sql(w, "SELECT agent, state, seen_count FROM cc_agent_proposals") == [("support", "pending", 1)]
    assert _post(w, _fix("otlp_genai.json")).status_code == 200  # a retry of the same spans
    assert _sql(w, "SELECT agent, state, seen_count FROM cc_agent_proposals") == [("support", "pending", 1)]
    from context_compiler import application_store
    import psycopg
    with psycopg.connect(w.dsn) as conn:
        assert "support" not in application_store.resolve(conn, w.a, w.sp)["agents"]


def test_a_label_that_is_not_an_agent_name_is_never_stored(w):
    _own_application(w)
    caller = _caller(w)
    with _conn(w) as conn:
        runtime_api._propose_agents(conn, caller, ["bad label!", "x" * 200, "ok_name"], "otlp")
        conn.commit()
    assert _sql(w, "SELECT agent FROM cc_agent_proposals") == [("ok_name",)]
