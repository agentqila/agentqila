"""Invoice reconciliation on a scratch PostgreSQL (never ccdb): importing an export (file only), the per-day and per-model
comparison with the recorded provider-reported usage and the Rust-decided statuses, the administrator gate, the audit row,
the tenancy classification and the CLI. No network: the file is the request body."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import _h, w  # noqa: F401 - `w` is the fixture

from context_compiler import cli, reconcile, rls

pytestmark = requires_postgres
SONNET = "claude-sonnet-4-5-20250929"
HAIKU = "claude-haiku-4-5"


def _seed(w, day, model, inp, out):
    ts = datetime.fromisoformat(f"{day}T12:00:00+00:00").astimezone(timezone.utc)
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_llm_usage (created_at, model, input_tokens, output_tokens) VALUES (%s,%s,%s,%s)", (ts, model, inp, out))
        conn.commit()


def _export(rows):
    return json.dumps({"data": [{"starting_at": f"{d}T00:00:00Z", "results": [
        {"model": m, "uncached_input_tokens": i, "cache_read_input_tokens": 0, "output_tokens": o}]} for d, m, i, o in rows]})


def _import(w, text, who="admin", provider="anthropic", name="usage.json"):
    return w.c.post("/api/account/reconcile/imports", headers=_h(w, who), json={"provider": provider, "filename": name, "text": text})


@pytest.fixture
def seeded(w):
    # recorded: 03-01 sonnet exact, 03-01 haiku 3% off, 03-02 sonnet 40% off, 03-01 gpt (another provider's model)
    _seed(w, "2026-03-01", SONNET, 1000, 500)
    _seed(w, "2026-03-01", HAIKU, 515, 515)
    _seed(w, "2026-03-02", SONNET, 600, 0)
    _seed(w, "2026-03-01", "gpt-5", 77, 7)
    return w


def test_import_then_report_decides_a_status_per_day_and_model(seeded):
    w = seeded
    r = _import(w, _export([("2026-03-01", SONNET, 1000, 500), ("2026-03-01", HAIKU, 500, 500), ("2026-03-02", SONNET, 1000, 0)]))
    assert r.status_code == 200, r.text
    imp = r.json()
    assert imp["rows"] == 3 and imp["period_start"] == "2026-03-01" and imp["period_end"] == "2026-03-02"
    rep = w.c.get(f"/api/account/reconcile/imports/{imp['import_id']}", headers=_h(w, "admin"))
    assert rep.status_code == 200, rep.text
    body = rep.json()
    by = {(x["day"], x["model"]): x for x in body["rows"]}
    assert by[("2026-03-01", SONNET)]["status"] == "ok" and by[("2026-03-01", SONNET)]["diff_tokens"] == 0
    assert by[("2026-03-01", HAIKU)]["status"] == "review"  # 1030 vs 1000: 3%
    assert by[("2026-03-02", SONNET)]["status"] == "mismatch"  # 600 vs 1000: 40%
    assert body["overall"] == "mismatch" and body["counts"] == {"ok": 1, "review": 1, "mismatch": 1}
    assert body["other_provider_rows"] == 1  # the gpt row belongs to another provider's invoice: left out, counted
    assert body["ignored_recorded_rows"] == 0
    assert body["rows"][0]["status"] == "mismatch"  # worst first
    assert body["thresholds"] == {"ok_pct": 1.0, "review_pct": 5.0}


def test_thresholds_follow_the_instance_settings(seeded, monkeypatch):
    w = seeded
    monkeypatch.setenv("CC_RECONCILE_OK_PCT", "5")
    monkeypatch.setenv("CC_RECONCILE_REVIEW_PCT", "50")
    imp = _import(w, _export([("2026-03-01", HAIKU, 500, 500), ("2026-03-02", SONNET, 1000, 0)])).json()
    body = w.c.get(f"/api/account/reconcile/imports/{imp['import_id']}", headers=_h(w, "admin")).json()
    assert {r["model"]: r["status"] for r in body["rows"]} == {HAIKU: "ok", SONNET: "review"}


def test_only_administrators_reach_the_routes_and_an_import_is_audited(seeded):
    w = seeded
    for who in ("alice", "bob", "wsadm", "out"):
        assert _import(w, _export([("2026-03-01", SONNET, 1, 1)]), who=who).status_code == 403, who
        assert w.c.get("/api/account/reconcile/imports", headers=_h(w, who)).status_code == 403, who
    ok = _import(w, _export([("2026-03-01", SONNET, 1000, 500)]))
    assert ok.status_code == 200
    with psycopg.connect(w.dsn) as conn:
        rows = conn.execute("SELECT actor, detail FROM cc_audit_log WHERE action = 'reconcile_import'").fetchall()
    assert len(rows) == 1 and "rows=1" in rows[0][1] and "provider=anthropic" in rows[0][1]
    assert SONNET not in str(rows)  # metadata only: no model name, no file text
    lst = w.c.get("/api/account/reconcile/imports", headers=_h(w, "admin")).json()["imports"]
    assert [i["import_id"] for i in lst] == [ok.json()["import_id"]]


def test_refusals_are_fixed_and_never_echo_the_file(seeded):
    w = seeded
    assert _import(w, _export([("2026-03-01", SONNET, 1, 1)]), provider="made_up").status_code == 422
    bad = _import(w, "SECRET_CONTENT,x\n1,2\n", provider="openai")
    assert bad.status_code == 422 and "SECRET_CONTENT" not in bad.text
    assert _import(w, "   ").status_code == 422
    text = _export([("2026-03-01", SONNET, 1000, 500)])
    assert _import(w, text).status_code == 200
    dup = _import(w, text)
    assert dup.status_code == 409
    assert w.c.get("/api/account/reconcile/imports/inv_0000000000000000", headers=_h(w, "admin")).status_code == 404
    assert w.c.get("/api/account/reconcile/imports/not-an-id", headers=_h(w, "admin")).status_code == 404


def test_the_schema_route_gives_the_provider_dropdown_from_rust(seeded):
    w = seeded
    s = w.c.get("/api/account/reconcile/schema", headers=_h(w, "admin")).json()
    assert [p["id"] for p in s["providers"]] == ["anthropic", "openai", "bedrock"]
    assert s["statuses"] == ["ok", "review", "mismatch"] and s["thresholds"]["ok_pct"] == 1.0


def test_only_metadata_is_stored(seeded):
    w = seeded
    _import(w, _export([("2026-03-01", SONNET, 1000, 500)]), name="C:\\Users\\me\\invoices\\march.json")
    with psycopg.connect(w.dsn) as conn:
        cols = [r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name IN ('cc_invoice_imports', 'cc_invoice_lines')")]
        name = conn.execute("SELECT file_name FROM cc_invoice_imports").fetchone()[0]
    assert "text" not in cols and "body" not in cols and "content" not in cols
    assert name == "march.json"  # a directory name of the administrator's machine is not kept


def test_tenancy_classification_and_the_import_is_org_scoped(w):
    assert rls.TENANCY["cc_invoice_imports"] == "org" and rls.TENANCY["cc_invoice_lines"] == "org"
    for t in ("cc_ingest_batches", "cc_shadow_runs", "cc_shadow_spend_day", "cc_shadow_cap_events"):
        assert rls.TENANCY[t] == "direct" and t in rls.DIRECT_TABLES


def test_the_cli_imports_a_file_and_reports_with_an_exit_code(seeded, tmp_path, capsys, monkeypatch):
    w = seeded
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    f = tmp_path / "usage.json"
    f.write_text(_export([("2026-03-01", SONNET, 1000, 500), ("2026-03-02", SONNET, 1000, 0)]), encoding="utf-8")
    assert cli.main(["reconcile", "import", str(f), "--provider", "anthropic", "--dsn", w.dsn]) == 0
    assert "imported inv_" in capsys.readouterr().out
    code = cli.main(["reconcile", "report", "--dsn", w.dsn])
    out = capsys.readouterr().out
    assert code == 2 and "MISMATCH" in out and "2026-03-02" in out
    assert cli.main(["reconcile", "import", str(f), "--provider", "anthropic", "--dsn", w.dsn]) == 64  # the same file twice
    capsys.readouterr()
    assert cli.main(["reconcile", "report", "--dsn", w.dsn, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["overall"] == "mismatch"
    assert cli.main(["reconcile", "report", "--dsn", w.dsn, "--import", "inv_0000000000000000"]) == 64
    assert cli.main(["reconcile", "import", str(tmp_path / "missing.csv"), "--provider", "openai", "--dsn", w.dsn]) == 64


def test_recorded_lines_match_the_cost_pages_figures(seeded):
    with psycopg.connect(seeded.dsn) as conn:
        lines = reconcile.recorded_lines(conn, "2026-03-01", "2026-03-02")
        conn.rollback()
    got = {(l["day"], l["model"]): (l["input_tokens"], l["output_tokens"]) for l in lines}
    assert got[("2026-03-01", SONNET)] == (1000, 500) and got[("2026-03-02", SONNET)] == (600, 0)
    assert all(l["cost_usd"] >= 0 for l in lines)
