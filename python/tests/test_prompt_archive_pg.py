"""Prompt state compaction (Confident AI parity Task 8c) on a scratch Postgres database, shared mode. The logic is
Rust (`cc_catalog::prompts::archive`: which versions move, the refusals, the stubs, the audit event); these tests check
what the store and the route add: the removed versions land in the append-only `cc_prompt_archive` in the same
transaction as the new state, the state keeps hash-only stubs, nothing is stored on a refusal, the table cannot be
changed (even by the owner) and goes with the asset on erase, and only an asset manager may archive."""
from __future__ import annotations

import json

import pytest

from _scratch_pg import requires_postgres

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")

from test_prompt_registry_pg import MARK, _call, _make, _q, _sql, _version, w  # noqa: E402,F401


def _fill(w, n, size=600, prefix="v"):
    for i in range(n):
        r = _version(w, template=f"{prefix}{i} {MARK} " + "x" * size, base=i)
        assert r.status_code == 200, r.text


def _archive(w, upto, base, who="admin", name="greeter", **kw):
    return _call(w, who, "POST", f"/api/prompts/{name}/archive?{_q(w)}", {"upto": upto, "base": base, **kw})


def _state_size(w):
    return _sql(w, "SELECT octet_length(state::text) FROM cc_prompt_state")[0][0]


def test_archive_shrinks_state_below_cap(w, monkeypatch):
    from context_compiler import prompt_registry as pr
    pid = _make(w)
    monkeypatch.setattr(pr, "STATE_MAX_BYTES", 3000)
    _fill(w, 3)
    r = _version(w, template="one more " + "y" * 600, base=3)
    assert r.status_code == 413 and r.json()["error"] == "prompt_state_too_large"
    assert "archive" in r.json()["hint"]
    before = _state_size(w)
    r = _archive(w, 2, 3)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "prompt_id": pid, "archived": 2, "upto": 2}
    assert _state_size(w) < before - 800
    # the write that was refused now fits, and the archived versions are in the table in full
    assert _version(w, template="one more " + "y" * 600, base=3).status_code == 200
    rows = _sql(w, "SELECT number, version_id, template, created_by FROM cc_prompt_archive WHERE asset_id = %s "
                   "ORDER BY number", (pid,))
    assert [r[0] for r in rows] == [1, 2] and all(MARK in r[2] and r[3] for r in rows)
    ids = _sql(w, "SELECT v->>'id' FROM cc_prompt_state, jsonb_array_elements(state->'versions') v")
    assert [r[0] for r in rows] == [1, 2] and [i[0] for i in ids[:2]] == [r[1] for r in rows]
    # audited with the server clock and no body; the event and the archive rows share one time
    (ev, at), = _sql(w, "SELECT event, extract(epoch FROM at) FROM cc_prompt_events WHERE action = 'prompt_archive'")
    assert ev["action"] == "prompt_archive" and ev["to"] == 2 and ev["actor"] and ev["at_ms"] > 0
    assert MARK not in json.dumps(ev) and abs(at * 1000 - ev["at_ms"]) < 1
    arch_at = _sql(w, "SELECT DISTINCT extract(epoch FROM archived_at) FROM cc_prompt_archive")
    assert arch_at == [(at,)]
    assert _sql(w, "SELECT detail FROM cc_audit_log WHERE action = 'prompt_archive'")[0][0] == "upto=2 archived=2"
    # a read of a kept version still works; the archived ones are named, not served
    assert _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=3").status_code == 200
    gone = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=1")
    assert gone.status_code == 409 and gone.json()["error"] == "archived_version" and MARK not in gone.text
    # archiving more takes only what is left to archive; the same range again has nothing to do
    assert _archive(w, 2, 4).json()["error"] == "nothing_to_archive"
    assert _archive(w, 3, 4).json()["archived"] == 1


def test_archived_versions_keep_their_hash_and_cannot_be_labelled(w):
    pid = _make(w)
    _fill(w, 4)
    vid = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&version=1").json()["version_id"]
    assert _archive(w, 2, 4).status_code == 200
    detail = _call(w, "alice", "GET", f"/api/prompts/greeter?{_q(w)}").json()
    metas = detail["versions"]
    assert [(m["number"], m["archived"]) for m in metas] == [(1, True), (2, True), (3, False), (4, False)]
    assert metas[0]["id"] == vid and metas[0]["created_by"] in ("", None) and MARK not in json.dumps(detail)
    # the stored stub is hash-only
    (stub,) = _sql(w, "SELECT state->'versions'->0 FROM cc_prompt_state WHERE asset_id = %s", (pid,))[0]
    assert stub["archived"] is True and stub["id"] == vid and not stub.get("template")
    # no label (nor rollback) can point at an archived version
    r = _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}", {"version": 1, "base": 0})
    assert r.status_code == 409 and r.json()["error"] == "archived_version"
    assert _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/production?{_q(w)}",
                 {"version": 3, "base": 0}).status_code == 200
    r = _call(w, "admin", "POST", f"/api/prompts/greeter/rollback?{_q(w)}&label=production", {"to": 1, "base": 3})
    assert r.status_code == 409 and r.json()["error"] == "archived_version"
    assert _sql(w, "SELECT state->'labels' FROM cc_prompt_state WHERE asset_id = %s", (pid,)) == [({"production": 3},)]
    # archived content is not live: saving it again makes a fresh live version (same hash), which can be labelled
    again = _version(w, template=f"v0 {MARK} " + "x" * 600, base=4)
    assert again.status_code == 200 and again.json()["created"] is True and again.json()["version"] == 5
    assert again.json()["version_id"] == vid
    assert _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/staging?{_q(w)}",
                 {"version": 5, "base": 0}).status_code == 200
    got = _call(w, "alice", "GET", f"/api/prompts/greeter/resolve?{_q(w)}&label=staging").json()
    assert got["version"] == 5 and MARK in got["template"]
    repeat = _version(w, template=f"v0 {MARK} " + "x" * 600, base=5)  # a live duplicate dedupes to the live one
    assert repeat.status_code == 200 and repeat.json()["created"] is False and repeat.json()["version"] == 5


def test_archive_refuses_labelled_versions(w):
    pid = _make(w)
    _fill(w, 5)
    assert _call(w, "admin", "PUT", f"/api/prompts/greeter/labels/staging?{_q(w)}",
                 {"version": 2, "base": 0}).status_code == 200
    events = _sql(w, "SELECT COUNT(*) FROM cc_prompt_events")
    snapshot = _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,))
    r = _archive(w, 3, 5)
    assert r.status_code == 409 and r.json()["error"] == "labelled_version" and MARK not in r.text
    # a refusal changes nothing: no archive row, no event, the state is as it was
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive") == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_events") == events
    assert _sql(w, "SELECT state FROM cc_prompt_state WHERE asset_id = %s", (pid,)) == snapshot
    # below the labelled version is fine; the latest and unknown versions are not archivable
    assert _archive(w, 1, 5).status_code == 200
    r = _archive(w, 5, 5)
    assert r.status_code == 422 and r.json()["error"] == "cannot_archive_latest"
    assert _archive(w, 9, 5).status_code == 404 and _archive(w, 9, 5).json()["error"] == "unknown_version"
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive") == [(1,)]


def test_archive_needs_the_same_base_as_other_writes_and_manage(w):
    _make(w)
    _fill(w, 3)
    missing = _call(w, "admin", "POST", f"/api/prompts/greeter/archive?{_q(w)}", {"upto": 1})
    assert missing.status_code == 400 and missing.json()["error"] == "base_required"
    stale = _archive(w, 1, 2)
    assert stale.status_code == 409 and stale.json()["error"] == "stale_base" and stale.json()["latest"] == 3
    for bad in ({"upto": 0, "base": 3}, {"upto": True, "base": 3}, {"upto": "1", "base": 3}, {"upto": 1, "base": 3, "x": 1}):
        r = _call(w, "admin", "POST", f"/api/prompts/greeter/archive?{_q(w)}", bad)
        assert r.status_code == 400, (bad, r.text)
    for who, status in (("alice", 403), ("bob", 403), ("mgr", 403), ("carol", 404), ("eve", 404)):
        assert _archive(w, 1, 3, who=who).status_code == status, who
    assert _call(w, "admin", "POST", f"/api/prompts/greeter/archive?{_q(w)}", {"upto": 1, "base": 3},
                 workspace=w.ws2).status_code in (403, 404)
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive") == [(0,)]
    assert _archive(w, 1, 3).status_code == 200


def test_archive_is_append_only_and_erased_with_the_asset(w):
    import psycopg
    from context_compiler import prompt_registry as pr, rls
    pid = _make(w)
    _fill(w, 4)
    pid2 = _make(w, name="second", ns=w.pay2)
    for i in range(2):
        _call(w, "admin", "POST", f"/api/prompts/second/versions?namespace={w.pay2}", {"template": f"s{i}", "base": i})
    assert _archive(w, 3, 4).status_code == 200
    assert _call(w, "admin", "POST", f"/api/prompts/second/archive?namespace={w.pay2}",
                 {"upto": 1, "base": 2}).status_code == 200
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive") == [(4,)]
    with psycopg.connect(w.dsn) as conn:  # not even the owner may rewrite, delete or truncate
        for stmt in ("UPDATE cc_prompt_archive SET template = 'edited'", "DELETE FROM cc_prompt_archive",
                     "TRUNCATE cc_prompt_archive"):
            with pytest.raises(psycopg.Error):
                conn.execute(stmt)
            conn.rollback()
        with pytest.raises(psycopg.Error, match="cc_prompt_archive is append-only"):
            conn.execute("UPDATE cc_prompt_archive SET template = 'edited'")
        conn.rollback()
        with pytest.raises(psycopg.errors.UniqueViolation):  # one row per (asset, number)
            conn.execute("INSERT INTO cc_prompt_archive (asset_id, number, version_id, template, params, created_by, "
                         "created_at, archived_by) SELECT asset_id, number, version_id, 'x', '{}', 'e', now(), 'e' "
                         "FROM cc_prompt_archive LIMIT 1")
        conn.rollback()
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive WHERE template = 'edited'") == [(0,)]
    # the same classification as the other prompt tables: an org table, append-only for the tenant role
    assert rls.TENANCY["cc_prompt_archive"] == rls.TENANCY["cc_prompt_events"] == "org_via:node:asset_id"
    assert "cc_prompt_archive" in rls.APPEND_ONLY_TABLES
    # the erase path removes the archive rows of the erased asset only
    with psycopg.connect(w.dsn) as conn:
        assert pr.erase(conn, [pid]) == 5  # events: 4 versions + 1 archive
        conn.execute("DELETE FROM cc_assets WHERE asset_id = %s", (pid,))
        conn.commit()
    assert _sql(w, "SELECT asset_id, COUNT(*) FROM cc_prompt_archive GROUP BY 1") == [(pid2, 1)]
    with psycopg.connect(w.dsn) as conn:  # an asset removed with its namespace takes its archive rows too
        from context_compiler import connector_store as cs
        cs._remove_nodes(conn, [(w.pay2, "schema")])
        conn.commit()
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_archive") == [(0,)]
    assert _sql(w, "SELECT COUNT(*) FROM cc_prompt_state") == [(0,)]
