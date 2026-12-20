"""Server cost of the Catalog Explorer's reads (slice 3 spec 9-10), on a scratch Postgres on loopback (never ccdb):
1 organization, 50 catalogs x 20 schemas = 1,000 schemas, 10,000 assets (10 per schema), shared mode, one workspace
bound to every catalog, a member with read on 10 catalogs (200 readable schemas) and an org admin. Per route and
principal: 20 warm-up calls, then 200 timed calls through FastAPI's TestClient. Prints p50 / p95; asserts the spec 10
targets (tree p95 <= 50 ms, node and asset p95 <= 30 ms, search p95 <= 100 ms) only with CC_PERF_GATES=1 (or the
older CC_PERF_GATE=1): they are targets until a baseline is recorded."""
from __future__ import annotations

import os
import time

import pytest
from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = [pytest.mark.perf, requires_postgres]
fastapi = pytest.importorskip("fastapi")

from _dash import auth, make_user, remote_client  # noqa: E402
from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import Role  # noqa: E402

GATE = os.environ.get("CC_PERF_GATES") == "1" or os.environ.get("CC_PERF_GATE") == "1"
CATALOGS, SCHEMAS, ASSETS = 50, 20, 10
WARM, CALLS = 20, 200
TARGET_MS = {"tree": 50, "node": 30, "asset": 30, "search": 100}


def _p(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * q))]


@pytest.fixture(scope="module")
def world():
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    mp = pytest.MonkeyPatch()
    with scratch_dsn("cc_explorer_perf") as dsn:
        try:
            cats, schemas, assets = [], [], []
            with psycopg.connect(dsn) as conn:
                conn.execute(SCHEMA_SQL)
                store.ensure_schema(conn)
                for c in range(CATALOGS):
                    cat = store.create_catalog(conn, f"Catalog {c:02d}", "setup")
                    cats.append(cat)
                    schemas += [store.create_namespace(conn, cat, f"Schema {c:02d}-{s:02d}", "setup")
                                for s in range(SCHEMAS)]
                kinds = store.ASSET_KINDS
                for i, ns in enumerate(schemas):
                    for a in range(ASSETS):
                        n = i * ASSETS + a
                        assets.append((f"asset_{n:016x}", ns, kinds[n % len(kinds)], f"{kinds[n % len(kinds)]}_{n:05d}",
                                       f"common asset number {n}"))
                with conn.cursor() as cur:
                    cur.executemany("""INSERT INTO cc_assets (asset_id, namespace_id, kind, name, description,
                                                              created_by) VALUES (%s, %s, %s, %s, %s, 'setup')""",
                                    assets)
                conn.commit()
            mp.setenv("CC_INSTALL_MODE", "shared")
            mp.setattr(server, "_proxy_status", lambda: {"reachable": False})
            app = server.create_app(dsn)
            users = {"member": make_user(app, Role.OPERATOR), "admin": make_user(app, Role.ADMIN)}
            with psycopg.connect(dsn) as conn:
                wstore.mirror_users(conn, [(users["member"].name, Role.OPERATOR, True),
                                           (users["admin"].name, Role.ADMIN, True)], complete=False)
                ws = wstore.create_workspace(conn, "Everything", "", [{"catalog": c, "access": "read_write"}
                                                                       for c in cats],
                                             None, [users["member"].name], [users["admin"].name], False, "setup")
                for c in cats[::5]:  # 10 catalogs: 200 readable schemas
                    store.set_grant(conn, users["member"].name, c, "read", "setup")
                conn.commit()
            # A schema and assets the member may read (catalog 0 is granted), one `prompt` and one `tool`.
            yield {"app": app, "users": users, "ws": ws, "schema": schemas[0],
                   "prompt": next(a[0] for a in assets if a[1] == schemas[0] and a[2] == "prompt"),
                   "tool": next(a[0] for a in assets if a[1] == schemas[0] and a[2] == "tool")}
        finally:
            mp.undo()


def _measure(c, headers, path, params=None):
    times = []
    for i in range(WARM + CALLS):
        t0 = time.perf_counter()
        r = c.get(path, headers=headers, params=params)
        if i >= WARM:
            times.append(time.perf_counter() - t0)
        assert r.status_code == 200, (path, r.status_code, r.text[:200])
    return r.json(), _p(times, 0.5) * 1e3, _p(times, 0.95) * 1e3


@pytest.mark.parametrize("who", ["member", "admin"])
def test_explorer_routes_meet_the_targets(world, who):
    w = world
    c = remote_client(w["app"])
    h = {**auth(w["users"][who].token), "X-CC-Workspace": w["ws"]}
    readable = 200 if who == "member" else CATALOGS * SCHEMAS
    rows, misses = [], []

    def run(label, target, path, params=None, check=None):
        body, p50, p95 = _measure(c, h, path, params)
        if check is not None:
            check(body)
        goal = f"target {TARGET_MS[target]} ms" if target else "no target: printed only"
        rows.append(f"  {label:<48} p50 {p50:6.2f} ms  p95 {p95:6.2f} ms  ({goal})")
        if target and p95 > TARGET_MS[target]:
            misses.append((label, round(p95, 2)))

    def tree_ok(b):
        ns = [n for n in b["nodes"] if n["kind"] == "namespace" and n["id"].startswith("ns_") and "Schema" in n["name"]]
        assert len(ns) == readable  # the member browses only below its 10 granted catalogs

    run("GET /api/catalog/tree (1,000 schemas)", "tree", "/api/catalog/tree", check=tree_ok)
    run("GET /api/catalog/nodes/{schema}", "node", f"/api/catalog/nodes/{w['schema']}",
        check=lambda b: b["readable"] is True and len(b["assets"]) == ASSETS)
    # the organization page: one summary row per readable schema below it (Rust's one-pass ws_visible(read)); spec 10
    # sets no target for it (its summary queries grow with the readable schemas), so it is printed only
    run("GET /api/catalog/nodes/org_default", None, "/api/catalog/nodes/org_default",
        check=lambda b: len(b["child_summaries"]) == readable)
    run("GET /api/catalog/assets/{prompt}", "asset", f"/api/catalog/assets/{w['prompt']}",
        check=lambda b: b["asset"]["kind"] == "prompt")
    run("GET /api/catalog/assets/{tool}", "asset", f"/api/catalog/assets/{w['tool']}",
        check=lambda b: b["asset"]["kind"] == "tool" and b["tool_access"] is not None)
    run("GET /api/catalog/search q=common (10,000 assets)", "search", "/api/catalog/search", {"q": "common"},
        check=lambda b: len(b["assets"]) == 20 and b["truncated"] is True)
    run("GET /api/catalog/search q=prompt_00005 (rare)", "search", "/api/catalog/search", {"q": "prompt_00005"},
        check=lambda b: [a["name"] for a in b["assets"]] == ["prompt_00005"])
    run("GET /api/catalog/search q=common kind=tool", "search", "/api/catalog/search", {"q": "common", "kind": "tool"},
        check=lambda b: b["assets"] and all(a["kind"] == "tool" for a in b["assets"]))
    print(f"\nexplorer server routes, {who} ({readable} readable schemas), {CALLS} calls after {WARM} warm-ups:")
    print("\n".join(rows))
    if GATE:
        assert not misses, misses
