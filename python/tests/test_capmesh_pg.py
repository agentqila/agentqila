"""CapMesh registry consumption on a scratch PostgreSQL (never ccdb) against a stub CapMesh server: configuration with a
token REFERENCE only, sync mapping (asset ids `cm_...`, kinds, namespaces), a suspension reaching the use list within one
generation (hard deny in observe and enforce), stale / fail-closed behaviour, audit rows without secrets, RLS
classification and erase, and the department administrator's narrowed view."""
import time

import psycopg
import pytest
from _scratch_pg import requires_postgres
from test_workspace_api_pg import w, _h  # noqa: F401
from test_delegated_routes_pg import d  # noqa: F401
from _capmesh_stub import Stub, D2

from context_compiler import capmesh_sync as cm, catalog_store, rls, use_list_store, workspace_erase

pytestmark = requires_postgres
TOKEN = "cmk_test_secret_value_never_stored"


@pytest.fixture
def cmw(d, monkeypatch):  # noqa: F811
    """d (departments d1 with w.ws, d2) plus a stub CapMesh with a skill, an MCP server, an agent and a payments tool,
    a second catalog namespace for the payments department, and the registry configured by the org admin."""
    w = d.w
    stub = Stub(TOKEN)
    monkeypatch.setenv("CC_TEST_CAPMESH_TOKEN", TOKEN)
    monkeypatch.setenv(cm.LOOPBACK_ENV, "1")
    stub.publish("acme/security/review", "1.0.0", "skill", "skill")
    stub.publish("acme/security/scanner", "1.0.0", "tool", "mcp", digest=D2)
    stub.publish("acme/security/bot", "1.0.0", "agent", "a2a")
    stub.publish("acme/payments/ledger", "1.0.0", "tool", "rest")
    with psycopg.connect(w.dsn) as conn:
        pay_ns = catalog_store.create_namespace(conn, w.fin_cat, "Ledger", "setup")
        conn.commit()
    body = {"url": stub.url, "token_ref": "env:CC_TEST_CAPMESH_TOKEN", "capmesh_org": "acme", "interval_s": 60,
            "max_stale_s": 900, "enabled": False,
            "mappings": [{"capmesh_namespace": "security", "namespace_id": w.fin_ns, "department_id": d.d1},
                         {"capmesh_namespace": "payments", "namespace_id": pay_ns, "department_id": d.d2}]}
    r = w.c.put("/api/account/capmesh", json=body, headers=d.h["admin"])
    assert r.status_code == 200, r.text
    yield d, stub, pay_ns
    stub.close()


def _sync(d):
    r = d.w.c.post("/api/account/capmesh/sync", headers=d.h["admin"])
    assert r.status_code == 200, r.text
    return r.json()


def _decide(w, principal, key, kind=None, mode=None):
    with psycopg.connect(w.dsn) as conn:
        lst = use_list_store.load_for_principal(conn, principal)
    if mode:
        lst["mode"] = mode
    out = use_list_store.core("use_list_decide", {"list": lst, "workspace": w.ws, "org": lst["org"], "kind": kind,
                                                   "key": key})
    return out["verdict"], out["reason"]


def _app(d):
    with psycopg.connect(d.w.dsn) as conn:
        return conn.execute("SELECT principal_id, version FROM cc_applications WHERE application_id=%s",
                            (d.app1,)).fetchone()


def test_sync_maps_assets_and_a_suspension_reaches_the_use_list_within_one_generation(cmw):
    d, stub, pay_ns = cmw
    w = d.w
    out = _sync(d)
    assert out["outcome"] == "ok" and out["mode"] == "snapshot" and out["mapped"] == 3 and out["skipped"] == 1
    with psycopg.connect(w.dsn) as conn:
        rows = dict(conn.execute("SELECT a.name, a.kind || '|' || a.namespace_id || '|' || substr(a.asset_id,1,3) "
                                 "FROM cc_assets a JOIN cc_capmesh_assets p USING (asset_id)").fetchall())
        prov = conn.execute("SELECT state, digest, generation, evaluation->>'score' FROM cc_capmesh_assets "
                            "WHERE grant_id='mcp_server:scanner'").fetchone()
    assert rows == {"review": f"skill|{w.fin_ns}|cm_", "scanner": f"mcp_server|{w.fin_ns}|cm_",
                    "ledger": f"tool|{pay_ns}|cm_"}
    assert prov == ("active", D2, 4, "0.8")
    caps = w.c.get("/api/account/capmesh/capabilities", headers=d.h["admin"]).json()
    scanner = next(c for c in caps["capabilities"] if c["name"] == "scanner")
    assert scanner["asset_id"] == cm.core("asset", status={"name": "acme/security/scanner", "version": "1.0.0", "digest": D2,
                                                            "state": "active", "kind": "tool", "protocol": "mcp"})["asset"]["asset_id"]

    # grant the server and the skill to the application through its use list (existing route, existing grants)
    url = f"/api/w/{w.ws}/applications/{d.app1}/use-list"
    view = w.c.get(url, headers=d.h["admin"]).json()
    r = w.c.put(url, headers=d.h["admin"], json={"expected_version": view["version"], "mode": "enforce",
                                                  "add": [scanner["asset_id"]]})
    assert r.status_code == 200, r.text
    badge = r.json()["kinds"]["mcp_server"]["granted"][0]["capmesh"]
    assert badge["state"] == "active" and badge["capmesh_name"] == "acme/security/scanner"
    principal, version = _app(d)
    assert _decide(w, principal, "mcp__scanner__scan") == ("allow", None)
    listed = w.c.get("/api/account/capmesh/capabilities", headers=d.h["admin"]).json()["capabilities"]
    assert {c["name"]: c["used_by"] for c in listed} == {"ledger": 0, "review": 0, "scanner": 1}

    # suspend in CapMesh: one status_changed entry; the next sync follows the feed and the use list denies
    stub.set_state("acme/security/scanner", "1.0.0", "suspended")
    out = _sync(d)
    assert out["mode"] == "feed" and out["changed"] == 1 and out["applications_bumped"] == 1 and out["generation"] == 5
    assert _app(d)[1] == version + 1, "the configuration generation moved like a use-list edit"
    assert _decide(w, principal, "mcp__scanner__scan") == ("deny", "capability_suspended")
    assert _decide(w, principal, "mcp__scanner__scan", mode="observe") == ("deny", "capability_suspended")
    view = w.c.get(url, headers=d.h["admin"]).json()
    assert view["kinds"]["mcp_server"]["granted"][0]["capmesh"]["state"] == "suspended"
    st = w.c.get("/api/account/capmesh/status", headers=d.h["admin"]).json()["registry"]
    assert st["generation"] == 5 and st["freshness"] == "fresh" and st["counts"]["by_state"]["suspended"] == 1

    stub.set_state("acme/security/scanner", "1.0.0", "active")  # reinstated
    assert _sync(d)["changed"] == 1
    assert _decide(w, principal, "mcp__scanner__scan") == ("allow", None)
    # an unchanged feed changes nothing and bumps nothing
    assert _sync(d)["changed"] == 0 and _app(d)[1] == version + 2

    # a capability that disappears from CapMesh becomes unknown: a hard deny, never a default allow
    with stub.lock:
        del stub.versions[("acme/security/scanner", "1.0.0")]
        stub.generation += 1
        stub.changes.append({"generation": stub.generation, "kind": "hidden"})
    _sync(d)
    assert _decide(w, principal, "mcp__scanner__scan") == ("deny", "capability_unknown")

    with psycopg.connect(w.dsn) as conn:
        audit = conn.execute("SELECT action, detail FROM cc_audit_log WHERE action LIKE 'capmesh%%'").fetchall()
    assert {a for a, _ in audit} >= {"capmesh_registry_put", "capmesh_sync"}
    for _a, detail in audit:  # content-free: no token, no URL, no capability name
        assert TOKEN not in detail and stub.url not in detail and "scanner" not in detail


def test_mapping_edits_reconcile_without_registry_events(cmw):
    d, stub, _ = cmw
    assert _sync(d)["mode"] == "snapshot"
    generation = stub.generation
    reg = d.w.c.get("/api/account/capmesh", headers=d.h["admin"]).json()["registry"]
    body = {k: reg[k] for k in ("url", "token_ref", "capmesh_org", "interval_s", "max_stale_s",
                               "enabled", "allow_degraded", "mappings")}
    original = body["mappings"]
    for mappings, expected_state in (([], "unknown"), (original, "active")):
        body["mappings"] = mappings
        body["expected_version"] = reg["version"]
        response = d.w.c.put("/api/account/capmesh", json=body, headers=d.h["admin"])
        assert response.status_code == 200, response.text
        reg = response.json()["registry"]
        with psycopg.connect(d.w.dsn) as conn:
            assert conn.execute("SELECT generation FROM cc_capmesh_registries").fetchone()[0] == 0
        assert _sync(d)["mode"] == "snapshot"
        assert stub.generation == generation
        with psycopg.connect(d.w.dsn) as conn:
            states = {r[0] for r in conn.execute("SELECT state FROM cc_capmesh_assets").fetchall()}
        assert states == {expected_state}


def test_unreachable_keeps_the_last_state_then_stale_fails_closed_in_enforce(cmw):
    d, stub, _ = cmw
    w = d.w
    _sync(d)
    with psycopg.connect(w.dsn) as conn:
        skill = conn.execute("SELECT asset_id FROM cc_capmesh_assets WHERE grant_id='skill:review'").fetchone()[0]
    url = f"/api/w/{w.ws}/applications/{d.app1}/use-list"
    v = w.c.get(url, headers=d.h["admin"]).json()["version"]
    assert w.c.put(url, headers=d.h["admin"], json={"expected_version": v, "add": [skill]}).status_code == 200
    principal, _ = _app(d)
    stub.set_state("acme/security/review", "1.0.0", "suspended")
    _sync(d)
    stub.fail = True
    out = _sync(d)
    assert out["outcome"] == "error" and out["error_code"] == "capmesh_http_error"
    st = w.c.get("/api/account/capmesh/status", headers=d.h["admin"]).json()["registry"]
    assert st["failures"] == 1 and st["last_error"] == "capmesh_http_error" and st["freshness"] == "fresh"
    assert _decide(w, principal, "review", "skill", "observe") == ("deny", "capability_suspended"), "last good state"
    stub.fail = False
    stub.set_state("acme/security/review", "1.0.0", "active")
    _sync(d)
    stub.fail = True
    with psycopg.connect(w.dsn) as conn:  # unreachable for longer than the staleness limit
        conn.execute("UPDATE cc_capmesh_registries SET last_ok_at = NOW() - interval '2000 seconds'")
        conn.commit()
    assert _decide(w, principal, "review", "skill", "enforce") == ("deny", "capmesh_unavailable")
    assert _decide(w, principal, "review", "skill", "observe") == ("allow", None)
    assert w.c.get("/api/account/capmesh/status", headers=d.h["admin"]).json()["registry"]["freshness"] == "stale"
    for _ in range(5):  # the breaker opens after five consecutive failures
        _sync(d)
    st = w.c.get("/api/account/capmesh/status", headers=d.h["admin"]).json()["registry"]
    assert st["breaker"] == "open"


def test_the_token_is_a_reference_only_and_never_stored_returned_or_audited(cmw):
    d, stub, _ = cmw
    w = d.w
    cur = w.c.get("/api/account/capmesh", headers=d.h["admin"]).json()
    reg = cur["registry"]
    assert reg["token_ref"] == "env:CC_TEST_CAPMESH_TOKEN" and cur["options"]["intervals"] == [30, 60, 120, 300, 900]
    base = {k: reg[k] for k in ("url", "capmesh_org", "mappings")}
    for bad in ({**base, "token_ref": TOKEN}, {**base, "token_ref": "env:X", "token": TOKEN}):
        r = w.c.put("/api/account/capmesh", headers=d.h["admin"], json={**bad, "expected_version": reg["version"]})
        assert r.status_code == 400 and r.json()["error"] == "token_must_be_reference"
    stale = w.c.put("/api/account/capmesh", headers=d.h["admin"],
                    json={**base, "token_ref": "env:CC_TEST_CAPMESH_TOKEN", "expected_version": reg["version"] - 1})
    assert stale.status_code == 409
    meta = w.c.put("/api/account/capmesh", headers=d.h["admin"],
                   json={**base, "url": "http://169.254.169.254", "token_ref": "env:A", "expected_version": reg["version"]})
    assert meta.status_code == 400 and meta.json()["error"] == "capmesh_url_refused"
    _sync(d)
    assert "Bearer " + TOKEN in stub.seen_auth, "the token is read from its reference at call time"
    with psycopg.connect(w.dsn) as conn:
        dump = " ".join(str(r) for r in conn.execute("SELECT * FROM cc_capmesh_registries").fetchall())
        dump += " ".join(str(r) for r in conn.execute("SELECT detail FROM cc_audit_log").fetchall())
    assert TOKEN not in dump
    assert TOKEN not in w.c.get("/api/account/capmesh/status", headers=d.h["admin"]).text


def test_tables_are_org_classified_and_a_workspace_erase_keeps_them(cmw):
    d, _stub, _ = cmw
    _sync(d)
    assert rls.TENANCY["cc_capmesh_registries"] == "org" and rls.TENANCY["cc_capmesh_assets"] == "org"
    assert "cc_capmesh_assets" not in workspace_erase._BY_WORKSPACE
    with psycopg.connect(d.w.dsn) as conn:
        workspace_erase.erase_workspace_data(conn, d.w.ws)
        assert conn.execute("SELECT COUNT(*) FROM cc_capmesh_assets").fetchone()[0] == 3
        catalog_store.ensure_schema(conn)  # idempotent
        conn.commit()


def test_a_department_admin_sees_only_their_department_and_never_the_configuration(cmw):
    d, _stub, _ = cmw
    w = d.w
    _sync(d)
    mine = w.c.get(f"/api/account/departments/{d.d1}/capmesh/capabilities", headers=d.h["dep"])
    assert mine.status_code == 200, mine.text
    assert sorted(c["name"] for c in mine.json()["capabilities"]) == ["review", "scanner"]
    assert w.c.get(f"/api/account/departments/{d.d2}/capmesh/capabilities", headers=d.h["dep"]).status_code == 403
    for method, path in (("GET", "/api/account/capmesh"), ("GET", "/api/account/capmesh/capabilities"),
                         ("POST", "/api/account/capmesh/sync"), ("GET", "/api/account/capmesh/status")):
        assert w.c.request(method, path, headers=d.h["dep"]).status_code == 403, path
    assert w.c.put("/api/account/capmesh", headers=d.h["dep"], json={}).status_code == 403
    assert w.c.get(f"/api/account/departments/{d.d2}/capmesh/capabilities", headers=d.h["nobody"]).status_code == 403
    org = w.c.get(f"/api/account/departments/{d.d2}/capmesh/capabilities", headers=d.h["admin"]).json()
    assert [c["name"] for c in org["capabilities"]] == ["ledger"]


def test_local_mode_answers_404(monkeypatch):
    from fastapi.testclient import TestClient
    from context_compiler.dashboard import server
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    app = server.create_app(None)
    assert app.state.capmesh_worker is None
    with TestClient(app) as c:
        assert c.get("/api/account/capmesh/status").status_code in (401, 403, 404)


def test_the_worker_follows_the_feed_when_enabled(cmw):
    d, stub, _ = cmw
    w = d.w
    reg = w.c.get("/api/account/capmesh", headers=d.h["admin"]).json()["registry"]
    body = {k: reg[k] for k in ("url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "mappings")}
    assert w.c.put("/api/account/capmesh", headers=d.h["admin"],
                   json={**body, "enabled": True, "expected_version": reg["version"]}).status_code == 200
    app_worker = w.app.state.capmesh_worker
    app_worker.stop()  # this test drives its own worker on the same database
    db = app_worker.get_db()
    worker = cm.CapmeshWorker(lambda: db, idle_s=0.05, wait_s=1)
    assert worker.step()["mode"] == "snapshot"
    stub.set_state("acme/security/review", "1.0.0", "suspended")
    t0 = time.time()
    out = worker.step()
    assert out["mode"] == "feed" and out["changed"] == 1 and time.time() - t0 < 5


# --- cross-process single flight and mapping relocation ---------------------------------------------------------

def _db(d):
    return d.w.app.state.capmesh_worker.get_db()


def _reg(w):
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT registry_id, org_id FROM cc_capmesh_registries").fetchone()


def _lock_free(w, registry):
    """True when the sync's advisory lock can be taken (and is then dropped) from a fresh session."""
    key = "capmesh-sync:" + registry
    with psycopg.connect(w.dsn, autocommit=True) as conn:
        got = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,)).fetchone()[0]
        if got:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (key,))
        return got


def test_overlapping_syncs_across_processes_answer_busy_and_release_the_lock(cmw, monkeypatch):
    import threading
    d, _stub, _ = cmw
    db, (registry, _org) = _db(d), _reg(d.w)
    # Two "processes": no shared in-process lock, so only the database lock can arbitrate.
    monkeypatch.setattr(cm, "_flight", lambda _r: threading.Lock())
    entered, release = threading.Event(), threading.Event()
    real_full = cm._full

    def slow_full(*a, **k):
        entered.set()
        assert release.wait(30)
        return real_full(*a, **k)

    monkeypatch.setattr(cm, "_full", slow_full)
    first = {}
    t = threading.Thread(target=lambda: first.update(cm.sync(db, manual=True, audit=False)))
    t.start()
    try:
        assert entered.wait(30)
        assert not _lock_free(d.w, registry)
        assert cm.sync(db, manual=True, audit=False) == {"outcome": "busy"}
    finally:
        release.set()
        t.join(60)
    assert first["outcome"] == "ok"
    assert _lock_free(d.w, registry)
    monkeypatch.setattr(cm, "_full", real_full)
    assert cm.sync(db, manual=True, audit=False)["outcome"] == "ok"


def test_a_lock_held_by_another_session_is_busy_and_released_after_an_error(cmw, monkeypatch):
    d, _stub, _ = cmw
    db, (registry, _org) = _db(d), _reg(d.w)
    key = "capmesh-sync:" + registry
    with psycopg.connect(d.w.dsn, autocommit=True) as other:  # another replica mid-sync
        assert other.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (key,)).fetchone()[0]
        assert cm.sync(db, manual=True, audit=False) == {"outcome": "busy"}
    real_full = cm._full

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(cm, "_full", boom)
    out = cm.sync(db, manual=True, audit=False)
    assert out["outcome"] == "error" and out["error_code"] == "capmesh_sync_failed"
    assert _lock_free(d.w, registry)
    monkeypatch.setattr(cm, "_full", real_full)
    assert cm.sync(db, manual=True, audit=False)["outcome"] == "ok"
    assert _lock_free(d.w, registry)


_CHILD = """
import json, os
from types import SimpleNamespace
from psycopg_pool import ConnectionPool
from context_compiler import capmesh_sync as cm
pool = ConnectionPool(os.environ["CC_LOCKTEST_DSN"], min_size=1, max_size=4)
out = cm.sync(SimpleNamespace(_pool=pool), manual=True, audit=False)
print("RESULT " + json.dumps({"outcome": out["outcome"]}), flush=True)
pool.close()
"""


def _spawn(dsn):
    """A real separate OS process with its own pool, syncing the one registry. The DSN travels in its environment only."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    env = dict(os.environ, CC_LOCKTEST_DSN=dsn, PYTHONPATH=str(Path(__file__).resolve().parent.parent))
    return subprocess.Popen([sys.executable, "-c", _CHILD], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True)


def _outcome(proc, timeout=90):
    out, err = proc.communicate(timeout=timeout)
    lines = [ln for ln in out.splitlines() if ln.startswith("RESULT ")]
    assert lines, "child produced no result (exit %s): %s" % (proc.returncode, err[-400:])
    import json
    return json.loads(lines[-1][7:])["outcome"]


def _until(cond, what, timeout=60, proc=None):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        assert proc is None or proc.poll() is None, "child exited early while waiting for " + what
        time.sleep(0.05)
    raise AssertionError("timed out waiting for " + what)


def _cm_state(w):
    with psycopg.connect(w.dsn) as conn:
        gen = conn.execute("SELECT generation FROM cc_capmesh_registries").fetchone()[0]
        rows = conn.execute("SELECT capmesh_name, version, state, digest FROM cc_capmesh_assets ORDER BY 1").fetchall()
    return gen, rows


def test_real_processes_overlap_one_ok_one_busy_and_a_stale_sync_never_overwrites(cmw):
    import threading
    d, stub, _ = cmw
    w, registry = d.w, _reg(d.w)[0]
    stub.gate = threading.Event()
    a = b = None
    try:
        a = _spawn(w.dsn)
        _until(lambda: stub.entered.is_set(), "process A inside the sync", proc=a)
        assert not _lock_free(w, registry)
        # CapMesh moves on while A's (older) snapshot reply is held: A must not leave its older view as the end state.
        stub.set_state("acme/security/scanner", "1.0.0", "suspended")
        stub.publish("acme/security/extra", "1.0.0", "skill", "skill")
        b = _spawn(w.dsn)
        assert _outcome(b) == "busy"
        assert stub.snapshots == 1  # B never reached CapMesh
    finally:
        stub.gate.set()
    assert _outcome(a) == "ok"
    assert _lock_free(w, registry)
    stub.gate = None
    # Next sync (a third process) picks up from A's cursor: the end state is the newest CapMesh state, nothing older.
    assert _outcome(_spawn(w.dsn)) == "ok"
    gen, rows = _cm_state(w)
    assert gen == stub.generation
    want = sorted((n, v, x["state"], x["digest"])
                  for (n, v), x in stub.versions.items() if n.startswith("acme/security/") and not n.endswith("/bot"))  # agents are not mapped
    got = sorted(r for r in rows if r[0].startswith("acme/security/"))
    assert got == want
    assert {r[0]: r[2] for r in rows}["acme/security/scanner"] == "suspended"
    # An identical rerun changes nothing (the single-run result).
    assert _outcome(_spawn(w.dsn)) == "ok"
    assert _cm_state(w) == (gen, rows)


def test_killing_the_lock_holding_process_mid_sync_releases_the_lock(cmw):
    import threading
    d, stub, _ = cmw
    w, registry = d.w, _reg(d.w)[0]
    stub.gate = threading.Event()
    a = _spawn(w.dsn)
    try:
        _until(lambda: stub.entered.is_set(), "process A inside the sync", proc=a)
        assert not _lock_free(w, registry)
        a.kill()  # TerminateProcess: no finally blocks, no unlock
        a.wait(30)
        _until(lambda: _lock_free(w, registry), "the dead process's lock to be released", timeout=60)
    finally:
        stub.gate.set()
        for p in (a,):
            with __import__("contextlib").suppress(Exception):
                p.communicate(timeout=10)
    stub.gate = None
    assert _outcome(_spawn(w.dsn)) == "ok"
    assert _cm_state(w)[0] == stub.generation
    assert _lock_free(w, registry)


def test_a_sync_that_raced_a_configuration_edit_is_dropped(cmw, monkeypatch):
    d, _stub, _ = cmw
    w, db = d.w, _db(d)
    real_full = cm._full

    def edit_then_full(conn_factory, row, http):
        with psycopg.connect(w.dsn) as c:  # an admin edit lands mid-sync and restarts the cursor
            c.execute("UPDATE cc_capmesh_registries SET version=version+1, generation=0")
            c.commit()
        return real_full(conn_factory, row, http)

    monkeypatch.setattr(cm, "_full", edit_then_full)
    assert cm.sync(db, manual=True, audit=False)["outcome"] == "superseded"
    with psycopg.connect(w.dsn) as conn:
        assert conn.execute("SELECT generation FROM cc_capmesh_registries").fetchone()[0] == 0


def _remap(d, capmesh_ns, namespace_id):
    reg = d.w.c.get("/api/account/capmesh", headers=d.h["admin"]).json()["registry"]
    body = {k: reg[k] for k in ("url", "token_ref", "capmesh_org", "interval_s", "max_stale_s", "enabled",
                               "allow_degraded", "mappings")}
    body["mappings"] = [{**m, "namespace_id": namespace_id} if m["capmesh_namespace"] == capmesh_ns else m
                        for m in body["mappings"]]
    body["expected_version"] = reg["version"]
    r = d.w.c.put("/api/account/capmesh", json=body, headers=d.h["admin"])
    assert r.status_code == 200, r.text


def _ns_of(w, name):
    with psycopg.connect(w.dsn) as conn:
        return conn.execute("SELECT namespace_id, created_by FROM cc_assets WHERE name=%s", (name,)).fetchone()


def test_moving_a_mapping_relocates_a_capmesh_created_asset(cmw):
    d, _stub, pay_ns = cmw
    w = d.w
    assert _sync(d)["relocated"] == 0
    assert _ns_of(w, "review")[0] == w.fin_ns
    scanner = _ns_of(w, "scanner")  # noqa: F841 - the namespace check below
    caps = w.c.get("/api/account/capmesh/capabilities", headers=d.h["admin"]).json()["capabilities"]
    url = f"/api/w/{w.ws}/applications/{d.app1}/use-list"
    view = w.c.get(url, headers=d.h["admin"]).json()
    assert w.c.put(url, headers=d.h["admin"], json={
        "expected_version": view["version"], "mode": "enforce",
        "add": [next(c["asset_id"] for c in caps if c["name"] == "scanner")]}).status_code == 200
    before = _app(d)[1]
    _remap(d, "security", pay_ns)
    out = _sync(d)
    assert out["outcome"] == "ok" and out["relocated"] == 2 and out["relocation_refused"] == 0
    assert _ns_of(w, "review")[0] == pay_ns and _ns_of(w, "scanner")[0] == pay_ns
    assert _app(d)[1] > before, "the applications holding it take a new configuration generation"
    with psycopg.connect(w.dsn) as conn:
        detail = [r[0] for r in conn.execute("SELECT detail FROM cc_audit_log WHERE action='capmesh_sync'").fetchall()]
    assert any("relocated=2" in x for x in detail) and not any("review" in x for x in detail)


def test_a_hand_adopted_asset_is_never_relocated(cmw):
    d, _stub, pay_ns = cmw
    w = d.w
    _sync(d)
    with psycopg.connect(w.dsn) as conn:
        conn.execute("UPDATE cc_assets SET created_by='admin-by-hand' WHERE name='ledger'")
        conn.commit()
    _remap(d, "payments", w.fin_ns)
    out = _sync(d)
    assert out["relocated"] == 0 and out["relocation_refused"] == 1
    assert _ns_of(w, "ledger")[0] == pay_ns


def test_a_cross_org_target_is_refused(cmw):
    d, _stub, pay_ns = cmw
    w = d.w
    _sync(d)
    with psycopg.connect(w.dsn) as conn:
        conn.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_other', 'Other')")
        cat = catalog_store.create_catalog(conn, "Foreign", "setup", "org_other")
        foreign = catalog_store.create_namespace(conn, cat, "Foreign", "setup")
        conn.execute("""UPDATE cc_capmesh_registries SET generation=0, version=version+1, mappings=
                        (SELECT jsonb_agg(CASE WHEN m->>'capmesh_namespace'='payments'
                                          THEN m || jsonb_build_object('namespace_id', %s::text) ELSE m END)
                         FROM jsonb_array_elements(mappings) m)""", (foreign,))
        conn.commit()
    out = _sync(d)
    assert out["relocated"] == 0 and out["relocation_refused"] == 1
    assert _ns_of(w, "ledger")[0] == pay_ns
