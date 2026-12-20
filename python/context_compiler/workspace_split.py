"""Split a workspace by client (`context-compiler workspaces split-by-client`, `/api/account/split-by-client/*`).

Thin: Rust decides everything (`cc_policy::split_workspaces`: client classes, what to create and move, refusals, the manifest check).
This module gathers facts with grouped queries, runs the moves in the CALLER'S transaction (nothing here commits), and writes the
manifest. Spec: docs/superpowers/specs/2026-11-23-split-workspaces-by-client.md.

Mechanism: re-point, never copy. The run -> workspace link is `cc_run_workspaces.workspace_id`; every other table that carries a
workspace of its own for a run (TABLES below) is re-pointed with the same ids. Every UPDATE ... RETURNING yields the exact keys of the rows
it moved, which are the undo manifest. Never run against a database that was not named on purpose: the CLI talks only to `--dsn`.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

from context_compiler import _core

ACTOR = "split-by-client"
SOURCE = "ws_default"


class SplitError(ValueError):
    """Refused or failed; `code` is a short stable word, `reason` says why."""

    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code, self.reason = code, reason


# name, scope ("roots": the attributed run rows; "fam": them and their descendants), key expression (what RETURNING gives and the
# manifest stores), key match (WHERE on the manifest's keys), where (the rows to move, %(ids)s the run ids, %(src)s / %(dst)s the workspaces),
# the column that changes. `t` is the table's alias.
TABLES = (
    {"name": "cc_run_workspaces", "scope": "roots", "key": "t.run_id::text", "match": "t.run_id = ANY(%(keys)s::uuid[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s", "col": "workspace_id", "side": "ws"},
    {"name": "cc_run_namespaces", "scope": "roots", "key": "t.run_id::text", "match": "t.run_id = ANY(%(keys)s::uuid[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.namespace_id = %(src_ns)s", "col": "namespace_id", "side": "ns"},
    {"name": "cc_run_agents", "scope": "fam", "key": "t.run_id::text || '|' || t.agent_name",
     "match": "t.run_id::text || '|' || t.agent_name = ANY(%(keys)s::text[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s", "col": "workspace_id", "side": "ws"},
    {"name": "cc_guard_event_workspaces", "scope": "fam", "key": "t.request_id::text", "match": "t.request_id = ANY(%(keys)s::uuid[])",
     "where": "t.request_id IN (SELECT e.request_id FROM cc_guard_events e WHERE e.run_id = ANY(%(ids)s::uuid[])) AND t.workspace_id = %(src)s",
     "col": "workspace_id", "side": "ws"},
    {"name": "cc_tool_access_decisions", "scope": "fam", "key": "t.id::text", "match": "t.id = ANY(%(keys)s::bigint[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s", "col": "workspace_id", "side": "ws"},
    {"name": "cc_embedded_content", "scope": "fam", "key": "t.request_id::text || '|' || t.seq",
     "match": "t.request_id::text || '|' || t.seq = ANY(%(keys)s::text[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s", "col": "workspace_id", "side": "ws"},
    {"name": "cc_context_manifest", "scope": "fam", "key": "t.request_id::text", "match": "t.request_id = ANY(%(keys)s::uuid[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s", "col": "workspace_id", "side": "ws"},
    {"name": "cc_response_chain", "scope": "fam", "key": "encode(t.response_hash, 'hex')",
     "match": "encode(t.response_hash, 'hex') = ANY(%(keys)s::text[])",
     "where": "t.run_id = ANY(%(ids)s::uuid[]) AND t.workspace_id = %(src)s AND NOT EXISTS (SELECT 1 FROM cc_response_chain x "
              "WHERE x.workspace_id = %(dst)s AND x.response_hash = t.response_hash)", "col": "workspace_id", "side": "ws"},
)


def _has_table(conn: Any, name: str) -> bool:
    return bool(conn.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0])


def _has_col(conn: Any, table: str, col: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                             "AND table_name = %s AND column_name = %s", (table, col)).fetchone())


def _privacy_mode(conn: Any, ws: str) -> str:
    from context_compiler import privacy_stage
    try:
        return privacy_stage.of(conn, ws).mode
    except Exception:  # noqa: BLE001 - unknown: fail closed
        return "pseudonymised_controlled"


# -- facts ------------------------------------------------------------------------------------------------------------

def _source_rows(conn: Any, source: str) -> tuple:
    """`(rows, sample_runs)`: `rows` = `{run_id: (parent_id or None, client, path)}` of the source's attributed runs that are not the
    sample's; `sample_runs` how many are."""
    path = "COALESCE(r.path, '')" if _has_col(conn, "cc_runs", "path") else "''"
    sample = ("EXISTS (SELECT 1 FROM cc_sample_rows s WHERE s.kind = 'run' AND s.ref_id = rw.run_id::text)"
              if _has_table(conn, "cc_sample_rows") else "FALSE")
    rows, n_sample = {}, 0
    for rid, parent, client, p, is_sample in conn.execute(
            f"SELECT rw.run_id::text, r.parent_run_id::text, COALESCE(r.client, ''), {path}, {sample} "
            "FROM cc_run_workspaces rw JOIN cc_runs r ON r.run_id = rw.run_id WHERE rw.workspace_id = %s", (source,)):
        if is_sample or client == "sample":
            n_sample += 1
            continue
        rows[rid] = (parent, client, p)
    return rows, n_sample


def _tops(rows: dict) -> dict:
    """`{run_id: (client, path)}` of each row's TOP row (the family's root among the source's rows): a family is classified once."""
    out: dict = {}
    for rid in rows:
        cur, seen = rid, set()
        while rows[cur][0] in rows and cur not in seen:
            seen.add(cur)
            cur = rows[cur][0]
        out[rid] = (rows[cur][1], rows[cur][2])
    return out


def _family(conn: Any, source: str, ids: list) -> list:
    """The ids and every descendant that is not attributed to another workspace."""
    if not ids:
        return []
    more = [r for (r,) in conn.execute(
        "WITH RECURSIVE d AS (SELECT run_id FROM cc_runs WHERE parent_run_id = ANY(%(ids)s::uuid[]) "
        "UNION SELECT r.run_id FROM cc_runs r JOIN d ON r.parent_run_id = d.run_id) "
        "SELECT d.run_id::text FROM d WHERE NOT EXISTS (SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = d.run_id AND w.workspace_id <> %(src)s)",
        {"ids": ids, "src": source})]
    return sorted(set(ids) | set(more))


def _source_ns(conn: Any, source: str) -> Optional[str]:
    row = conn.execute("SELECT runs_schema_id FROM cc_workspaces WHERE workspace_id = %s", (source,)).fetchone()
    return row[0] if row else None


def _args(src: str, dst: str, src_ns: Optional[str], dst_ns: Optional[str], ids: list, fam: list, scope: str) -> dict:
    return {"src": src, "dst": dst or "", "src_ns": src_ns or "", "dst_ns": dst_ns or "", "ids": ids if scope == "roots" else fam}


def table_counts(conn: Any, src: str, ids: list, fam: list, src_ns: Optional[str], dst: str = "") -> dict:
    """`{table: rows that would move}` for the run ids (and their families); tables missing from this install are left out."""
    out = {}
    for t in TABLES:
        if not _has_table(conn, t["name"]):
            continue
        n = conn.execute(f"SELECT COUNT(*) FROM {t['name']} t WHERE {t['where']}",  # noqa: S608 - fixed table list
                         _args(src, dst, src_ns, None, ids, fam, t["scope"])).fetchone()[0]
        out[t["name"]] = int(n)
    return out


def _privacy_facts(conn: Any, wss: list) -> None:
    """Adds, to each workspace fact, what `--no-move` needs to decide (read only): the stored telemetry profile's state and validity, the
    effective content mode, whether a content-settings row exists, and the workspace's age in seconds."""
    from context_compiler import privacy_mode, telemetry_rules
    has = _has_table(conn, "cc_privacy_settings")
    floor, overrides = privacy_mode.read_settings(conn) if has else ("standard", {})
    rows = {s for (s,) in conn.execute("SELECT scope FROM cc_privacy_settings").fetchall()} if has else set()
    ages = dict(conn.execute("SELECT workspace_id, EXTRACT(EPOCH FROM (clock_timestamp() - created_at))::bigint FROM cc_workspaces").fetchall())
    for w in wss:
        try:
            state, prof = telemetry_rules.load_state(conn, w["id"])
            valid = state == "ok" and not telemetry_rules.validate(prof)
        except Exception:  # noqa: BLE001 - unknown: the plan refuses
            state, valid = "unreadable", False
        w.update(profile_state=state, profile_valid=bool(valid), content_mode=privacy_mode.effective(floor, overrides, w["id"]),
                 content_row=w["id"] in rows, age_s=int(ages.get(w["id"]) or 0))


def facts(conn: Any, source: str = SOURCE, move_history: bool = True) -> tuple:
    """`(facts for Rust, context)`; the context keeps the id lists so apply does not read them twice. With `move_history` False the
    per-table counts are skipped (nothing moves) and the privacy facts are added. The existing client mappings are always passed."""
    rows, n_sample = _source_rows(conn, source)
    tops = _tops(rows)
    by_group: dict = {}
    for rid, g in tops.items():
        by_group.setdefault(g, []).append(rid)
    src_ns = _source_ns(conn, source)
    groups = []
    for (client, path), ids in sorted(by_group.items()):
        fam = _family(conn, source, ids)
        groups.append({"client": client, "path": path, "runs": len(ids), "tables": table_counts(conn, source, ids, fam, src_ns) if move_history else {}})
    wss = [{"id": i, "name": n, "status": s, "privacy_mode": _privacy_mode(conn, i)}
           for i, n, s in conn.execute("SELECT workspace_id, name, status FROM cc_workspaces ORDER BY workspace_id").fetchall()]
    out = {"source": source, "workspaces": wss, "groups": groups, "sample_runs": n_sample}
    if not move_history:
        _privacy_facts(conn, wss)
        out["move_history"] = False
    out["mappings"] = _mappings(conn)
    return out, {"by_group": by_group, "src_ns": src_ns}


def _mappings(conn: Any) -> dict:
    """`{client profile: workspace id}`. A shared-mode tenant session has no access to the table (routing rows are never written there): `{}`."""
    if not _has_table(conn, "cc_client_profile_workspaces"):
        return {}
    conn.execute("SAVEPOINT cc_split_map")
    try:
        got = {c: w for c, w in conn.execute("SELECT client_profile, workspace_id FROM cc_client_profile_workspaces").fetchall()}
        conn.execute("RELEASE SAVEPOINT cc_split_map")
        return got
    except Exception:  # noqa: BLE001 - not readable here
        conn.execute("ROLLBACK TO SAVEPOINT cc_split_map")
        return {}


def plan(conn: Any, source: str = SOURCE, move_history: bool = True) -> dict:
    """The dry run: Rust's plan over the facts. Reads only (the caller rolls back)."""
    f, _ = facts(conn, source, move_history)
    return json.loads(_core.split_workspaces_plan_json(json.dumps(f)))


def check_manifest(m: Any) -> dict:
    return json.loads(_core.split_workspaces_manifest_check_json(json.dumps(m)))


# -- apply ------------------------------------------------------------------------------------------------------------

def _audit(conn: Any, actor: str, action: str, new: dict) -> None:
    from context_compiler import cost_store
    cost_store._audit(conn, actor, action, "split-by-client", None, new)


def _create_workspace(conn: Any, source: str, c: dict, actor: str) -> dict:
    """A catalog, a `Runs` namespace and the workspace in the source's department (the onboarding path's recipe)."""
    import secrets
    from context_compiler import catalog, catalog_store, department_store
    from context_compiler import workspace_store as wstore
    cid = catalog_store.create_catalog(conn, c["name"][:104] + " " + secrets.token_hex(4), actor, catalog.ORG_DEFAULT)
    ns = catalog_store.create_namespace(conn, cid, "Runs", actor)
    dept = (department_store.mapping(conn, source) or {}).get("department_id") or department_store.default_department(conn, catalog.ORG_DEFAULT)
    wid = wstore.create_workspace(conn, c["name"], c["description"], [{"catalog": cid, "access": "read_write"}], ns, [], [], False, actor,
                                  department_id=dept)
    # The source's people keep seeing their runs: every member of the source is a member here with the same role, and may read the runs
    # schema (a new workspace with nobody in it would hide the moved runs from the person who ran them).
    members = conn.execute("SELECT principal_id, ws_role FROM cc_workspace_members WHERE workspace_id = %s ORDER BY 1", (source,)).fetchall()
    for pid, role in members:
        wstore._insert_member(conn, wid, pid, role, actor)
        catalog_store.set_grant(conn, pid, ns, "read", actor)
    out = {"key": c["key"], "name": c["name"], "workspace_id": wid, "catalog_id": cid, "namespace_id": ns, "members": [m[0] for m in members]}
    if c.get("privacy"):
        out["privacy"] = _inherit_privacy(conn, source, wid, c["privacy"], actor)
    return out


def _inherit_privacy(conn: Any, source: str, wid: str, spec: dict, actor: str) -> dict:
    """Give the new workspace the source's privacy in the same transaction that creates it, so it is committed before any traffic can reach
    it: the stored telemetry profile (mode, retention, epoch, group floor, recipients, rules: the whole object, validated by Rust and
    audited like any profile save) and the content-settings row (content mode, capture flags, store content, debug logs). The pseudonym KEY
    is not stored anywhere: it is derived per workspace from the installation secret and the workspace id
    (`cc_telemetry::keys::derive_key`), so the new workspace has its own and nothing is copied. Both are then read back the way the
    proxy reads them; any difference raises (the caller's transaction is rolled back)."""
    from context_compiler import privacy_mode, privacy_stage, telemetry_rules
    rec = {"telemetry_profile": False, "content_row": False}
    if spec.get("copy_telemetry_profile"):
        prof = telemetry_rules.load(conn, source)
        errs = telemetry_rules.save(conn, wid, prof, actor) if prof else ["no profile"]
        if errs:
            raise SplitError("privacy_unreproducible", f"the privacy profile of {source} could not be stored for a new workspace ({errs[0]}); nothing was changed")
        if telemetry_rules.digest(telemetry_rules.load(conn, wid)) != telemetry_rules.digest(prof):
            raise SplitError("privacy_unreproducible", "the stored profile of a new workspace differs from the source's; nothing was changed")
        rec["telemetry_profile"] = True
    if spec.get("copy_content_settings"):
        cols = [c for (c,) in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
                                           "AND table_name = 'cc_privacy_settings' ORDER BY ordinal_position").fetchall()
                if c not in ("scope", "updated_at", "updated_by")]
        names = ", ".join(cols)
        conn.execute(f"INSERT INTO cc_privacy_settings (scope, {names}, updated_by) SELECT %s, {names}, %s FROM cc_privacy_settings "  # noqa: S608 - names from the catalog
                     "WHERE scope = %s ON CONFLICT (scope) DO NOTHING", (wid, actor[:255], source))
        rec["content_row"] = True
    a, b = privacy_stage.of(conn, source), privacy_stage.of(conn, wid)
    has = _has_table(conn, "cc_privacy_settings")
    floor, overrides = privacy_mode.read_settings(conn) if has else ("standard", {})
    if a != b or privacy_mode.effective(floor, overrides, source) != privacy_mode.effective(floor, overrides, wid):
        raise SplitError("privacy_unreproducible", "a new workspace did not read back with the source's privacy; nothing was changed")
    return rec


def _drop_privacy(conn: Any, wid: str, rec: dict) -> None:
    """Undo of `_inherit_privacy` for a workspace that was removed: its settings rows go with it."""
    if rec.get("content_row") and _has_table(conn, "cc_privacy_settings"):
        conn.execute("DELETE FROM cc_privacy_settings WHERE scope = %s", (wid,))
    if rec.get("telemetry_profile"):
        conn.execute("DELETE FROM cc_workspace_settings WHERE workspace_id = %s", (wid,))


def apply(conn: Any, source: str = SOURCE, actor: str = ACTOR, mode: str = "local", move_history: bool = True) -> dict:
    """Run the plan in the caller's transaction (the caller commits, after it has written the manifest). Returns `{"action": "noop"}` or
    `{"action": "applied", "plan", "manifest", "moved": {key: {table: n}}}`. Raises SplitError when refused or a count differs from the plan."""
    f, ctx = facts(conn, source, move_history)
    p = json.loads(_core.split_workspaces_plan_json(json.dumps(f)))
    if not p["ok"]:
        raise SplitError(p["refused"]["code"], p["refused"]["reason"])
    if p["noop"]:
        return {"action": "noop", "plan": p}
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('split-by-client', 0))")
    if not move_history:
        return _apply_no_move(conn, source, actor, mode, p)
    made: dict = {}
    created = []
    for c in p["create"]:
        w = _create_workspace(conn, source, c, actor)
        made[c["key"]] = w
        created.append(w)
    src_ns = ctx["src_ns"]
    moved_log, moved_counts, copied_agents = [], {}, {}
    for mv in p["moves"]:
        key = mv["key"]
        dst = mv["workspace_id"] or made[key]["workspace_id"]
        dst_ns = (conn.execute("SELECT runs_schema_id FROM cc_workspaces WHERE workspace_id = %s", (dst,)).fetchone() or [None])[0]
        pairs = {(m["client"], m["path"]) for m in mv["match"]}
        ids = sorted(r for g, rs in ctx["by_group"].items() if g in pairs for r in rs)
        fam = _family(conn, source, ids)
        entry = {"key": key, "target": dst, "target_name": mv["name"], "target_ns": dst_ns, "source_ns": src_ns, "runs": ids, "rows": {}}
        counts = {}
        for t in TABLES:
            if not _has_table(conn, t["name"]):
                continue
            if t["name"] == "cc_run_namespaces" and (not src_ns or not dst_ns):
                continue
            sets = f"{t['col']} = %(dst_ns)s" if t["side"] == "ns" else f"{t['col']} = %(dst)s"
            got = [r for (r,) in conn.execute(
                f"UPDATE {t['name']} t SET {sets} WHERE {t['where']} RETURNING {t['key']}",  # noqa: S608 - fixed table list
                _args(source, dst, src_ns, dst_ns, ids, fam, t["scope"]))]
            counts[t["name"]] = len(got)
            if got:
                entry["rows"][t["name"]] = sorted(got)
        # the plan's counts are the contract: a different number means the data moved under us, so nothing is kept
        for tname, n in (mv.get("tables") or {}).items():
            if tname in counts and counts[tname] != n and tname != "cc_response_chain":
                raise SplitError("count_mismatch", f"{tname}: planned {n} rows for {key}, moved {counts[tname]}; nothing was changed")
        if counts.get("cc_run_workspaces", 0) != len(ids):
            raise SplitError("count_mismatch", f"{key}: planned {len(ids)} runs, moved {counts.get('cc_run_workspaces', 0)}; nothing was changed")
        names = sorted({r.split("|", 1)[1] for r in entry["rows"].get("cc_run_agents", [])})
        copied = []
        if names and _has_table(conn, "cc_agents"):
            # the accountable owner person travels with the copy (an install without the column keeps the free-text owner only)
            oc = ", owner_principal_id" if _has_col(conn, "cc_agents", "owner_principal_id") else ""
            copied = [n for (n,) in conn.execute(
                f"INSERT INTO cc_agents (workspace_id, name, owner, model, tools, created_by{oc}) "  # noqa: S608 - fixed column list
                f"SELECT %s, name, owner, model, tools, %s{oc} FROM cc_agents WHERE workspace_id = %s AND name = ANY(%s) "
                "ON CONFLICT DO NOTHING RETURNING name", (dst, ACTOR, source, names))]
        entry["agents_copied"] = sorted(copied)
        moved_log.append(entry)
        moved_counts[key] = counts
    routes = []
    if mode != "shared" and p["routes"]:
        routes = _write_routes(conn, p, made, moved_log, actor)
    manifest = {"version": 1, "kind": "split-by-client", "source": source, "actor": actor, "created": created, "moved": moved_log, "routes": routes}
    _audit(conn, actor, "workspaces.split_by_client",
           {"source": source, "created": [c["workspace_id"] for c in created],
            "moved": {k: {"runs": len(e["runs"]), "rows": {t: len(r) for t, r in e["rows"].items()}} for k, e in zip(moved_counts, moved_log)},
            "routes": routes})
    return {"action": "applied", "plan": p, "manifest": manifest, "moved": moved_counts}


def _apply_no_move(conn: Any, source: str, actor: str, mode: str, p: dict) -> dict:
    """`--no-move`: the workspaces (with the source's privacy), then the routes that are ready; no run and no per-run row is touched.
    A route to a workspace younger than the settle time is NOT written (`routes_pending`, `wait_s`): the proxy reads privacy profiles from a
    snapshot polled every 15 s and treats a workspace missing from it as Standard, so routing waits until the profile is surely seen.
    Run the same apply again after `wait_s`; it writes the routes (and nothing else)."""
    made, created = {}, []
    for c in p["create"]:
        w = _create_workspace(conn, source, c, actor)
        made[c["key"]] = w
        created.append(w)
    routes = _write_routes(conn, p, made, [], actor) if mode != "shared" else []
    pending = [r for r in p["routes"] if r["action"] == "write_later"] if mode != "shared" else []
    wait_s = max([int(r["wait_s"]) for r in pending] or [0])
    if not created and not routes:
        if pending:
            return {"action": "waiting", "plan": p, "wait_s": wait_s, "routes_pending": pending}
        return {"action": "noop", "plan": p}
    manifest = {"version": 1, "kind": "split-by-client", "source": source, "actor": actor, "move_history": False,
                "created": created, "moved": [], "routes": routes}
    done = {x["client_profile"] for x in routes}
    _audit(conn, actor, "workspaces.split_by_client" if created else "workspaces.split_by_client_routes",
           {"source": source, "move_history": False, "created": [c["workspace_id"] for c in created],
            "privacy": {c["workspace_id"]: c["privacy"] for c in created}, "routes": routes})
    return {"action": "applied", "plan": p, "manifest": manifest, "moved": {}, "wait_s": wait_s,
            "routes_pending": [r for r in pending if r["client_profile"] not in done]}


def merge_manifests(old: Optional[dict], new: dict) -> dict:
    """Combine the manifests of the passes of one `--no-move` apply (workspaces first, routes a little later) into one undo manifest."""
    if not old or old.get("kind") != "split-by-client" or old.get("source") != new.get("source") or old.get("move_history") is not False:
        return new
    seen = {c["workspace_id"] for c in old.get("created") or []}
    return {**old, "created": (old.get("created") or []) + [c for c in new.get("created") or [] if c["workspace_id"] not in seen],
            "routes": (old.get("routes") or []) + [r for r in new.get("routes") or [] if r not in (old.get("routes") or [])]}


def _write_routes(conn: Any, p: dict, made: dict, moved_log: list, actor: str) -> list:
    """The routing for NEW traffic: the existing client-profile mapping (`local_attribution`), never overwriting one an admin set."""
    from context_compiler import client_profiles, local_attribution as la
    la.ensure_schema(conn)
    clients = sorted(client_profiles.effective().get("clients", {}))
    ids = {m["key"]: m["target"] for m in moved_log}
    ids.update({k: w["workspace_id"] for k, w in made.items()})
    out = []
    for r in p["routes"]:
        if r.get("action", "write") != "write":
            continue
        ws = ids.get(r["target_key"]) or _by_name(conn, r["target_name"])
        if not ws or conn.execute("SELECT 1 FROM cc_client_profile_workspaces WHERE client_profile = %s", (r["client_profile"],)).fetchone():
            continue
        la.set_mapping(conn, r["client_profile"], ws, clients, actor)
        out.append({"client_profile": r["client_profile"], "workspace_id": ws})
    return out


def _by_name(conn: Any, name: str) -> Optional[str]:
    row = conn.execute("SELECT workspace_id FROM cc_workspaces WHERE name = %s AND status = 'active'", (name,)).fetchone()
    return row[0] if row else None


# -- undo -------------------------------------------------------------------------------------------------------------

def undo(conn: Any, manifest: dict, actor: str = ACTOR) -> dict:
    """Restore the manifest's rows to the source, in the caller's transaction. Only rows still where the apply left them move back (a row
    moved on since is left and counted in `skipped`); an empty created workspace is removed; a mapping is removed only while it still
    points at the created workspace. Idempotent."""
    chk = check_manifest(manifest)
    if not chk["ok"]:
        raise SplitError("bad_manifest", chk["reason"])
    src = manifest["source"]
    restored: dict = {}
    skipped: dict = {}
    for e in manifest["moved"]:
        dst = e["target"]
        for t in TABLES:
            keys = (e.get("rows") or {}).get(t["name"])
            if not keys or not _has_table(conn, t["name"]):
                continue
            if t["side"] == "ns":
                sets, cur, back = "namespace_id = %(src_ns)s", "t.namespace_id = %(dst_ns)s", {"src_ns": e["source_ns"], "dst_ns": e["target_ns"]}
            else:
                sets, cur, back = "workspace_id = %(src)s", "t.workspace_id = %(dst)s", {"src": src, "dst": dst}
            n = conn.execute(f"UPDATE {t['name']} t SET {sets} WHERE {t['match']} AND {cur}",  # noqa: S608 - fixed table list
                             {"keys": keys, **back}).rowcount
            restored[t["name"]] = restored.get(t["name"], 0) + int(n or 0)
            skipped[t["name"]] = skipped.get(t["name"], 0) + len(keys) - int(n or 0)
        if e.get("agents_copied") and _has_table(conn, "cc_agents"):
            conn.execute("DELETE FROM cc_agents a WHERE a.workspace_id = %s AND a.name = ANY(%s) AND a.created_by = %s "
                         "AND NOT EXISTS (SELECT 1 FROM cc_run_agents g WHERE g.workspace_id = a.workspace_id AND g.agent_name = a.name)",
                         (dst, e["agents_copied"], ACTOR))
    removed_routes = 0
    for r in manifest.get("routes") or []:
        if _has_table(conn, "cc_client_profile_workspaces"):
            removed_routes += int(conn.execute("DELETE FROM cc_client_profile_workspaces WHERE client_profile = %s AND workspace_id = %s",
                                               (r["client_profile"], r["workspace_id"])).rowcount or 0)
    removed_ws, kept_ws = [], []
    for c in manifest.get("created") or []:
        if _remove_if_empty(conn, c, actor):
            removed_ws.append(c["workspace_id"])
        else:
            kept_ws.append(c["workspace_id"])
    _audit(conn, actor, "workspaces.split_by_client_undo",
           {"source": src, "restored": restored, "skipped": skipped, "routes_removed": removed_routes, "removed": removed_ws, "kept": kept_ws})
    return {"action": "undone", "restored": restored, "skipped": skipped, "routes_removed": removed_routes,
            "workspaces_removed": removed_ws, "workspaces_kept": kept_ws}


def _remove_if_empty(conn: Any, c: dict, actor: str) -> bool:
    """Remove a workspace this tool created, but only when nothing is attributed to it. A workspace that did not exist any more counts as removed."""
    from context_compiler import catalog_store as store
    from context_compiler import workspace_store as wstore
    wid = c["workspace_id"]
    if not conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (wid,)).fetchone():
        return True
    if conn.execute("SELECT 1 FROM cc_run_workspaces WHERE workspace_id = %s LIMIT 1", (wid,)).fetchone():
        return False
    conn.execute("SAVEPOINT cc_split_rm")
    try:
        # its privacy rows go first, while the session's scope still includes the workspace (a shared-mode tenant session may only delete its
        # own workspaces' rows); a failure below rolls this back with the rest, so a kept workspace keeps its privacy
        if c.get("privacy"):
            _drop_privacy(conn, wid, c["privacy"])
        wstore.update_workspace(conn, wid, actor, status="archived")
        wstore.delete_workspace(conn, wid, actor)
        for pid in c.get("members") or []:  # the read grants this tool gave the source's members on the runs namespace
            if c.get("namespace_id"):
                store.revoke_grant(conn, pid, c["namespace_id"])
        for node in (c.get("namespace_id"), c.get("catalog_id")):
            row = node and conn.execute("SELECT name FROM cc_namespaces WHERE namespace_id = %s UNION ALL "
                                        "SELECT name FROM cc_catalogs WHERE catalog_id = %s", (node, node)).fetchone()
            if row:
                store.delete_node(conn, node, row[0], actor)
        conn.execute("RELEASE SAVEPOINT cc_split_rm")
        return True
    except Exception:  # noqa: BLE001 - keep the workspace rather than fail the restore
        conn.execute("ROLLBACK TO SAVEPOINT cc_split_rm")
        return False


# -- the CLI ----------------------------------------------------------------------------------------------------------

def render(p: dict, out: Any) -> None:
    """The plan as text."""
    if not p["ok"]:
        out(f"refused ({p['refused']['code']}): {p['refused']['reason']}")
        return
    if p.get("move_history") is False:
        return _render_no_move(p, out)
    out(f"Split {p.get('source_name') or p['source']} by client")
    for c in p["create"]:
        out(f"  create workspace: {c['name']}")
    if not p["moves"]:
        out("  nothing to move")
    for m in p["moves"]:
        out(f"  move {m['runs']} run(s) to {m['name']}" + ("" if m["workspace_id"] else " (new)"))
        for t, n in sorted(m["tables"].items()):
            out(f"      {t}: {n}")
    out(f"  total runs: {p['totals']['runs']}")
    for t, n in sorted(p["totals"]["tables"].items()):
        out(f"    {t}: {n}")
    for left in p["left_in_source"]:
        out(f"  stays in the source: {left['runs']} run(s) of client '{left['client']}' path '{left['path']}'")
    for r in p["routes"]:
        out(f"  new traffic: client profile {r['client_profile']} -> {r['target_name']} (unless already mapped)")
    for r in p["risks"]:
        out(f"  note: {r}")
    out("  left in place: " + "; ".join(x["table"] for x in p["left_in_place"]))


def _render_no_move(p: dict, out: Any) -> None:
    src = p.get("source_name") or p["source"]
    inh = p["privacy_inherit"]
    out(f"Create the client workspaces and route new traffic only (history stays in {src})")
    for c in p["create"]:
        out(f"  create workspace: {c['name']} (department of {src}, same members and roles)")
    if not p["create"]:
        out("  the three workspaces already exist")
    out(f"  privacy inherited from {src}: telemetry mode {inh['telemetry_mode']}"
        + (" (profile copied: retention, epoch, group floor, recipients, rules)" if inh["copy_telemetry_profile"] else " (no stored profile)")
        + f"; content mode {inh['content_mode']}" + (" (settings row copied)" if inh["copy_content_settings"] else ""))
    out(f"  pseudonym key: {inh['pseudonym_key']}")
    for r in p["routes"]:
        what = {"keep": f"already mapped to {r['existing_workspace']}: kept", "write": "will be mapped now",
                "write_later": f"will be mapped {r['wait_s']} s after the workspace exists"}[r["action"]]
        out(f"  new traffic: client profile {r['client_profile']} -> {r['target_name']} ({what})")
    out(f"  history stays in {src}: {p['history_stays']['runs']} run(s) of these clients, 0 runs moved, no per-run row changed")
    out(f"  agents: {p['agents']}")
    for r in p["risks"]:
        out(f"  note: {r}")


def _write_manifest(path: str, manifest: dict) -> None:
    """Written and flushed to disk BEFORE the commit: when this fails the transaction is rolled back."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def run(args: Any, out: Any = print) -> int:
    """`workspaces split-by-client`: exit 0 done, 1 refused or failed, 2 usage."""
    dsn = (getattr(args, "dsn", None) or os.environ.get("CC_METRICS_DSN") or "").strip()
    if not dsn:
        out("workspaces split-by-client: name the database with --dsn or CC_METRICS_DSN")
        return 2
    chosen = [bool(getattr(args, "dry_run", False)), bool(getattr(args, "apply", False)), bool(getattr(args, "undo", None))]
    if sum(chosen) != 1:
        out("workspaces split-by-client: choose exactly one of --dry-run, --apply, --undo MANIFEST")
        return 2
    source = getattr(args, "source", None) or SOURCE
    move = not getattr(args, "no_move", False)
    manifest_path = getattr(args, "manifest", None)
    if args.apply and not manifest_path:
        out("workspaces split-by-client: --apply needs --manifest PATH (where the undo manifest is written)")
        return 2
    try:
        import psycopg
        conn = psycopg.connect(dsn)
    except Exception as e:  # noqa: BLE001 - driver text can carry the DSN
        out(f"workspaces split-by-client: the database could not be reached ({type(e).__name__})")
        return 1
    mode = "shared" if os.environ.get("CC_INSTALL_MODE", "") == "shared" else "local"
    try:
        if args.dry_run:
            p = plan(conn, source, move)
            conn.rollback()
            if getattr(args, "json", False):
                out(json.dumps(p, indent=1))
            else:
                render(p, out)
                out("dry run: nothing was written")
            return 0 if p["ok"] else 1
        if args.apply:
            return _apply_cli(conn, source, mode, move, manifest_path, bool(getattr(args, "no_wait", False)), out)
        with open(args.undo, encoding="utf-8") as fh:
            manifest = json.load(fh)
        res = undo(conn, manifest)
        conn.commit()
        out("undone: " + ", ".join(f"{t} {n}" for t, n in sorted(res["restored"].items())))
        if any(res["skipped"].values()):
            out("left where they are (moved on since): " + ", ".join(f"{t} {n}" for t, n in sorted(res["skipped"].items()) if n))
        return 0
    except SplitError as e:
        conn.rollback()
        out(f"workspaces split-by-client: {e.reason}")
        return 1
    except (OSError, ValueError) as e:
        conn.rollback()
        out(f"workspaces split-by-client: failed ({type(e).__name__}); nothing was committed")
        return 1
    except Exception as e:  # noqa: BLE001 - a fixed message; driver text can carry the DSN
        conn.rollback()
        out(f"workspaces split-by-client: failed ({type(e).__name__}); nothing was committed")
        return 1
    finally:
        conn.close()


def _read_manifest(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            m = json.load(fh)
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _sleep(seconds: float) -> None:
    import time
    time.sleep(seconds)


def _apply_cli(conn: Any, source: str, mode: str, move: bool, manifest_path: str, no_wait: bool, out: Any) -> int:
    """`--apply`. With `--no-move` the routes are written in a second, later pass (see `_apply_no_move`); the manifest is merged on disk
    before each commit, so an interrupted run still has an undo file for what was committed."""
    for _ in range(6):
        res = apply(conn, source, ACTOR, mode, move)
        if res["action"] == "noop":
            conn.rollback()
            out("nothing to do: the workspaces exist and no run of these clients is left in the source" if move
                else "nothing to do: the workspaces and the client routing already exist")
            return 0
        if res["action"] == "waiting":
            conn.rollback()
        else:
            m = res["manifest"] if move else merge_manifests(_read_manifest(manifest_path), res["manifest"])
            _write_manifest(manifest_path, m)
            conn.commit()
            out(f"applied: manifest written to {manifest_path}")
            for k, c in res["moved"].items():
                out(f"  {k}: " + ", ".join(f"{t} {n}" for t, n in sorted(c.items()) if n))
            for c in ([] if move else res["manifest"]["created"]):
                out(f"  created {c['name']} ({c['workspace_id']}); privacy copied: {c['privacy']}")
            for r in res["manifest"]["routes"]:
                out(f"  routed new {r['client_profile']} traffic to {r['workspace_id']}")
            out(f"undo with: context-compiler workspaces split-by-client --undo {manifest_path} --dsn ...")
            if move or not res.get("routes_pending"):
                return 0
        if no_wait:
            out(f"client routing is not on yet: run the same command again in {res['wait_s']} seconds")
            return 0
        wait = int(res["wait_s"]) + 2
        out(f"waiting {wait} s before routing new traffic (the proxy must have read the new workspaces' privacy settings)")
        _sleep(wait)
    out("workspaces split-by-client: client routing is still pending; run the same command again")
    return 1


def register(sub: Any) -> None:
    ws = sub.add_parser("workspaces", help="workspace tools")
    wsub = ws.add_subparsers(dest="workspaces_command", required=True)
    sp = wsub.add_parser("split-by-client", help="move a workspace's runs into one workspace per client (Claude Code, Codex, Embedded agents), "
                                                 "reversibly; new traffic follows the client routing")
    sp.add_argument("--source", default=SOURCE, help="the workspace to split (default ws_default)")
    sp.add_argument("--dsn", default=None, help="the database (default CC_METRICS_DSN)")
    sp.add_argument("--manifest", default=None, help="with --apply: where the undo manifest is written (before the commit)")
    sp.add_argument("--no-move", dest="no_move", action="store_true",
                    help="keep all history where it is (for a pseudonymised source): create the three workspaces with the source's privacy and route new traffic only")
    sp.add_argument("--no-wait", dest="no_wait", action="store_true",
                    help="with --apply --no-move: do not wait for the routing step; run the same command again after the printed seconds")
    sp.add_argument("--json", action="store_true", help="with --dry-run: print the plan as JSON")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="print the plan with counts; writes nothing")
    g.add_argument("--apply", action="store_true", help="do it, in one transaction")
    g.add_argument("--undo", metavar="MANIFEST", default=None, help="restore from a manifest file")
