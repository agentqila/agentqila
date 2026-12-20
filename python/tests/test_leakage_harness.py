"""Leakage harness (scripts/sandbox_e2e/leakage): canary variants, matcher, matrix comparison, report redaction,
fake receivers, env safety (no Docker), and the generic DB scanner on a throwaway Postgres (port 55485, Docker)."""
from __future__ import annotations

import json
import socket
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sandbox_e2e import config as sbx_config  # noqa: E402
from scripts.sandbox_e2e import pg as sbx_pg  # noqa: E402
from scripts.sandbox_e2e.fake_upstream import FakeUpstream  # noqa: E402
from scripts.sandbox_e2e.leakage import canary as C, matrix, scan  # noqa: E402
from scripts.sandbox_e2e.leakage.runner import render_md  # noqa: E402


@pytest.fixture
def cs():
    s = C.CanarySet()
    s.for_path("p1")
    s.for_path("p2")
    return s


@pytest.mark.parametrize("variant", C.VARIANTS)
@pytest.mark.parametrize("key", ["PROMPT", "SECRET", "PII_EMAIL", "TOOL_RESULT"])
def test_every_variant_is_found_and_attributed(cs, variant, key):
    v = cs.for_path("p1")
    hits = cs.matcher().scan(b"head " + C.encode(v[key], variant) + b" tail")
    assert hits and all(h.path == "p1" for h in hits)


def test_truncated_prefix_is_found(cs):
    v = cs.for_path("p2")["PROMPT"]
    m = cs.matcher()
    assert [h.cid for h in m.scan(v[:len("CCNRY:PROMPT:") + 12])] == ["p2/PROMPT"]
    frag = m.scan(v[:len("CCNRY:PROMPT:") + 4])  # too short to attribute: still reported
    assert [(h.cid, h.variant) for h in frag] == [("?/PROMPT", "fragment")]


def test_exact_pii_and_clean_data(cs):
    v = cs.for_path("p1")
    m = cs.matcher()
    assert {h.cid for h in m.scan("call " + v["PII_PHONE"])} == {"p1/PII/phone"}
    assert {h.cid for h in m.scan("ssn " + v["PII_SSN"].replace("-", ""))} == {"p1/PII/ssn"}
    clean = b"CCNRYX ordinary text 12345678901234 aGVsbG8gd29ybGQgaGVsbG8= deadbeefdeadbeefdeadbeefdeadbeef"
    assert m.scan(clean) == []


def test_redact_keeps_four_chars():
    assert C.redact("CCNRY:PROMPT:ABC") == "CCNR…"


@pytest.mark.parametrize("cell,hits,scanned,want", [
    ("never", [], True, "PASS"), ("never", [{"cls": "PROMPT"}], True, "LEAK"),
    ("ids_only", [{"cls": "HEADER"}], True, "LEAK"), ("encrypted", [{"cls": "PROMPT"}], True, "LEAK"),
    ("redacted", [{"cls": "PROMPT"}], True, "PASS"), ("redacted", [{"cls": "SECRET"}], True, "LEAK"),
    ("redacted", [{"cls": "PII"}], True, "LEAK"), ("redacted", [], True, "UNEXPECTED_ABSENCE"),
    ("allowed", [], True, "UNEXPECTED_ABSENCE"), ("allowed", [{"cls": "SECRET"}], True, "PASS"),
    ("never", [{"cls": "PROMPT"}], False, "UNVERIFIED"),
])
def test_cell_status(cell, hits, scanned, want):
    assert matrix.cell_status(cell, hits, scanned) == want


def test_expectations_cover_every_profile_and_classified_destination():
    exp = matrix.load()
    for row, spec in exp["rows"].items():
        for p in exp["profiles"]:
            assert spec[p] in ("never", "redacted", "encrypted", "ids_only", "allowed"), (row, p)
    dests = {c for _p, c in matrix.TABLE_CLASSES} | {c for _p, c in matrix.COLUMN_CLASSES} | \
        {c for _p, c in matrix.FILE_CLASSES} | set(matrix.PAYLOAD_CLASSES.values()) | {"other_db", "temp_files"}
    assert dests <= set(exp["rows"])


def test_classify():
    assert matrix.classify("db", "cc_guard_events.message") == "guard_events_message"
    assert matrix.classify("db", "cc_spans.metadata") == "run_title_preview"
    assert matrix.classify("db", "cc_new_table.x") == "other_db"
    assert matrix.classify("file", "home/.context-compiler/outbox/leak/a.jsonl") == "outbox_quarantine"
    assert matrix.classify("file", "proxy-1.log") == "proxy_stderr"
    assert matrix.classify("payload", "otlp:/fake-otlp/v1/traces") == "otel"


def test_compare_and_report_never_print_canaries(cs):
    v = cs.for_path("p1")
    exp = matrix.load()
    f = {"kind": "db", "where": "cc_guard_events.message", "row_id": "1", "cid": "p1/SECRET", "path": "p1",
         "cls": "SECRET", "variant": "plain", "dest": "guard_events_message", "writer": None}
    scanned = {r: True for r in exp["rows"]}
    cells = matrix.compare(exp, "redacted", [f], scanned)
    assert next(c for c in cells if c["row"] == "guard_events_message")["status"] == "LEAK"
    from scripts.sandbox_e2e.leakage.runner import prioritised_leaks
    rep = {"generated_at": "t", "worktree": "w", "skipped_profiles": {},
           "profiles": {"redacted": {"settings": {"privacy_mode": "standard", "store_content": True},
                                     "summary": {**matrix.summary(cells), "SKIPPED_PATHS": 0, "UNCONFIRMED_PATHS": 0},
                                     "cells": cells, "paths": {}, "findings": [f]}}}
    rep["leaks"] = prioritised_leaks(rep, exp)
    assert rep["leaks"][0]["priority"] == "P1"
    md = render_md(rep)
    for val in v.values():
        assert val not in md


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_fake_receivers_capture_raw_bodies():
    port = _free_port()
    fake = FakeUpstream("127.0.0.1", port).start()
    try:
        for path, data in (("/fake-otlp/v1/traces", b"\x0a\x03abc"), ("/fake-webhook/x", b'{"a":1}')):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST")
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as r:
                assert r.status == 200
        caps = fake.captures()
        assert [(c["receiver"], c["raw"]) for c in caps] == [("otlp", b"\x0a\x03abc"), ("webhook", b'{"a":1}')]
        fake.clear()
        assert len(fake.captures()) == 2  # kept across scenarios
    finally:
        fake.stop()


def test_leak_env_is_validated(tmp_path):
    cfg = sbx_config.SandboxConfig(worktree=ROOT, temp_root=tmp_path)
    sbx_config.check_leak_env({"CC_OTEL_ENDPOINT": f"{cfg.upstream_url}/fake-otlp",
                               "CC_OUTBOX_DIR": str(cfg.work_dir / "home" / "o"), "CC_PRIVACY_MODE": "sealed"}, cfg)
    for bad in ({"CC_OTEL_ENDPOINT": "http://127.0.0.1:4318"}, {"CC_OUTBOX_DIR": "C:/contextcompiler/x"},
                {"CC_ENCRYPTION_KEY": "short"}, {"CC_PROXY_DSN_X": "1"}, {"CC_PRIVACY_MODE": "a b;c"}):
        with pytest.raises(sbx_config.UnsafeConfig):
            sbx_config.check_leak_env(bad, cfg)


# ── generic DB scanner on a throwaway Postgres (55485) ──
@pytest.fixture(scope="module")
def pgdb(tmp_path_factory):
    if not sbx_pg.docker_available():
        pytest.skip("docker not available")
    cfg = sbx_config.SandboxConfig(worktree=ROOT, pg_port=55485, temp_root=tmp_path_factory.mktemp("lkpg"))
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", 55485)) == 0:
            pytest.skip("port 55485 busy")
    p = sbx_pg.SandboxPostgres(cfg)
    try:
        p.start()
        yield cfg
    finally:
        p.stop()


def test_db_scanner_finds_planted_canaries_in_every_column_type(pgdb, cs):
    import psycopg
    v = cs.for_path("p1")
    with psycopg.connect(pgdb.dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS cc_lk_plant, cc_lk_clean, cc_lk_nopk")
        conn.execute("CREATE TABLE cc_lk_plant (id serial PRIMARY KEY, t text, vc varchar(300), j json, jb jsonb, "
                     "b bytea, arr text[], n int)")
        conn.execute("CREATE TABLE cc_lk_nopk (t text)")
        conn.execute("CREATE TABLE cc_lk_clean (id int PRIMARY KEY, t text, jb jsonb)")
        conn.execute("INSERT INTO cc_lk_clean VALUES (1, 'nothing here', '{\"a\": \"b\"}')")
        expect = set()
        for i, var in enumerate(C.VARIANTS):
            enc = C.encode(v["PROMPT"], var)
            if var.startswith("utf16"):  # NUL bytes: only a bytea column can hold UTF-16
                conn.execute("INSERT INTO cc_lk_plant (b) VALUES (%s)", (enc,))
                expect.add(("cc_lk_plant.b", str(i + 1)))
                continue
            s = enc.decode("latin-1")
            conn.execute("INSERT INTO cc_lk_plant (t, vc, j, jb, b, arr) VALUES (%s, %s, %s, %s, %s, %s)",
                         (s, s[:300], json.dumps({"x": s}), json.dumps({"y": [s]}), enc, [s]))
            for col in ("t", "vc", "j", "jb", "b", "arr"):
                expect.add((f"cc_lk_plant.{col}", str(i + 1)))
        conn.execute("INSERT INTO cc_lk_nopk VALUES (%s)", (v["SECRET"][:40],))
        found, tables = scan.scan_db(conn, cs.matcher())
    got = {(f.where, f.row_id) for f in found if f.where.startswith("cc_lk_plant")}
    assert expect <= got
    assert any(f.where == "cc_lk_nopk.t" and f.cls == "SECRET" for f in found)
    assert not [f for f in found if f.where.startswith("cc_lk_clean")]
    assert tables["cc_lk_plant"] == ["t", "vc", "j", "jb", "b", "arr"]


def test_file_scanner_and_gzip(tmp_path, cs):
    import gzip
    v = cs.for_path("p2")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "log.txt").write_text("x " + v["HEADER"], "utf-8")
    (tmp_path / "b.gz").write_bytes(gzip.compress(v["ERROR"].encode()))
    (tmp_path / "clean.txt").write_text("clean", "utf-8")
    found, files = scan.scan_tree(tmp_path, cs.matcher())
    assert {(f.where, f.cls) for f in found} == {("a/log.txt", "HEADER"), ("b.gz", "ERROR")}
    assert len(files) == 3


# ── slice 2 review: a meaningful gate ──

def _exp(unproven=None):
    row = {"plan_row": "x", "baseline": "redacted", "redacted": "redacted", "encrypted": "encrypted",
           "metadata_only": "never"}
    if unproven:
        row["unproven"] = unproven
    return {"rows": {"r": row}}


def test_absence_listed_as_unproven_is_reported_as_unproven():
    cells = matrix.compare(_exp({"baseline": "templates only on this tree"}), "baseline", [], {"r": True})
    assert cells[0]["status"] == "UNPROVEN" and "templates" in cells[0]["reason"]


def test_gate_fails_on_leak_unconfirmed_path_and_unlisted_standard_absence():
    def rep(status, path_status="RAN", profile="baseline"):
        return {"profiles": {profile: {"cells": [{"row": "r", "status": status}],
                                       "paths": {"p": {"status": path_status}}}}}
    assert matrix.gate_failures(rep("PASS")) == []
    assert matrix.gate_failures(rep("LEAK"))
    assert matrix.gate_failures(rep("PASS", "RAN_UNCONFIRMED"))
    assert matrix.gate_failures(rep("UNEXPECTED_ABSENCE"))  # Standard column: not proven
    assert matrix.gate_failures(rep("UNEXPECTED_ABSENCE", profile="redacted"))
    assert matrix.gate_failures(rep("UNEXPECTED_ABSENCE", profile="encrypted"))  # gated there too (re-review)
    assert matrix.gate_failures(rep("UNPROVEN")) == []  # explicit, with a reason, listed in the report


def test_every_unproven_entry_has_a_reason_and_names_a_profile():
    exp = matrix.load()
    for row, spec in exp["rows"].items():
        for prof, why in (spec.get("unproven") or {}).items():
            assert prof in exp["profiles"] and isinstance(why, str) and len(why) > 20, (row, prof)


def test_quality_judgement_is_a_harness_path():
    from scripts.sandbox_e2e.leakage import paths
    assert "quality_judgement" in dict(paths.PATHS)


# ── re-review: unverified / skipped are gated unless declared; content source types; closed table set ──

def test_gate_fails_on_undeclared_unverified_and_skipped_and_encrypted_absence():
    def rep(cells=(), paths=None, profile="baseline", tables=None):
        return {"profiles": {profile: {"cells": [dict(c) for c in cells], "paths": paths or {},
                                       "db_tables": tables or {}}}}
    assert matrix.gate_failures(rep([{"row": "otel", "status": "UNVERIFIED"}]))
    assert matrix.gate_failures(rep([{"row": "otel", "status": "UNVERIFIED", "declared": "no sdk on this venv"}])) == []
    assert matrix.gate_failures(rep(paths={"prompt_scoring": {"status": "SKIPPED"}}))
    assert matrix.gate_failures(rep(paths={"prompt_scoring": {"status": "SKIPPED", "declared": "cc.config.json only"}})) == []
    assert matrix.gate_failures(rep([{"row": "r", "status": "UNEXPECTED_ABSENCE"}], profile="encrypted"))


def test_captured_commands_and_plan_text_are_their_own_destination():
    assert matrix.classify("db", "cc_content.original_content#tool_command") == "tool_command_plan_text"
    assert matrix.classify("db", "cc_content.compressed_content#plan_text") == "tool_command_plan_text"
    assert matrix.classify("db", "cc_content.original_content#tool_result") == "content_pair"


def test_auto_workflow_capture_columns_are_ids_only():
    """Auto workflow capture (plan 2026-11-11, slice 5): every new column and table is in the ids-only
    workflow_metadata cell in every profile; the canary scan of those cells is test_workflow_capture_pg.py."""
    for where in ("cc_workflow_versions.definition_fingerprint", "cc_workflow_versions.definition_record",
                  "cc_workflow_versions.origin", "cc_workflow_versions.run_id", "cc_workflow_run_links.counts",
                  "cc_workflow_run_links.run_id", "cc_workflow_capture_notices.code", "cc_workflow_approvals.approver_ref",
                  "cc_workflow_approvals.rule_id", "cc_workflow_promotions.target", "cc_workflow_approval_policy.policy"):
        assert matrix.classify("db", where) == "workflow_metadata", where
    cell = matrix.load()["rows"]["workflow_metadata"]
    assert all(cell[p] == "ids_only" for p in ("metadata_only", "ephemeral", "redacted", "encrypted", "baseline"))


def test_every_cc_table_in_the_schema_is_classified():
    """A new cc_* table with text columns must get a destination class (or be listed in other_db_tables)."""
    import re as _re
    exp = matrix.load()
    listed = set(exp.get("other_db_tables", []))
    root = Path(__file__).resolve().parents[1] / "context_compiler"
    sql = "\n".join(p.read_text("utf-8", "replace") for p in root.rglob("*.sql"))
    sql += "\n".join(p.read_text("utf-8", "replace") for p in root.rglob("*.py"))
    tables = set(_re.findall(r"CREATE TABLE IF NOT EXISTS (cc_\w+)", sql))
    missing = sorted(t for t in tables if matrix.classify("db", f"{t}.x") == "other_db" and t not in listed)
    assert not missing, f"unclassified cc_* tables: {missing}"


def test_gate_fails_on_an_unlisted_other_db_table():
    rep = {"profiles": {"baseline": {"cells": [], "paths": {}, "db_tables": {"cc_brand_new": ["note"]}}}}
    assert any("cc_brand_new" in f for f in matrix.gate_failures(rep))
