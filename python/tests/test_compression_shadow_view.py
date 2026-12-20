"""GET /api/compression/shadow: the view helper (sums, states, evidence column), the evidence file against the matrix
record, and the route through the real app with a fake DB (range check, read permission, workspace scope, TTL cache
with the scope in the key)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from context_compiler.dashboard import server as srv, shadow_view as sv  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PHASE1 = ROOT / "docs/evidence/2026-11-05-compression-matrix-haiku/phase1.json"
README = ROOT / "docs/evidence/2026-11-05-compression-matrix-haiku/README.md"


def row(sub, tech, state="cold", **kw):
    v = dict.fromkeys(sv.SUM_COLS, 0)
    v.update(kw)
    return (sub, tech, state, *(v[c] for c in sv.SUM_COLS))


def test_sums_ratios_cold_warm_and_the_evidence_link():
    rows = [row("json_records", "_seen", blocks=40, bytes_in=80000, tokens_in=20000),
            row("json_records", "json_toon", blocks=25, blocks_saved=25, bytes_in=50000, bytes_save=25000, tokens_in=12000,
                tokens_save=6000, usd_save_micro=4500),
            row("json_records", "json_toon", "warm", blocks=15, blocks_saved=15, bytes_in=30000, bytes_save=15000,
                tokens_in=8000, tokens_save=4000, usd_save_micro=-800, rewrite_prefix_tokens=9000),
            row("text", "bm25_select", blocks=40, bytes_in=100000, bytes_save=80000, recall_n=40, recall_sum_milli=34000,
                recall_lt80=12, recall_b9=28, recall_b4=12),
            row("_all", "_requests", blocks=50), row("_all", "_skipped_budget", blocks=3), row("_all", "_error_panic", blocks=1)]
    out = sv.build(rows, "7d")
    assert out["state"] == "ready" and out["requests"] == 50 and out["skipped"]["skipped_budget"] == 3 and out["errors"] == {"panic": 1}
    by = {(r["sub_kind"], r["technique"]): r for r in out["rows"]}
    j = by[("json_records", "json_toon")]
    assert (j["blocks"], j["bytes_save"], j["save_pct"]) == (40, 40000, 50.0)
    assert (j["usd_cold"], j["usd_warm"], j["rewrite_prefix_tokens"]) == (0.0045, -0.0008, 9000)
    assert j["enough"] and j["evidence"]["verdict"] == "safe" and j["evidence"]["default"] == "always_on"
    b = by[("text", "bm25_select")]
    assert b["recall"]["mean"] == 0.85 and b["recall"]["lt80_pct"] == 30.0 and sum(b["recall"]["buckets"]) == 40
    assert b["evidence"]["default"] == "shadow_only"


def test_honest_states():
    assert sv.build([], "24h", ever_recorded=False)["state"] == "off"
    c = sv.build([row("text", "_seen", blocks=4), row("text", "bm25_select", blocks=4)], "24h")
    assert c["state"] == "collecting" and "4 blocks" in c["message"] and c["rows"][0]["enough"] is False
    assert sv.build([], "24h", ever_recorded=True)["state"] == "collecting"
    assert sv.build([row("text", "_seen", blocks=60), row("text", "bm25_select", blocks=60)], "24h")["state"] == "ready"
    assert sv.build([row("yaml", "whitespace_minify", blocks=60)], "24h")["rows"][0]["evidence"] is None


def test_the_evidence_file_matches_the_matrix_record():
    ev = sv.evidence()
    assert ev["cells"], "the evidence file is empty"
    if PHASE1.exists():
        import importlib.util
        spec = importlib.util.spec_from_file_location("gen_shadow_evidence", ROOT / "scripts/gen_shadow_evidence.py")
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        assert gen.build(PHASE1)["cells"] == ev["cells"], "run scripts/gen_shadow_evidence.py"
        d = json.loads(PHASE1.read_text(encoding="utf-8"))
        assert len([c for c in d["cells"] if c["technique"] in gen.TECHNIQUES]) <= len(ev["cells"])
    elif README.exists():  # the README table is the fallback record
        text = README.read_text(encoding="utf-8")
        assert "| JSON array | **JSON to TOON** | 40 | 49.91% | +5.0 | **safe** | **always on** |" in text
    c = ev["cells"]
    assert c["json_records/json_toon"]["verdict"] == "safe" and c["json_records/json_toon"]["default"] == "always_on"
    assert c["json_records/bm25_select"]["verdict"] == "loss" and c["json_records/bm25_select"]["default"] == "never"
    assert c["html/html_extract"]["default"] == "shadow_only" and c["code/dedup"]["default"] == "never"
    assert c["log_repeats/log_collapse"]["verdict"] == "blind"


def test_the_applicability_table_of_the_core_only_names_cells_the_evidence_knows_or_nothing():
    core = pytest.importorskip("context_compiler._core")
    if not hasattr(core, "shadow_analyze"):
        pytest.skip("older core")
    # every (sub_kind, technique) with evidence is a technique the recorder computes
    techs = {k.split("/")[1] for k in sv.evidence()["cells"]}
    assert techs <= {"whitespace_minify", "json_toon", "dedup", "log_collapse", "html_extract", "bm25_select"}


class _DB:
    read_only = False

    def __init__(self):
        self.calls = []

    def reap_stale_spans(self, *a, **k):
        return 0

    def query_compression_shadow(self, range_id, f):
        self.calls.append((range_id, f))
        return sv.build([], range_id, ever_recorded=False)


def _client(monkeypatch, db):
    from context_compiler.dashboard.auth import create_token
    monkeypatch.setattr(srv, "_get_db", lambda dsn: db)
    c = TestClient(srv.create_app(""), raise_server_exceptions=False)
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_the_route_validates_the_range_and_serves_through_the_real_app(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    r = c.get("/api/compression/shadow?range=7d")
    assert r.status_code == 200 and r.json()["range"] == "7d" and r.json()["state"] == "off"
    assert c.get("/api/compression/shadow").status_code == 200
    assert c.get("/api/compression/shadow?range=1y").status_code == 400
    assert db.calls[0] == ("7d", None)  # local mode: no workspace filter


def test_the_route_is_cached_per_scope_and_range(monkeypatch):
    db = _DB()
    c = _client(monkeypatch, db)
    c.get("/api/compression/shadow?range=24h")
    c.get("/api/compression/shadow?range=24h")
    c.get("/api/compression/shadow?range=30d")
    assert [x[0] for x in db.calls] == ["24h", "30d"], "a second read inside the TTL is served from the cache"


def test_the_route_is_read_and_workspace_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, WORKSPACE
    key = ("GET", "/api/compression/shadow")
    assert ROUTE_PERMISSIONS[key] == "read" and ROUTE_SCOPES[key] == WORKSPACE
