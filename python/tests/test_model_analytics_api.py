"""Model analytics (Cost > By model): GET /api/models/summary and /api/models/{model}/series. Counts, costs and times only.
Route tests use a fake database; the SQL runs on a fresh scratch Postgres (CC_TEST_POSTGRES_DSN), never the user's."""
from __future__ import annotations

import json
import time
import uuid

import pytest

from _scratch_pg import requires_postgres

pytest.importorskip("fastapi")

from context_compiler.dashboard import model_analytics as ma  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from test_delegation_api import _at, _client, _db, _run, dsn  # noqa: E402,F401


# -- pure shaping ------------------------------------------------------------------------------------------------------

def test_provider_and_family_are_read_from_the_id_only():
    assert ma.provider_family("claude-opus-5-5") == ("Anthropic", "opus")
    assert ma.provider_family("us.anthropic.claude-sonnet-4-5-v1:0") == ("Anthropic", "sonnet")
    assert ma.provider_family("anthropic/claude-haiku-4-5") == ("Anthropic", "haiku")
    assert ma.provider_family("gpt-4o") == ("OpenAI", "gpt")
    assert ma.provider_family("o3-mini") == ("OpenAI", "o3")
    assert ma.provider_family("gemini-2.5-pro") == ("Google", "gemini")
    assert ma.provider_family("mystery-model") == ("", "")
    assert ma.provider_family("") == ("", "")


def test_model_pattern_and_bucket_bounds():
    for ok in ("claude-opus-5-5", "anthropic/claude-x:1@2+3", "a" * 128, "gpt-4o.mini"):
        assert ma.MODEL_PATTERN.fullmatch(ok), ok
    for bad in ("", "a" * 129, "a b", "a;b", "a'b", "a%b", "a\nb", "a\\b", "<x>"):
        assert not ma.MODEL_PATTERN.fullmatch(bad), bad
    for rid, (hours, _u) in ma.RANGES.items():
        assert len(ma.bucket_starts(rid, time.time())) <= ma.MAX_POINTS
        assert hours * 3600 // ma.BUCKET_S[rid] <= ma.MAX_POINTS
    assert ma.bucket_expr(3600).count("3600") == 2  # the width is an int, formatted from a whitelist


def test_build_summary_folds_models_beyond_the_top_into_other_and_leaves_gaps():
    rows = [{"model": f"m{i}", "calls": 100 - i} for i in range(8)]
    now = time.time()
    b0 = int(now // 3600) * 3600
    cells = {f"{b0}{ma.SEP}c{ma.SEP}": {"by_model": {"m0": {"cost_usd": 1.0, "requests": 2}, "m7": {"cost_usd": 0.5, "requests": 1}}}}
    s = ma.build_summary("24h", now, rows, cells, [(b0, "m0", 25, 10.0, 20.0), (b0, "m7", 30, 1.0, 2.0)], {})
    assert s["series"]["top"] == [f"m{i}" for i in range(ma.TOP_MODELS)]
    last = s["series"]["points"][-1]
    assert last["t"] == b0 * 1000 and last["spend"] == {"m0": 1.0, ma.OTHER: 0.5}
    assert last["p95_ms"] == {"m0": 20.0}  # a model outside the top has no latency line
    assert s["series"]["points"][0]["spend"] == {}  # a bucket with no calls has no values: a gap, never 0


# -- routes (fake database) -------------------------------------------------------------------------------------------

class FakeDB:
    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_models_summary(self, range_id, f=None):
        self.calls.append(("summary", range_id, f))
        return {"range": range_id, "models": [], "clients": (f or {}).get("clients")}

    def query_model_series(self, model, range_id, f=None):
        self.calls.append(("series", model, range_id, f))
        return {"model": model, "range": range_id, "clients": (f or {}).get("clients")}


def test_routes_validate_and_pass_the_filter(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    assert c.get("/api/models/summary").json()["range"] == "24h"
    assert c.get("/api/models/summary?range=30d&clients=codex").json()["clients"] == ["codex"]
    assert c.get("/api/models/summary?range=1y").status_code == 400
    assert c.get("/api/models/summary?clients=a%01b").status_code == 422
    assert c.get("/api/models/claude-opus-5-5/series?range=7d").json() == {"model": "claude-opus-5-5", "range": "7d", "clients": None}
    assert c.get("/api/models/anthropic/claude-x/series").json()["model"] == "anthropic/claude-x"  # an id with a slash
    assert c.get("/api/models/x/series?clients=codex,claude-code").json()["clients"] == ["codex", "claude-code"]
    assert c.get("/api/models/x/series?range=1y").status_code == 400
    assert c.get("/api/models/x/series?clients=a%01b").status_code == 422
    for bad in ("a%20b", "a;b", "a" * 129, "a%27b", "%3Cx%3E"):
        r = c.get(f"/api/models/{bad}/series")
        assert r.status_code == 422, (bad, r.status_code)
    n = len(db.calls)
    assert all(call[0] in ("summary", "series") for call in db.calls) and n >= 5  # a refused call never reached the database


def test_the_answer_is_cached_per_range_clients_and_model(monkeypatch):
    db = FakeDB()
    c = _client(monkeypatch, db)
    for _ in range(3):
        c.get("/api/models/summary?range=7d")
    assert len([x for x in db.calls if x[0] == "summary"]) == 1
    c.get("/api/models/summary?range=7d&clients=codex")
    c.get("/api/models/summary?range=24h")
    assert len([x for x in db.calls if x[0] == "summary"]) == 3
    for _ in range(2):
        c.get("/api/models/m1/series?range=7d")
    c.get("/api/models/m2/series?range=7d")
    assert len([x for x in db.calls if x[0] == "series"]) == 2


def test_a_cancelled_statement_answers_unavailable_with_a_reason_not_an_error():
    import psycopg

    class Boom:
        def connection(self):
            raise psycopg.errors.QueryCanceled("statement timeout")

    db = server._DashboardDB.__new__(server._DashboardDB)
    db._pool = Boom()
    db.query_llm_usage = lambda *a, **k: {"models": [], "totals": {}}
    d = db.query_models_summary("7d", None)
    assert d["available"] is False and d["timed_out"] is True and "10 s" in d["reason"]
    assert d["models"] == [] and d["range"] == "7d"
    d = db.query_model_series("m", "7d", None)
    assert d["available"] is False and d["timed_out"] is True and d["points"] == [] and d["model"] == "m"


# -- the SQL (scratch Postgres) ----------------------------------------------------------------------------------------

def _u(conn, rid, sec, model="claude-opus-5-5", inp=1000, out=100, cr=0, cw=0, completion="complete", latency=1000, request=None,
       split=(0, 0, 0)):
    request = request or str(uuid.uuid4())
    conn.execute("""INSERT INTO cc_llm_usage (created_at, model, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
                    request_id, run_id, latency_ms, completion, thinking_tokens, text_tokens, tool_tokens, output_split_basis)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (_at(sec), model, inp, cr, cw, out, request, rid, latency, completion, *split, "measured" if any(split) else ""))
    return request


def _world(conn):
    a = _run(conn, client="claude-code", start=0, end=900)
    b = _run(conn, client="codex", start=0, end=900)
    child = _run(conn, client="claude-code", parent=a, start=100, end=300, name="explore")
    conn.execute("UPDATE cc_runs SET agent_type = 'explore' WHERE run_id = %s", (child,))
    reqs = [_u(conn, a, 10, latency=1000, cr=9000, cw=1000, completion="complete", split=(50, 40, 10)),
            _u(conn, a, 20, latency=2000, cr=9000, completion="incomplete"),
            _u(conn, a, 30, latency=3000, cr=0, completion="failed"),
            _u(conn, b, 40, latency=4000, completion=None),
            _u(conn, child, 50, latency=500, completion="complete"),
            _u(conn, a, 60, model="mystery-model", latency=700)]
    _u(conn, b, 70, model="mystery-model", latency=900)
    _u(conn, b, 80, model="claude-opus-5-5", completion="blocked")  # blocked: not a failure, not "known"
    for i, tool in enumerate(("Bash", "Bash", "Read")):  # the call that proposed the tool is the usage row of prev_request_id
        conn.execute("INSERT INTO cc_tool_decisions (request_id, run_id, tool, outcome, prev_request_id) VALUES (%s, %s, %s, 'accepted', %s)",
                     (str(uuid.uuid4()), a, tool, reqs[i]))
    conn.execute("""INSERT INTO cc_trace_steps (request_id, seq, component, action, detail, run_id, created_at)
                    VALUES (%s, 1, 'forward', 'forwarded', %s::jsonb, %s, %s)""",
                 (reqs[0], json.dumps({"status": 200, "timing": {"upstream_ttfb_ms": 350.0}}), a, _at(10)))
    return a, b, child


def _read(dsn, fn, *a):
    db = _db(dsn)
    try:
        return getattr(db, fn)(*a)
    finally:
        db._pool.close()


@requires_postgres
def test_summary_rows_flags_and_reliability(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    d = _read(dsn, "query_models_summary", "7d", None)
    by = {m["model"]: m for m in d["models"]}
    assert set(by) == {"claude-opus-5-5", "mystery-model"} and d["available"] is True
    o, mys = by["claude-opus-5-5"], by["mystery-model"]
    assert o["calls"] == 6 and o["provider"] == "Anthropic" and o["family"] == "opus"
    # failure rate counts incomplete streams: 2 of the 4 calls that recorded an ending (the NULL and the blocked one are left out)
    assert o["completion_known"] == 4 and o["failed_calls"] == 2 and o["failure_rate"] == pytest.approx(2 / 4)
    assert o["runs"] == 3 and o["clients"] == 2 and o["client_names"] == ["claude-code", "codex"]
    assert o["price_state"] == "priced" and o["cost"] > 0 and o["price_in_table"] is True and o["context_window"] == 1_000_000
    assert o["thinking_share"] == pytest.approx(0.5) and o["tool_share"] == pytest.approx(0.1)
    assert o["ttft_p50_ms"] == 350.0 and o["ttft_samples"] == 1
    # below 20 samples a p95 is withheld, with the reason; the median and the average stay
    assert o["p95_ms"] is None and o["p95_note"] == "n < 20" and o["p50_ms"] is not None and o["avg_ms"] is not None
    assert o["cache_hit_rate"] > 0 and o["ttft_p95_ms"] is None and o["ttft_p50_ms"] == 350.0
    assert o["context_p95_tokens"] is None and o["context_p95_pct"] is None and o["context_note"] == "n < 20" and o["context_max_tokens"]
    assert o["tokens_per_s_basis"] in ("estimated", None) or o["tokens_per_s"] > 0
    # an unknown model: counted, flagged unpriced, never priced at a default; no window, no table price
    assert mys["calls"] == 2 and mys["price_state"] == "unpriced" and mys["price_in_table"] is False
    assert mys["context_window"] is None and mys["provider"] == ""
    assert mys["failure_rate"] == 0.0 or mys["failure_rate"] is None
    assert d["totals"]["unpriced_requests"] == 2
    # call shares add up; the series top lists the model with most calls first
    assert sum(m["call_share"] for m in d["models"]) == pytest.approx(1.0)
    assert d["series"]["top"][0] == "claude-opus-5-5" and len(d["series"]["points"]) <= ma.MAX_POINTS
    assert d["bucket_s"] == 10800
    # the same figures as the LLM spend panel's own model table
    base = _read(dsn, "query_llm_usage", 168)
    bm = {m["model"]: m for m in base["models"]}
    assert bm["claude-opus-5-5"]["cost"] == pytest.approx(o["cost"]) and bm["claude-opus-5-5"]["requests"] == o["calls"]
    # series spend adds up to the table's spend
    total = sum(p["spend"].get("claude-opus-5-5", 0) for p in d["series"]["points"])
    assert total == pytest.approx(o["cost"], abs=1e-4)


@requires_postgres
def test_summary_client_filter_and_no_content(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    d = _read(dsn, "query_models_summary", "7d", {"clients": ["codex"]})
    by = {m["model"]: m for m in d["models"]}
    assert by["claude-opus-5-5"]["calls"] == 2 and by["claude-opus-5-5"]["clients"] == 1 and by["mystery-model"]["calls"] == 1
    body = json.dumps(d)
    for banned in ("prompt", "content", "arguments", "message"):
        assert banned not in body.lower().replace("input_tokens", ""), banned
    assert _read(dsn, "query_models_summary", "24h", {"clients": ["nobody"]})["models"] == []


@requires_postgres
def test_series_of_one_model(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    d = _read(dsn, "query_model_series", "claude-opus-5-5", "7d", None)
    assert d["available"] is True and d["calls"] == 6 and d["model"] == "claude-opus-5-5" and d["cost"] > 0
    assert d["cost_per_call"] == pytest.approx(d["cost"] / 6)
    assert len(d["points"]) <= ma.MAX_POINTS and sum(p["calls"] for p in d["points"]) == 6
    assert any(p["cost"] is None for p in d["points"])  # buckets with no call are gaps
    assert sum(p["cost"] or 0 for p in d["points"]) == pytest.approx(d["cost"], abs=1e-4)
    clients = {r["key"]: r for r in d["by_client"]}
    assert clients["claude-code"]["calls"] == 4 and clients["codex"]["calls"] == 2
    assert clients["claude-code"]["label"]  # a display label (Rust client_rows)
    agents = {r["key"]: r["calls"] for r in d["by_agent_type"]}
    assert agents == {"": 5, "explore": 1} and {r["label"] for r in d["by_agent_type"]} == {"main agent", "explore"}
    assert sum(b["calls"] for b in d["latency_histogram"]) == 6 and d["latency_histogram"][-1]["to_ms"] is None
    ctx = d["context"]
    assert ctx["window"] == 1_000_000 and ctx["p95_tokens"] is None and ctx["p95_note"] == "n < 20" and ctx["max_tokens"] > 0
    assert all(p["p95_ms"] is None for p in d["points"]) and any(p["p50_ms"] for p in d["points"])
    assert d["tools"] == {"available": True, "rows": [{"tool": "Bash", "calls": 2}, {"tool": "Read", "calls": 1}]}
    # an unpriced model: spend is null-cost, calls are counted, no window
    m = _read(dsn, "query_model_series", "mystery-model", "7d", None)
    assert m["calls"] == 2 and m["unpriced_requests"] == 2 and m["cost_per_call"] is None and m["context"]["window"] is None and m["context"]["p95_pct"] is None and m["context"]["avg_tokens"] == 1000
    # an unknown model id: an empty answer, not an error
    z = _read(dsn, "query_model_series", "no-such-model", "7d", None)
    assert z["calls"] == 0 and z["context"] is None and all(p["calls"] == 0 for p in z["points"])
    # the client filter narrows every part
    c = _read(dsn, "query_model_series", "claude-opus-5-5", "7d", {"clients": ["codex"]})
    assert c["calls"] == 2 and [r["key"] for r in c["by_client"]] == ["codex"]
    assert c["tools"]["rows"] == []


@requires_postgres
def test_series_without_tool_decisions_table_says_so(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.execute("DROP TABLE cc_tool_decisions")
        conn.commit()
    d = _read(dsn, "query_model_series", "claude-opus-5-5", "7d", None)
    assert d["tools"]["available"] is False and "not recorded" in d["tools"]["reason"]


@requires_postgres
def test_the_statement_timeout_is_set_on_the_reads(dsn, monkeypatch):
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    seen = []
    orig = server._DashboardDB._timebox
    monkeypatch.setattr(server._DashboardDB, "_timebox", staticmethod(lambda conn: (seen.append(1), orig(conn))[1]))
    _read(dsn, "query_models_summary", "24h", None)
    _read(dsn, "query_model_series", "claude-opus-5-5", "24h", None)
    assert len(seen) >= 2


# -- shared mode: the workspace run set, exactly as /api/runs/running ---------------------------------------------------

from test_workspace_scope import _get, ws_world  # noqa: E402,F401


@requires_postgres
def test_shared_mode_counts_only_the_workspace_run_set(ws_world):  # noqa: F811
    import psycopg
    w = ws_world
    with psycopg.connect(w.dsn) as conn:
        for rid, n, model in ((w.fin[0], 3, "claude-opus-5-5"), (w.sup[0], 5, "claude-opus-5-5"), (w.sup[1], 2, "sup-only-model")):
            for i in range(n):
                _u(conn, rid, 10 + i, model=model)
        _u(conn, None, 99, model="claude-opus-5-5")  # no run: belongs to no workspace
        conn.commit()
    fin = _get(w, "fin", "/api/models/summary?range=7d", w.ws_fin)
    sup = _get(w, "sup", "/api/models/summary?range=7d", w.ws_sup)
    assert fin.status_code == 200 and sup.status_code == 200, (fin.text, sup.text)
    fm = {m["model"]: m for m in fin.json()["models"]}
    sm = {m["model"]: m for m in sup.json()["models"]}
    assert "sup-only-model" not in fm and "sup-only-model" in sm
    # the world's own usage rows (one per workspace, one unattributed) plus the rows above
    assert fm["claude-opus-5-5"]["calls"] == 3 and sm["claude-opus-5-5"]["calls"] == 5
    assert "sup-only-model" not in fin.text and fin.json()["totals"]["requests"] == fm["claude-opus-5-5"]["calls"] + sum(
        m["calls"] for k, m in fm.items() if k != "claude-opus-5-5")
    # the series route follows the same run set, and a non-member asking for another workspace gets nothing
    sf = _get(w, "fin", "/api/models/claude-opus-5-5/series?range=7d", w.ws_fin).json()
    ss = _get(w, "sup", "/api/models/claude-opus-5-5/series?range=7d", w.ws_sup).json()
    assert sf["calls"] == 3 and ss["calls"] == 5
    assert _get(w, "fin", "/api/models/sup-only-model/series?range=7d", w.ws_fin).json()["calls"] == 0
    other = _get(w, "sup", "/api/models/claude-opus-5-5/series?range=7d", w.ws_fin)
    assert other.status_code in (200, 403) and (other.status_code == 403 or other.json()["calls"] == 0)
    # cached per workspace: the two members never see each other's cached answer
    again = _get(w, "fin", "/api/models/summary?range=7d", w.ws_fin).json()
    assert again["totals"]["requests"] == fin.json()["totals"]["requests"] != sup.json()["totals"]["requests"]


@requires_postgres
def test_a_p95_appears_from_twenty_samples(dsn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        rid = _run(conn, client="claude-code", start=0, end=900)
        for i in range(25):
            _u(conn, rid, 10 + i, latency=1000 + 100 * i, inp=1000 + 1000 * i, request=None)
        conn.commit()
    o = _read(dsn, "query_models_summary", "7d", None)["models"][0]
    assert o["p95_ms"] == pytest.approx(1000 + 100 * 22.8, rel=0.02) and o["p95_note"] is None
    assert o["context_p95_tokens"] is not None and 0 < o["context_p95_pct"] < 1 and o["context_note"] is None
    d = _read(dsn, "query_model_series", "claude-opus-5-5", "7d", None)
    assert d["context"]["p95_note"] is None and 0 < d["context"]["p95_pct"] < 1
    assert any(p["p95_ms"] is not None for p in d["points"])  # a bucket with 20 or more calls has a p95


@requires_postgres
def test_summary_totals_equal_the_llm_spend_panel(dsn):
    """The spend engine runs once for the summary; its per-model and total figures are /api/llm-usage's, for a seeded window."""
    import psycopg
    with psycopg.connect(dsn) as conn:
        _world(conn)
        conn.commit()
    d = _read(dsn, "query_models_summary", "7d", None)
    base = _read(dsn, "query_llm_usage", 168)
    bm = {m["model"]: m for m in base["models"]}
    assert set(bm) == {m["model"] for m in d["models"]}
    for m in d["models"]:
        b = bm[m["model"]]
        assert m["calls"] == b["requests"] and m["cost"] == pytest.approx(b["cost"])
        assert m["cache_savings"] == pytest.approx(b["cache_savings"]) and m["cache_hit_rate"] == pytest.approx(b["cache_hit_rate"])
        assert m["unpriced_requests"] == b["unpriced_requests"] and m["cost_approximate"] == b["cost_approximate"]
        assert m["spend_share"] == pytest.approx(b["share"]) and m["avg_cost_per_call"] == pytest.approx(b["avg_cost_per_call"])
        assert m["input_tokens"] == b["input_tokens"] and m["output_tokens"] == b["output_tokens"]
    for k in ("requests", "cost", "cost_without_cache", "cache_savings", "cache_hit_rate", "unpriced_requests"):
        assert d["totals"][k] == pytest.approx(base["totals"][k]), k


def test_extras_keys_are_always_present_as_null():
    rows = ma.merge_extras([{"model": "x", "requests": 3, "cost": 1.0, "price_state": None}], [], [], lambda m: True, lambda m: None)
    for k in ("avg_ms", "failure_rate", "context_p95_pct", "context_p95_tokens", "thinking_share", "tool_share", "runs", "clients",
              "tokens_per_s", "ttft_p50_ms", "ttft_p95_ms", "p95_note", "context_window"):
        assert k in rows[0] and rows[0][k] is None, k
    assert rows[0]["client_names"] == [] and rows[0]["tokens_per_s_samples"] == 0


def test_only_ui_analytics_excluded_refuses_both_by_agent_and_by_model():
    """The capability gate is on the UI paths only; the APIs are not capability-gated."""
    from context_compiler import capabilities as cap
    cap.reset()
    a = cap.load('{"exclude": ["ui:analytics"]}', "org")
    assert a["ok"], a
    try:
        assert cap.ui_path_refusal(["cost", "models"]) is not None
        assert cap.ui_path_refusal(["cost", "agents"]) is not None
        assert cap.ui_path_refusal(["cost", "savings"]) is None
        assert cap.HUB_TABS["cost"]["models"] == cap.HUB_TABS["cost"]["agents"] == ("ui:analytics",)
    finally:
        cap.reset()
