"""Extensions through the real app (scratch Postgres, never ccdb): admin only, off by default, install -> review -> enable per scope,
audit first, tamper refused, unsigned refused on a shared install, a risky extension needs a second approver, kill is live with the
flags off, an update that widens permissions is switched off until reviewed. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import ext_core as xc  # noqa: E402
from context_compiler import instance_settings as iset  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402
from _dash import auth, local_client, make_user, remote_client  # noqa: E402

PACK = {"schema": 1, "id": "acme.starter", "name": "Starter", "version": "1.0.0", "license": "MIT", "publisher": {"id": "acme", "name": "Acme"},
        "kind": "pack", "compat": {"context_compiler": ">=0.1 <1.0"}, "permissions": ["data.read:cost", "ui.widget"],
        "provides": {"connector_presets": [{"id": "hook", "label": "Hook", "kind": "alert_webhook", "config": {"url": "http://127.0.0.1:4318/h"}}]}}
REMOTE = {"schema": 1, "id": "acme.hec", "name": "HEC", "version": "1.0.0", "license": "MIT", "publisher": {"id": "acme", "name": "Acme"},
          "kind": "connector", "compat": {"context_compiler": ">=0.1 <1.0", "contract": 1},
          "permissions": ["connector.sink", "data.read:runs_metadata", "egress:hooks.example.com", "secret.ref:ACME_SECRET"],
          "remote": {"endpoint": "https://hooks.example.com/cc", "secret_ref": "env:ACME_SECRET"}}


def _prepare(monkeypatch, shared: bool):
    from context_compiler.metrics.postgres import SCHEMA_SQL
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    for n in iset.defs():
        monkeypatch.delenv(n, raising=False)
    for n in ("CC_FEATURES_SOLO_APPROVAL", "CC_EXT_ALLOW_UNSIGNED", "CC_EXT_TRUSTED_KEYS"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("CC_INSTALL_MODE", "shared" if shared else "local")
    iset.set_snapshot({})
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return SCHEMA_SQL


@pytest.fixture(params=["local", "shared"])
def world(request, monkeypatch):
    import psycopg
    shared = request.param == "shared"
    schema_sql = _prepare(monkeypatch, shared)
    with scratch_dsn("cc_test_ext") as dsn:
        with psycopg.connect(dsn) as conn:
            conn.execute(schema_sql)
            store.ensure_schema(conn)
            store.apply_r2_migration(conn, [("root", "admin", True)])
            conn.commit()
        app = server.create_app(dsn)
        a, b, v = make_user(app, Role.ADMIN), make_user(app, Role.ADMIN), make_user(app, Role.VIEWER)
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [(u.name, r, True) for u, r in ((a, Role.ADMIN), (b, Role.ADMIN), (v, Role.VIEWER))], complete=False)
            conn.commit()
        client = remote_client(app) if shared else local_client(app)
        yield SimpleNamespace(app=app, dsn=dsn, client=client, a=auth(a.token), b=auth(b.token), viewer=auth(v.token), shared=shared, psycopg=psycopg)
    iset.set_snapshot({})


def on(monkeypatch, remote=False):
    monkeypatch.setenv("CC_EXTENSIONS", "on")
    if remote:
        monkeypatch.setenv("CC_EXTENSIONS_REMOTE", "on")


def rows(w, sql, args=()):
    with w.psycopg.connect(w.dsn) as c:
        return c.execute(sql, args).fetchall()


def audit(w, action):
    return [json.loads(r[0] or "{}") for r in rows(w, "SELECT detail FROM cc_audit_log WHERE action = %s ORDER BY 1", (action,))]


def post(w, who, path, body=None):
    return w.client.post(path, json=body or {}, headers=who)


def sealed(manifest, files=None):
    return xc.op("seal", {"manifest": manifest, "files": files or {}})


def test_only_an_admin_reaches_the_routes(world, monkeypatch):
    w = world
    on(monkeypatch)
    for method, path in (("get", "/api/extensions"), ("get", "/api/extensions/provides"), ("post", "/api/extensions/install"),
                         ("post", "/api/extensions/validate"), ("post", "/api/extensions/acme.starter/enable"), ("post", "/api/extensions/acme.starter/kill")):
        r = getattr(w.client, method)(path, headers=w.viewer, **({"json": {}} if method == "post" else {}))
        assert r.status_code == 403, (path, r.status_code)
    assert w.client.get("/api/extensions").status_code in (401, 403)
    assert w.client.get("/api/extensions", headers=w.a).status_code == 200
    s = w.client.get("/api/extensions/schema", headers=w.viewer)
    assert s.status_code == 200 and s.json()["contract"] == 1, "the vocabulary is a read for every role"


def test_off_by_default_and_nothing_stored(world):
    w = world
    lst = w.client.get("/api/extensions", headers=w.a).json()
    assert lst["flags"] == {"extensions": False, "extensions_remote": False} and lst["extensions"] == []
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    assert r.status_code == 404 and r.json()["error"] == "feature_off"
    assert rows(w, "SELECT count(*) FROM cc_extensions")[0][0] == 0
    assert audit(w, "extension.install") == []


def test_install_review_enable_disable_remove_with_audit(world, monkeypatch):
    w = world
    on(monkeypatch)
    v = post(w, w.a, "/api/extensions/validate", {"manifest": sealed(PACK)}).json()
    assert v["ok"] and v["summary"]["risky"] is False and v["integrity"]["signature"] == "unsigned"
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    if w.shared:
        assert r.status_code == 409 and r.json()["error"] == "unsigned_refused_shared"
        monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
        r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    assert r.status_code == 200, r.text
    assert r.json()["extension"]["status"] == "installed" and "Unsigned" in r.json()["extension"]["label"]
    assert audit(w, "extension.install")[0]["hash"] == r.json()["extension"]["content_hash"]
    assert post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True}).json()["error"] == "not_reviewed"
    assert post(w, w.a, "/api/extensions/acme.starter/review").status_code == 200
    assert post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance"}).status_code == 422, "needs confirmation"
    e = post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True})
    assert e.status_code == 200 and e.json()["applied"] is True, e.text
    assert audit(w, "extension.enable")[0]["scope"] == "instance"
    lst = w.client.get("/api/extensions", headers=w.a).json()["extensions"][0]
    assert lst["status"] == "enabled" and lst["enabled"][0]["scope"] == "instance"
    prov = w.client.get("/api/extensions/provides", headers=w.a).json()
    assert prov["connector_presets"][0]["id"] == "hook" and prov["connector_presets"][0]["extension_id"] == "acme.starter"
    assert post(w, w.a, "/api/extensions/acme.starter/disable", {"scope": "all"}).json()["status"] == "disabled"
    assert w.client.get("/api/extensions/provides", headers=w.a).json()["connector_presets"] == []
    assert post(w, w.a, "/api/extensions/acme.starter/remove").json()["status"] == "removed"
    assert w.client.get("/api/extensions", headers=w.a).json()["extensions"] == []
    assert [d["after"] for d in audit(w, "extension.remove")] == ["removed"]


def test_tampered_manifest_and_invalid_manifest_refused(world, monkeypatch):
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    m = sealed(PACK)
    m["permissions"].append("ui.nav")  # widened after sealing: the content hash no longer matches
    r = post(w, w.a, "/api/extensions/install", {"manifest": m})
    assert r.status_code == 409 and r.json()["error"] == "integrity_failed"
    bad = copy.deepcopy(PACK)
    bad["remote"] = {}
    r = post(w, w.a, "/api/extensions/install", {"manifest": bad})
    assert r.status_code == 422 and r.json()["error"] == "invalid_manifest"
    assert rows(w, "SELECT count(*) FROM cc_extensions")[0][0] == 0
    # a stored manifest edited in the database is caught at enable (hash re-verified)
    assert post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)}).status_code == 200
    post(w, w.a, "/api/extensions/acme.starter/review")
    with w.psycopg.connect(w.dsn) as c:
        c.execute("UPDATE cc_extensions SET manifest = jsonb_set(manifest, '{permissions}', '[\"data.read:cost\",\"ui.widget\",\"ui.nav\"]')")
        c.commit()
    r = post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True})
    assert r.status_code == 409 and r.json()["error"] == "integrity_failed"


def test_remote_needs_its_own_flag_and_risky_needs_a_second_approver(world, monkeypatch):
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(REMOTE)})
    assert r.status_code == 409 and r.json()["error"] == "remote_feature_off"
    on(monkeypatch, remote=True)
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(REMOTE)})
    assert r.status_code == 200 and r.json()["extension"]["risky"] is True
    perms = {p["permission"]: p["risky"] for p in r.json()["extension"]["permissions"]}
    assert perms["egress:hooks.example.com"] is True and perms["data.read:runs_metadata"] is False
    post(w, w.a, "/api/extensions/acme.hec/review")
    e = post(w, w.a, "/api/extensions/acme.hec/enable", {"scope": "instance", "confirm": True})
    if not w.shared:
        assert e.status_code == 200, "a local single-user install: the confirmation is the approval"
        return
    assert e.status_code == 202 and e.json()["pending"] is True, e.text
    rid = e.json()["request"]["state_id"]
    assert post(w, w.a, "/api/extensions/acme.hec/enable", {"scope": "instance", "confirm": True}).status_code == 409, "one request at a time"
    me = post(w, w.a, f"/api/extensions/requests/{rid}/approve")
    assert me.status_code == 403 and me.json()["error"] == "self_approval"
    assert rows(w, "SELECT status FROM cc_extensions")[0][0] == "reviewed"
    ok = post(w, w.b, f"/api/extensions/requests/{rid}/approve")
    assert ok.status_code == 200 and ok.json()["applied"] is True, ok.text
    assert rows(w, "SELECT status FROM cc_extensions")[0][0] == "enabled"
    assert [a["actor"] for a in audit(w, "extension.approve")] and audit(w, "extension.request")[0]["permissions"]
    # reject path
    post(w, w.a, "/api/extensions/acme.hec/disable", {"scope": "all"})
    e2 = post(w, w.a, "/api/extensions/acme.hec/enable", {"scope": "org", "confirm": True})
    assert e2.status_code == 202
    rj = post(w, w.b, f"/api/extensions/requests/{e2.json()['request']['state_id']}/reject", {"note": "no"})
    assert rj.json()["request"]["state"] == "rejected"


def test_kill_is_live_even_with_the_flag_off(world, monkeypatch):
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    post(w, w.a, "/api/extensions/acme.starter/review")
    post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True})
    monkeypatch.setenv("CC_EXTENSIONS", "off")
    k = post(w, w.a, "/api/extensions/acme.starter/kill")
    assert k.status_code == 200 and k.json()["status"] == "killed"
    assert rows(w, "SELECT count(*) FROM cc_extension_state WHERE state = 'enabled'")[0][0] == 0
    assert w.client.get("/api/extensions/provides", headers=w.a).json()["connector_presets"] == []
    monkeypatch.setenv("CC_EXTENSIONS", "on")
    assert post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True}).json()["error"] == "killed"
    assert post(w, w.a, "/api/extensions/acme.starter/unkill").json()["status"] == "disabled"


def test_update_widening_switches_it_off_until_reviewed(world, monkeypatch):
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    post(w, w.a, "/api/extensions/acme.starter/review")
    post(w, w.a, "/api/extensions/acme.starter/enable", {"scope": "instance", "confirm": True})
    same = copy.deepcopy(PACK)
    same["version"] = "1.1.0"
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(same)})
    assert r.json()["updated"] is True and r.json()["extension"]["status"] == "enabled", "no new permission: it keeps its state"
    wide = copy.deepcopy(PACK)
    wide["version"] = "1.2.0"
    wide["permissions"].append("ui.nav")
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(wide)})
    assert r.json()["extension"]["status"] == "installed" and r.json()["decision"]["diff"]["added"] == ["ui.nav"]
    assert rows(w, "SELECT count(*) FROM cc_extension_state WHERE state = 'enabled'")[0][0] == 0
    old = copy.deepcopy(PACK)
    old["version"] = "0.9.0"
    assert post(w, w.a, "/api/extensions/install", {"manifest": sealed(old)}).json()["error"] == "version_not_newer"


def test_audit_first_refuses_when_the_audit_cannot_be_written(world, monkeypatch):
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    with w.psycopg.connect(w.dsn) as c:
        c.execute("ALTER TABLE cc_audit_log RENAME TO cc_audit_log_x")
        c.commit()
    r = post(w, w.a, "/api/extensions/install", {"manifest": sealed(PACK)})
    assert r.status_code == 503
    with w.psycopg.connect(w.dsn) as c:
        c.execute("ALTER TABLE cc_audit_log_x RENAME TO cc_audit_log")
        c.commit()
    assert rows(w, "SELECT count(*) FROM cc_extensions")[0][0] == 0, "not applied when the audit row could not be written"


def test_a_revoked_id_version_or_hash_is_never_installed_through_the_real_route(world, monkeypatch):
    """The install route asks the registry's revocation list (seed + last trusted remote) before anything is stored or audited."""
    from context_compiler import community_api
    w = world
    on(monkeypatch)
    monkeypatch.setenv("CC_EXT_ALLOW_UNSIGNED", "1")
    m = sealed(PACK)
    h = m["integrity"]["content_hash"]
    cases = [{"id": "acme.starter", "versions": None, "reason": "malware found"},
             {"id": "acme.starter", "versions": ">=1.0.0 <1.1.0", "reason": "bad range"},
             {"id": "acme.other", "content_hash": h, "reason": "wrong id never matches"},
             {"id": "acme.starter", "content_hash": h, "reason": "this exact content"}]
    monkeypatch.setitem(community_api._cache, "revoked", [cases[2]])
    ok = post(w, w.a, "/api/extensions/install", {"manifest": m})
    assert ok.status_code == 200, "an entry for another id does not block this one"
    post(w, w.a, "/api/extensions/acme.starter/remove")
    for entry in (cases[0], cases[1], cases[3]):
        monkeypatch.setitem(community_api._cache, "revoked", [entry])
        before = len(audit(w, "extension.install"))
        r = post(w, w.a, "/api/extensions/install", {"manifest": m})
        assert r.status_code == 409 and r.json()["error"] == "revoked" and entry["reason"] in r.json()["message"], r.text
        assert len(audit(w, "extension.install")) == before, "a revoked install writes no audit row and stores nothing"
    assert w.client.get("/api/extensions", headers=w.a).json()["extensions"] == []


def _seed_items():
    return xc.op("community_seed")["items"]


def test_shared_install_takes_the_bundled_seed_only_when_the_setting_is_on(world, monkeypatch):
    w = world
    on(monkeypatch, remote=True)
    items = _seed_items()
    assert len(items) == 6
    for it in items:
        r = post(w, w.a, "/api/extensions/install", {"manifest": it["manifest"]})
        if w.shared:
            assert r.status_code == 409 and r.json()["error"] == "unsigned_refused_shared", (it["id"], r.text)
        else:
            assert r.status_code == 200, "a local install never needed the setting"
            post(w, w.a, f"/api/extensions/{it['id']}/remove")
    if not w.shared:
        return
    monkeypatch.setenv("CC_EXT_TRUST_BUNDLED_SEED", "on")
    for it in items:
        r = post(w, w.a, "/api/extensions/install", {"manifest": it["manifest"]})
        assert r.status_code == 200, (it["id"], r.text)
    rows_ = audit(w, "extension.install")
    assert len(rows_) == 6 and all(d["bundled_seed_trust"] is True and d["signature"] == "unsigned" for d in rows_)
    # the review step of an installed seed item also passes the shared gate; an edited copy of a seed item does not
    assert post(w, w.a, f"/api/extensions/{items[0]['id']}/review").status_code == 200
    edited = json.loads(json.dumps(items[1]["manifest"]))
    edited["description"] = "changed after the seed was cut"
    edited = xc.op("seal", {"manifest": edited, "files": {}})
    post(w, w.a, f"/api/extensions/{items[1]['id']}/remove")
    r = post(w, w.a, "/api/extensions/install", {"manifest": edited})
    assert r.status_code == 409 and r.json()["error"] == "unsigned_refused_shared", "only the unchanged seed item is trusted"
    # a revoked seed item stays revoked whatever the setting
    from context_compiler import community_api
    monkeypatch.setitem(community_api._cache, "revoked", [{"id": items[2]["id"], "versions": None, "reason": "pulled"}])
    post(w, w.a, f"/api/extensions/{items[2]['id']}/remove")
    r = post(w, w.a, "/api/extensions/install", {"manifest": items[2]["manifest"]})
    assert r.status_code == 409 and r.json()["error"] == "revoked"
