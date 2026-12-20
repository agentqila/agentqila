"""Span-step ingestion (Confident AI parity, Task 15): the Rust mapping through the binding, the writer with a fake
connection, and (Postgres, skipped without CC_TEST_POSTGRES_DSN) the route `POST /api/otlp/v1/steps`: auth, 415 for
protobuf, 413 over 1 MiB and over 512 spans, replay writes nothing twice, content never in a row."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from _scratch_pg import requires_postgres

from context_compiler import _core, span_ingest, trace

FIX = Path(__file__).parent / "fixtures" / "otel" / "genai_spans.json"
MARKER = "SECRET_MARKER_7f3a"


def test_core_maps_genai_fixture():
    out = span_ingest.map_body("w1", FIX.read_bytes(), False)
    rows = {r["decision"]: r for r in out["rows"]}
    assert rows["handle_order"]["component"] == "app"
    llm = rows["chat gpt-x"]
    assert (llm["component"], llm["tokens_before"], llm["tokens_after"]) == ("llm_ext", 120, 120)
    assert llm["detail"]["parent_span_id"] == "00f067aa0ba902b7"
    assert [r["seq"] for r in out["rows"]] == [1, 2]
    assert MARKER not in json.dumps(out)


def test_components_registered():
    assert "app" in trace.COMPONENT_IDS and "llm_ext" in trace.COMPONENT_IDS


def test_fixed_codes_and_caps():
    assert span_ingest.map_body("w", b"{nope " + MARKER.encode(), False) == {"error": "bad_json"}
    assert span_ingest.map_body("w", b"[]", False) == {"error": "bad_body"}
    assert span_ingest.map_body("w", b" " * (span_ingest.MAX_BODY + 1), False) == {"error": "too_large"}
    spans = [{"traceId": "a" * 32, "spanId": f"{i + 1:016x}", "name": "s"} for i in range(513)]
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}).encode()
    assert span_ingest.map_body("w", body, False) == {"error": "too_many_spans"}


class _Cur:
    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def executemany(self, sql, rows):
        self.sink.extend(rows)


class _Conn:
    def __init__(self, fresh):
        self.fresh, self.inserted = fresh, []

    def execute(self, sql, params):
        return type("R", (), {"fetchall": lambda s: self.fresh})()

    def cursor(self):
        return _Cur(self.inserted)


def test_write_steps_skips_claimed_spans_and_redacts():
    mapped = span_ingest.map_body("w1", FIX.read_bytes(), False)
    conn = _Conn([("0af7651916cd43dd8448eb211c80319c", "s:00f067aa0ba902b7")])
    assert span_ingest.write_steps(conn, "w1", mapped) == (1, 1)
    assert [r["component"] for r in conn.inserted] == ["app"]
    assert span_ingest.write_steps(_Conn([]), "w1", mapped) == (0, 2)


# --- the route (Postgres) ---------------------------------------------------------------------------------------------

from test_runtime_api_pg import _sql, w  # noqa: E402,F401  (w: the shared-mode fixture)


def _post(w, body, media="application/json", who="sp", gz=False):
    headers = {"Authorization": "Bearer " + w.toks[who]["token"], "Content-Type": media}
    if gz:
        body, headers["Content-Encoding"] = gzip.compress(body), "gzip"
    return w.c.post("/api/otlp/v1/steps", content=body, headers=headers)


@requires_postgres
def test_otlp_requires_auth(w):
    r = w.c.post("/api/otlp/v1/steps", content=FIX.read_bytes(), headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()) == (401, {"error": "credential_required"})
    assert _sql(w, "SELECT count(*) FROM cc_trace_steps WHERE component IN ('app', 'llm_ext')")[0][0] == 0


@requires_postgres
def test_otlp_rejects_protobuf_415(w):
    r = _post(w, b"\x0a\x00", media="application/x-protobuf")
    assert (r.status_code, r.json()) == (415, {"error": "unsupported_media"})


@requires_postgres
def test_otlp_body_over_1mib_413(w):
    r = _post(w, b"{}" + b" " * span_ingest.MAX_BODY)
    assert (r.status_code, r.json()) == (413, {"error": "too_large"})
    assert _post(w, b"{}" + b" " * span_ingest.MAX_BODY, gz=True).status_code == 413


@requires_postgres
def test_otlp_513_spans_413(w):
    spans = [{"traceId": "a" * 32, "spanId": f"{i + 1:016x}", "name": "s"} for i in range(513)]
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}).encode()
    r = _post(w, body)
    assert (r.status_code, r.json()) == (413, {"error": "too_many_spans"})


@requires_postgres
def test_otlp_writes_steps_once_without_content(w):
    r = _post(w, FIX.read_bytes())
    assert r.status_code == 200 and r.json() == {"accepted": 2, "rejected": 0, "duplicates": 0}, r.text
    again = _post(w, FIX.read_bytes())
    assert again.json() == {"accepted": 0, "rejected": 0, "duplicates": 2}
    rows = _sql(w, "SELECT component, tokens_before, detail::text FROM cc_trace_steps "
                   "WHERE component IN ('app', 'llm_ext') ORDER BY seq")
    assert [r[0] for r in rows] == ["app", "llm_ext"] and rows[1][1] == 120
    assert all(MARKER not in r[2] for r in rows)


def _spans_body(trace_id, spans):
    return json.dumps({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "svc"}}]},
                                          "scopeSpans": [{"spans": [
                                              {"traceId": trace_id, "spanId": sid, "name": name, "startTimeUnixNano": str(start),
                                               "endTimeUnixNano": str(start + 5), **({"parentSpanId": parent} if parent else {})}
                                              for sid, parent, name, start in spans]}]}]}).encode()


@requires_postgres
def test_a_trace_split_over_two_bodies_reads_in_start_order_child_before_parent(w):
    tid = "1af7651916cd43dd8448eb211c80319c"
    assert _post(w, _spans_body(tid, [("00000000000000a2", "00000000000000a1", "child", 2_000)])).json()["accepted"] == 1
    assert _post(w, _spans_body(tid, [("00000000000000a1", None, "parent", 1_000)])).json()["accepted"] == 1
    rid = _sql(w, "SELECT request_id::text FROM cc_trace_steps WHERE decision = 'child'")[0][0]
    by_seq = [r[0] for r in _sql(w, "SELECT decision FROM cc_trace_steps WHERE request_id = %s::uuid ORDER BY seq, id", (rid,))]
    assert by_seq == ["child", "parent"], "each body numbers its own spans from 1: seq alone is the export order"
    in_order = [r[0] for r in _sql(w, f"SELECT decision FROM cc_trace_steps WHERE request_id = %s::uuid ORDER BY {span_ingest.STEP_ORDER_SQL}", (rid,))]
    assert in_order == ["parent", "child"]


@requires_postgres
def test_an_rls_scoped_viewer_sees_no_span_sdk_steps_yet_and_an_unscoped_reader_sees_them(w):
    """Known gap (docs/span-sdk.md): the table's row policy maps a step through `cc_spans`, and an SDK step has no such
    row, so a workspace-scoped viewer fails safe with zero rows (not an error) while a local or unscoped reader sees them."""
    import psycopg
    from context_compiler import rls
    assert _post(w, FIX.read_bytes()).json()["accepted"] == 2
    with psycopg.connect(w.dsn, autocommit=True) as c:
        rls.ensure_schema(c)
        rls.ensure_roles(c)
    q = "SELECT count(*) FROM cc_trace_steps WHERE component IN ('app', 'llm_ext')"
    assert _sql(w, q)[0][0] == 2  # the unscoped (owner / local) reader
    with psycopg.connect(w.dsn) as c:
        c.execute("SELECT set_config('app.workspace_ids', %s, false)", (w.a,))
        c.execute(f"SET ROLE {rls.TENANT_ROLE}")
        try:
            assert c.execute(q).fetchone()[0] == 0  # the scoped viewer: zero rows, no error
        finally:
            c.rollback()
