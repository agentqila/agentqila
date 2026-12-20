"""Compare two runs (GET /api/runs/compare?a=&b=), shared mode on a scratch Postgres (never ccdb): both ids are decided
like a run route's, a foreign or hidden id on EITHER side is one identical 404 (no existence leak), text is withheld
unless the viewer may see it, and the answer is Rust's (deltas, better side, aligned spans, stages)."""
from __future__ import annotations

import json
import uuid

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from _c3_world import _get, world  # noqa: E402,F401

MISSING = {"error": "run not found"}


def _cmp(w, who, a, b, **h):
    return _get(w, who, f"/api/runs/compare?a={a}&b={b}", **h)


def test_two_own_runs_compare_with_deltas_stages_spans_and_a_content_note(world):
    w = world
    r = _cmp(w, "fin", w.fin[0], w.fin[1])
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["a"]["run_id"] == w.fin[0] and d["b"]["run_id"] == w.fin[1] and d["identical_runs"] is False
    by = {f["key"]: f for f in d["facts"]}
    for k in ("status", "duration_s", "models", "agent", "application", "workspace", "cost_usd", "input_tokens", "output_tokens",
              "tokens_saved", "cache_read_tokens", "cache_misses", "guard_warned", "guard_blocked", "quality_score"):
        assert k in by, k
    assert by["workspace"]["a"] == "ws_default"
    assert isinstance(d["stages"], list) and set(d["spans"]["summary"]) == {"same", "differs", "only_a", "only_b"}
    assert d["content"]["available"] is False and d["content"]["message"]  # content storage is off by default: said so


def test_the_same_run_twice_is_flagged(world):
    d = _cmp(world, "fin", world.fin[0], world.fin[0]).json()
    assert d["identical_runs"] is True and d["summary"]["differing_facts"] == 0


def test_a_foreign_run_on_either_side_is_one_identical_404(world):
    w = world
    ghost = str(uuid.uuid4())
    bodies = []
    for a, b in ((w.fin[0], w.sup[0]), (w.sup[0], w.fin[0]), (w.fin[0], ghost), (ghost, w.fin[0]), (ghost, str(uuid.uuid4())),
                 (w.sup[0], w.sup[1]), (w.fin[0], w.legacy[0])):
        r = _cmp(w, "fin", a, b)
        assert r.status_code == 404 and r.json() == MISSING, (a, b, r.status_code, r.text)
        bodies.append(r.text)
        assert w.sup[0] not in r.text and w.fin[0] not in r.text  # the answer names no id
    assert len(set(bodies)) == 1


def test_a_reader_without_the_namespace_sees_nothing_and_an_org_admin_sees_both(world):
    w = world
    for who in ("aud", "sup"):  # `aud` browses only; `sup` reads Support, so Finance on either side is hidden
        assert _cmp(w, who, w.fin[0], w.fin[1]).status_code == 404, who
    assert _cmp(w, "sup", w.sup[0], w.sup[1]).status_code == 200
    assert _cmp(w, "sup", w.sup[0], w.fin[0]).status_code == 404
    both = _cmp(w, "admin", w.fin[0], w.sup[0])
    assert both.status_code == 200 and both.json()["a"]["run_id"] == w.fin[0]


def test_a_subagent_follows_its_parents_namespace(world):
    w = world
    assert _cmp(w, "fin", w.fin[0], w.child).status_code == 200
    assert _cmp(w, "sup", w.sup[0], w.child).status_code == 404


def test_malformed_ids_are_400_and_a_wrong_workspace_is_missing(world):
    w = world
    assert _cmp(w, "fin", "nope", w.fin[0]).status_code == 400
    assert _get(w, "fin", f"/api/runs/compare?a={w.fin[0]}").status_code == 400
    r = _cmp(w, "fin", w.fin[0], w.fin[1], **{"X-CC-Workspace": "ws_other"})
    assert r.status_code == 404 and r.json() == MISSING


def test_text_is_withheld_when_storage_is_off(world):
    import psycopg
    w = world
    with psycopg.connect(w.dsn) as conn:
        for rid, text in ((w.fin[0], "refund the order please"), (w.fin[1], "cancel the order please")):
            conn.execute("UPDATE cc_runs SET title = %s WHERE run_id = %s::uuid", (text, rid))
        conn.commit()
    off = _cmp(w, "fin", w.fin[0], w.fin[1])  # content storage is off by default: no text anywhere in the answer
    assert off.status_code == 200 and "refund the order" not in off.text and "cancel the order" not in off.text
    assert off.json()["content"]["available"] is False and off.json()["content"]["code"] == "storage_off"


def test_text_is_diffed_when_the_viewer_may_read_it():
    from context_compiler import run_compare as rc
    def facts(rid, texts):
        return {"run_id": rid, "headline": {}, "metrics": {}, "stages": [], "spans": [],
                "turns": [{"turn_seq": i + 1, "text": t} for i, t in enumerate(texts)], "_visibility": {"text": True, "code": "", "message": ""}}
    d = rc.compare(facts("a", ["fix it", "run tests"]), facts("b", ["fix it", "run linter"]))
    assert d["content"]["available"] is True and d["content"]["changed"] == 2
    hidden = {**facts("a", ["secret"]), "_visibility": {"text": False, "code": "role", "message": "your role cannot see stored text"}}
    d = rc.compare(hidden, facts("b", []))
    assert d["content"]["available"] is False and d["content"]["code"] == "role" and "secret" not in json.dumps(d)


def test_the_comparison_reads_with_per_run_predicates_only():
    from context_compiler import run_compare as rc
    sql = rc.STAGES_SQL.lower()
    assert "run_id = any(" in sql and "recursive" not in sql and "parent_run_id" not in sql


def test_routes_are_classified_read_and_pair_scoped():
    from context_compiler.dashboard.access import ROUTE_PERMISSIONS
    from context_compiler.dashboard.scope import ROUTE_SCOPES, RUN_PAIR
    assert ROUTE_PERMISSIONS[("GET", "/api/runs/compare")] == "read"
    assert ROUTE_SCOPES[("GET", "/api/runs/compare")] == RUN_PAIR


def test_the_answer_is_json_the_page_can_draw(world):
    d = json.loads(_cmp(world, "admin", world.fin[0], world.fin[2]).text)
    assert d["contract"] == 1 and {"facts", "stages", "spans", "content", "summary"} <= set(d)


def test_compare_carries_structure_and_source_blocks(world):
    d = _cmp(world, "fin", world.fin[0], world.fin[1]).json()
    assert {r["key"] for r in d["structure"]["rows"]} == {"nodes", "failed", "recovered_failures", "approvals_pending", "coverage_ratio"}
    assert d["structure"]["a_has_tree"] is False and all(r["a"] is None for r in d["structure"]["rows"])  # no zero posing as a figure
    assert set(d["sources"]) == {"a", "b", "note"} and isinstance(d["sources"]["a"]["not_carried"], list)


def test_structure_block_names_the_source_of_a_side_without_a_tree():
    from context_compiler import run_compare as rc
    tree = {"available": True, "nodes": 7, "failed": 1, "recovered_failures": 1, "approvals_pending": 0, "coverage_ratio": 1.0}
    none = {"available": True, "nodes": 0, "failed": 0, "recovered_failures": 0, "approvals_pending": 0, "coverage_ratio": None}
    b = rc.structure_block(none, tree, "proxy", "embedded")
    assert b["a_has_tree"] is False and b["b_has_tree"] is True and "not carried by proxy runs" in b["note"]
    assert [r["a"] for r in b["rows"]] == [None] * 5 and b["rows"][0]["b"] == 7
    assert rc.structure_block(tree, tree, "embedded", "embedded")["note"] == ""
