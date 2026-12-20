"""C3 R3 connector store: connector rows, the connector-owned AQ catalog, the current mirror, the diff write, run
records and secret references. Owns the `-- C3 R3 connectors` tables of catalog_store.CATALOG_SCHEMA_SQL. Which rows to
add, change or remove is decided in Rust (`idp.mirror_diff`); this module only reads and writes rows. Secrets are
references (`env:CC_DBX_<NAME>` or `file:` inside CC_CONNECTOR_SECRETS_DIR), never values. The caller commits (and
rolls back on any exception: a failed apply_diff leaves a half-written transaction that must not be committed).

THE NODE SHAPE (shared by `current_mirror` and the sync's desired side, see `node_shape`): a node is a dict with
exactly the keys `source_full_name`, `source_type`, `owner`, `comment`, all strings. `source_type` is one of
NODE_TYPES with the matching number of name parts (`schema` 2, the rest 3). A schema is a AQ namespace named by its full
name (`<uc_catalog>.<uc_schema>`) in the connector's catalog; a table/view/volume/registered_model/function is a
`dataset` asset in the namespace of its first two name parts (a function is labelled `uc:function` by the sync; it is
never a `tool` asset, so the mirror never touches the LLM tool registry or tool filtering). Grants and labels are keyed by the node's
full name. A Unity Catalog `catalog` is not a node: a grant or label on a full name that is not a node of the
connector refuses the whole apply (`unknown_node`), so the sync must expand a catalog-level grant onto each schema
itself or drop it (a grant on the connector's single AQ catalog would reach every Unity Catalog catalog)."""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

from context_compiler import catalog, idp, idp_store
from context_compiler import catalog_store as cs
from context_compiler.catalog_store import CatalogWriteError, _bump
from context_compiler.workspace_store import withdraw

SECRET_ENV_PREFIX = "CC_DBX_"
SECRETS_DIR_ENV = "CC_CONNECTOR_SECRETS_DIR"
#: Optional: comma-separated host suffixes (each starting with '.') a connector host must end with.
ALLOWED_HOSTS_ENV = "CC_CONNECTOR_ALLOWED_HOSTS"
KINDS = ("databricks",)
STATUSES = ("never", "ok", "stale", "error")
#: source_type -> number of name parts and the AQ asset kind (None: the node is a namespace).
NODE_TYPES = {"schema": (2, None), "table": (3, "dataset"), "view": (3, "dataset"), "volume": (3, "dataset"),
              "registered_model": (3, "dataset"), "function": (3, "dataset")}
UNMATCHED_KINDS = ("user", "group", "service_principal")
NODE_KEYS = ("source_full_name", "source_type", "owner", "comment")
#: How many run records a connector keeps.
RUN_HISTORY = 200
_NAME_MAX = {"source_full_name": 512, "source_type": 32, "owner": 255, "comment": 500}
_UPDATABLE = ("name", "host", "client_id", "client_secret_ref", "enabled", "sync_interval_s", "sync_deadline_s")
#: The transaction-level form of connector_sync's per-connector advisory lock (the same key: a running sync's session
#: lock and a delete's transaction lock exclude each other).
SYNC_XACT_LOCK_SQL = "SELECT pg_try_advisory_xact_lock(hashtext('cc_connector_sync'), hashtext(%s))"


class ConnectorError(CatalogWriteError):
    """A connector write the store refuses; the message is safe to show (never a secret)."""


class ConnectorBusy(ConnectorError):
    """A sync of the connector is running (it holds the connector's lock); answered 409 `busy`."""

    def __init__(self) -> None:
        super().__init__("busy")


def secret_ref_allowed(ref: Any) -> bool:
    """`env:CC_DBX_<NAME>` or `file:PATH` inside CC_CONNECTOR_SECRETS_DIR (same rule as the OIDC client secret)."""
    return isinstance(ref, str) and len(ref) <= 512 and idp_store.secret_ref_valid(ref, SECRET_ENV_PREFIX,
                                                                                  SECRETS_DIR_ENV)


def resolve_secret(ref: Any) -> Optional[str]:
    """The secret value a reference names; None for an invalid reference or when unset. The stored reference is
    checked again here (symlinks resolved). Never log or return the value."""
    return idp_store.read_secret_ref(ref, SECRET_ENV_PREFIX, SECRETS_DIR_ENV)


def _host(host: Any) -> str:
    ok = False
    if isinstance(host, str) and len(host.strip()) <= 512:
        try:
            parts = urlsplit(host.strip())
            parts.port  # noqa: B018 - raises ValueError on a bad port
            ok = (parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password
                  and parts.path in ("", "/") and not parts.query and not parts.fragment)
        except ValueError:
            ok = False
    if not ok:
        raise ConnectorError("host must be an https:// URL of the workspace (no path, credentials or query)")
    from context_compiler.outbound_url import outbound_allowed
    if not outbound_allowed(host.strip(), https_only=True):  # F-01, F-07: a name that resolves to a refused address too
        raise ConnectorError("host must be a public https:// workspace address (no link-local or metadata host)")
    if not host_allowed(urlsplit(host.strip()).hostname or ""):
        raise ConnectorError(f"host is not in {ALLOWED_HOSTS_ENV}")
    return host.strip().rstrip("/")


def host_allowed(hostname: str) -> bool:
    """Whether the operator's ALLOWED_HOSTS_ENV (comma-separated host suffixes, each starting with '.', e.g.
    `.azuredatabricks.net,.cloud.databricks.com`) lets a connector point at `hostname`. Unset or empty: any https host
    (the trust model: an org admin may point a connector at any https host, and it can only send the client secret an
    operator provisioned as a reference). An entry without the leading dot is ignored; set with no valid entry, no
    host is allowed."""
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    if not raw.strip():
        return True
    suffixes = [e.strip().lower() for e in raw.split(",") if e.strip().startswith(".") and len(e.strip()) > 1]
    name = hostname.lower().rstrip(".")
    return any(name.endswith(s) for s in suffixes)


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or re.search(r"[\x00-\x1f\x7f]", value):
        raise ConnectorError(f"{field} must be 1-{limit} printable characters")
    return value.strip()


def _checked(field: str, value: Any) -> Any:
    if field == "name":
        return cs._name(value)
    if field == "host":
        return _host(value)
    if field == "client_id":
        return _text(value, "client_id", 255)
    if field == "client_secret_ref":
        if not secret_ref_allowed(value):
            raise ConnectorError(f"invalid client_secret_ref: use env:{SECRET_ENV_PREFIX}<NAME> or file:<path inside "
                                 f"{SECRETS_DIR_ENV}>")
        return value
    if field == "enabled":
        if not isinstance(value, bool):
            raise ConnectorError("enabled must be true or false")
        return value
    if field == "sync_deadline_s":
        if isinstance(value, bool) or not isinstance(value, int) or not 60 <= value <= 7200:
            raise ConnectorError("sync_deadline_s must be 60-7200")
        return value
    if isinstance(value, bool) or not isinstance(value, int) or not 60 <= value <= 86400:
        raise ConnectorError("sync_interval_s must be 60-86400")
    return value


_COLUMNS = ("connector_id, kind, name, host, client_id, client_secret_ref, catalog_id, enabled, sync_interval_s, "
            "status, last_sync_at, last_error_code, created_at, created_by, sync_deadline_s")


def _row(r: tuple) -> dict:
    return {"connector_id": r[0], "kind": r[1], "name": r[2], "host": r[3], "client_id": r[4],
            "client_secret_ref": r[5], "catalog_id": r[6], "enabled": r[7], "sync_interval_s": r[8], "status": r[9],
            "last_sync_at": r[10].isoformat() if r[10] else None, "last_error_code": r[11],
            "created_at": r[12].isoformat(), "created_by": r[13], "sync_deadline_s": r[14]}


def catalog_id_for(connector_id: str) -> str:
    """The connector's AQ catalog id: `cat_src_<connector_id>`."""
    return "cat_src_" + connector_id


def create_connector(conn: Any, name: str, host: str, client_id: str, client_secret_ref: str, actor: str) -> str:
    """Create a Databricks connector and its AQ catalog (named after the connector); returns the connector id. Bumps
    the catalog version once."""
    name = cs._name(name)
    host = _host(host)
    client_id = _text(client_id, "client_id", 255)
    if not secret_ref_allowed(client_secret_ref):
        raise ConnectorError(f"invalid client_secret_ref: use env:{SECRET_ENV_PREFIX}<NAME> or file:<path inside "
                             f"{SECRETS_DIR_ENV}>")
    if conn.execute("SELECT 1 FROM cc_connectors WHERE name = %s", (name,)).fetchone():
        raise ConnectorError("a connector with this name exists")
    cid = "dbx_" + secrets.token_hex(6)
    cat = cs.create_catalog(conn, name, "connector:" + cid, catalog_id=catalog_id_for(cid), bump=False)
    conn.execute("""INSERT INTO cc_connectors (connector_id, kind, name, host, client_id, client_secret_ref, catalog_id,
                    created_by) VALUES (%s, 'databricks', %s, %s, %s, %s, %s, %s)""",
                 (cid, name, host, client_id, client_secret_ref, cat, actor))
    _bump(conn)
    return cid


def get_connector(conn: Any, connector_id: str) -> Optional[dict]:
    r = conn.execute(f"SELECT {_COLUMNS} FROM cc_connectors WHERE connector_id = %s", (connector_id,)).fetchone()
    return None if r is None else _row(r)


def list_connectors(conn: Any) -> list:
    return [_row(r) for r in conn.execute(f"SELECT {_COLUMNS} FROM cc_connectors ORDER BY created_at, connector_id")]


def connector_for_catalog(conn: Any, catalog_id: str) -> Optional[str]:
    """The id of the connector that owns a catalog, or None (the check behind 409 `connector_owned`)."""
    r = conn.execute("SELECT connector_id FROM cc_connectors WHERE catalog_id = %s", (catalog_id,)).fetchone()
    return None if r is None else r[0]


def update_connector(conn: Any, connector_id: str, changes: dict) -> bool:
    """Change the given settings (name, host, client_id, client_secret_ref, enabled, sync_interval_s). A rename also
    renames the connector's catalog. False when no such connector."""
    unknown = set(changes) - set(_UPDATABLE)
    if unknown:
        raise ConnectorError("unknown setting: " + ", ".join(sorted(map(str, unknown))))
    cur = get_connector(conn, connector_id)
    if cur is None:
        return False
    new = {k: _checked(k, v) for k, v in changes.items()}
    if not new:
        return True
    if "name" in new and new["name"] != cur["name"]:
        if conn.execute("SELECT 1 FROM cc_connectors WHERE name = %s AND connector_id <> %s",
                        (new["name"], connector_id)).fetchone():
            raise ConnectorError("a connector with this name exists")
        cs.rename(conn, cur["catalog_id"], new["name"], connector=connector_id)
    conn.execute("UPDATE cc_connectors SET " + ", ".join(f"{k} = %s" for k in new) + " WHERE connector_id = %s",
                 (*new.values(), connector_id))
    return True


def delete_connector(conn: Any, connector_id: str) -> bool:
    """Delete a connector and everything it mirrored (nodes, namespaces, assets, labels, grants on them, runs, the
    unmatched list, and its catalog when nothing else is in it) in the caller's transaction; withdraws access. False
    when no such connector. Takes the connector's sync lock until the transaction ends: raises ConnectorBusy while a
    sync runs (and a sync started meanwhile answers busy)."""
    if not conn.execute(SYNC_XACT_LOCK_SQL, (connector_id,)).fetchone()[0]:
        raise ConnectorBusy()
    cur = get_connector(conn, connector_id)
    if cur is None:
        return False
    nodes = conn.execute("SELECT node_id, source_type FROM cc_connector_nodes WHERE connector_id = %s",
                         (connector_id,)).fetchall()
    _remove_nodes(conn, nodes)
    for table in ("cc_connector_nodes", "cc_connector_unmatched", "cc_connector_runs"):
        conn.execute(f"DELETE FROM {table} WHERE connector_id = %s", (connector_id,))
    cat = cur["catalog_id"]
    conn.execute("DELETE FROM cc_connectors WHERE connector_id = %s", (connector_id,))
    if not conn.execute("SELECT 1 FROM cc_namespaces WHERE catalog_id = %s", (cat,)).fetchone():
        conn.execute("DELETE FROM cc_catalog_grants WHERE scope_id = %s", (cat,))
        conn.execute("DELETE FROM cc_workspace_bindings WHERE catalog_id = %s", (cat,))
        conn.execute("DELETE FROM cc_project_bindings WHERE catalog_id = %s", (cat,))
        conn.execute("DELETE FROM cc_catalogs WHERE catalog_id = %s", (cat,))
    _bump(conn)
    withdraw(conn)
    return True


def node_shape(source_full_name: str, source_type: str, owner: Any = "", comment: Any = "") -> dict:
    """The one node shape `mirror_diff` compares: exactly NODE_KEYS, all strings (owner and comment empty when
    absent; comment cut to 500 characters, owner to 255). `current_mirror` and the sync's desired side both build
    nodes through this function. Raises ConnectorError for a name or type the mirror cannot hold."""
    spec = NODE_TYPES.get(source_type)
    name = source_full_name
    if (spec is None or not isinstance(name, str) or not name or len(name) > _NAME_MAX["source_full_name"]
            or len(name.split(".")) != spec[0] or not all(name.split(".")) or re.search(r"[\x00-\x1f\x7f]", name)):
        raise ConnectorError("a node needs a known source_type and a full name with the matching number of parts")
    return {"source_full_name": name, "source_type": source_type,
            "owner": (owner if isinstance(owner, str) else "")[:_NAME_MAX["owner"]],
            "comment": (comment if isinstance(comment, str) else "")[:_NAME_MAX["comment"]]}


def current_mirror(conn: Any, connector_id: str) -> dict:
    """The connector's rows in the shape `idp.mirror_diff` takes as `current`: `{"nodes", "grants", "labels"}`. Only
    rows the connector owns: its nodes, grants with granted_by = 'connector:<id>' on those nodes, labels with
    source = 'connector:<id>' on those nodes. Sorted, so equal states compare equal."""
    owner = "connector:" + connector_id
    nodes = [node_shape(n, t, o, c) for n, t, o, c in conn.execute(
        """SELECT source_full_name, source_type, owner, comment FROM cc_connector_nodes WHERE connector_id = %s
           ORDER BY source_full_name""", (connector_id,))]
    grants = [{"principal": p, "full_name": n, "privilege": v} for p, n, v in conn.execute(
        """SELECT g.principal, n.source_full_name, g.privilege FROM cc_catalog_grants g
           JOIN cc_connector_nodes n ON n.node_id = g.scope_id AND n.connector_id = %s
           WHERE g.granted_by = %s ORDER BY n.source_full_name, g.principal""", (connector_id, owner))]
    labels = [{"full_name": n, "label": lab} for n, lab in conn.execute(
        """SELECT n.source_full_name, l.label FROM cc_node_labels l
           JOIN cc_connector_nodes n ON n.node_id = l.node_id AND n.connector_id = %s
           WHERE l.source = %s ORDER BY n.source_full_name, l.label""", (connector_id, owner))]
    return {"nodes": nodes, "grants": grants, "labels": labels}


def _remove_nodes(conn: Any, nodes: list) -> None:
    """Delete AQ namespaces and assets by (node_id, source_type) with everything hanging on them. Assets first."""
    assets = [n for n, t in nodes if NODE_TYPES.get(t, (0, None))[1]]
    spaces = [n for n, t in nodes if t == "schema"]
    from context_compiler import prompt_registry
    prompt_registry.erase(conn, assets)  # a prompt's history goes with its asset (the one audited removal path)
    prompt_registry.erase_in_namespaces(conn, spaces)
    if assets:
        conn.execute("DELETE FROM cc_assets WHERE asset_id = ANY(%s)", (assets,))
    if spaces:
        gone = [r[0] for r in conn.execute("DELETE FROM cc_assets WHERE namespace_id = ANY(%s) RETURNING asset_id",
                                           (spaces,)).fetchall()]
        if gone:  # contract 5: the grants on assets that go with their schema go too
            conn.execute("DELETE FROM cc_catalog_grants WHERE scope_id = ANY(%s)", (gone,))
        conn.execute("DELETE FROM cc_run_namespaces WHERE namespace_id = ANY(%s)", (spaces,))
        conn.execute("DELETE FROM cc_namespace_budgets WHERE namespace_id = ANY(%s)", (spaces,))
        conn.execute("DELETE FROM cc_namespaces WHERE namespace_id = ANY(%s)", (spaces,))
    ids = [n for n, _ in nodes]
    if ids:
        conn.execute("DELETE FROM cc_catalog_grants WHERE scope_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM cc_node_labels WHERE node_id = ANY(%s)", (ids,))


def _validated(node: Any) -> dict:
    if not isinstance(node, dict):
        raise ConnectorError("a node must be an object")
    return node_shape(node.get("source_full_name"), node.get("source_type"), node.get("owner"), node.get("comment"))


def _parent_namespace(full_name: str) -> str:
    return ".".join(full_name.split(".")[:2])


def apply_diff(conn: Any, connector_id: str, diff: dict) -> bool:
    """Write an `idp.mirror_diff` answer for the connector in the caller's transaction: namespaces and assets via
    catalog_store (`created_by` = 'connector:<id>'), grants (`granted_by` = 'connector:<id>'), labels, removals; one
    catalog version bump. Rows the connector does not own are never touched (a removal or change names only rows
    carrying its id). Withdraws cached access when a grant was removed or lowered, or a node was removed, and returns
    whether it did. Raises ConnectorError (nothing to commit: roll back) for an unknown connector, a malformed diff,
    or a grant or label on a full name that is not a node of the connector; CatalogWriteError for a name the catalog
    refuses."""
    cur = get_connector(conn, connector_id)
    if cur is None:
        raise ConnectorError("unknown connector")
    try:
        add, change, remove = diff["add"], diff["change"], diff["remove"]
        parts = [(p, k) for p in (add, change, remove) for k in ("nodes", "grants", "labels")]
        if not all(isinstance(p.get(k), list) for p, k in parts):
            raise TypeError
    except (KeyError, TypeError, AttributeError):
        raise ConnectorError("malformed diff") from None
    owner = "connector:" + connector_id
    cat = cur["catalog_id"]
    changed = False
    withdraw_needed = bool(diff.get("withdraw"))

    # nodes: removals first (children go with their namespace), then adds (namespaces before assets), then changes
    rem_nodes = [_validated(n) for n in remove["nodes"]]
    if rem_nodes:
        rows = conn.execute("""SELECT source_full_name, node_id, source_type FROM cc_connector_nodes
                               WHERE connector_id = %s AND source_full_name = ANY(%s)""",
                            (connector_id, [n["source_full_name"] for n in rem_nodes])).fetchall()
        _remove_nodes(conn, [(i, t) for _, i, t in rows])
        conn.execute("DELETE FROM cc_connector_nodes WHERE connector_id = %s AND source_full_name = ANY(%s)",
                     (connector_id, [r[0] for r in rows]))
        changed = bool(rows)
        withdraw_needed = withdraw_needed or bool(rows)
    spaces: dict = {n: i for n, i in conn.execute(
        """SELECT source_full_name, node_id FROM cc_connector_nodes
           WHERE connector_id = %s AND source_type = 'schema'""", (connector_id,))}
    add_nodes = sorted((_validated(n) for n in add["nodes"]), key=lambda n: (n["source_type"] != "schema",
                                                                            n["source_full_name"]))
    for n in add_nodes:
        full, typ = n["source_full_name"], n["source_type"]
        if typ == "schema":
            node_id = cs.create_namespace(conn, cat, full, owner, bump=False, connector=connector_id)
            spaces[full] = node_id
        else:
            parent = spaces.get(_parent_namespace(full))
            if parent is None:
                raise ConnectorError("a node has no schema node to live in")
            node_id = cs.add_asset(conn, parent, NODE_TYPES[typ][1], full.split(".")[2], n["comment"], owner,
                                   bump=False, connector=connector_id)
        conn.execute("""INSERT INTO cc_connector_nodes (connector_id, node_id, source_full_name, source_type, owner,
                        comment) VALUES (%s, %s, %s, %s, %s, %s)""",
                     (connector_id, node_id, full, typ, n["owner"], n["comment"]))
        changed = True
    for n in (_validated(x) for x in change["nodes"]):
        row = conn.execute("""SELECT node_id, source_type FROM cc_connector_nodes
                              WHERE connector_id = %s AND source_full_name = %s FOR UPDATE""",
                           (connector_id, n["source_full_name"])).fetchone()
        if row is None:
            raise ConnectorError("a changed node is not mirrored")
        node_id, old_type = row
        if old_type != n["source_type"]:
            moved = _retype(conn, connector_id, owner, spaces, node_id, old_type, n)
            withdraw_needed = withdraw_needed or moved != node_id
            node_id = moved
        if n["source_type"] != "schema":
            conn.execute("UPDATE cc_assets SET description = %s WHERE asset_id = %s", (n["comment"], node_id))
        conn.execute("""UPDATE cc_connector_nodes SET source_type = %s, owner = %s, comment = %s, mirrored_at = NOW()
                        WHERE connector_id = %s AND source_full_name = %s""",
                     (n["source_type"], n["owner"], n["comment"], connector_id, n["source_full_name"]))
        changed = True

    node_ids: dict = {n: i for n, i in conn.execute(
        "SELECT source_full_name, node_id FROM cc_connector_nodes WHERE connector_id = %s", (connector_id,))}

    def scope(full_name: Any) -> str:
        if not isinstance(full_name, str) or full_name not in node_ids:
            raise ConnectorError("unknown_node: a grant or label names a full name that is not a node")
        return node_ids[full_name]

    # grants: removals, lowered/changed, additions. Only the connector's own rows are removed or changed.
    rank = catalog.PRIVILEGES.index
    for g in remove["grants"]:
        if conn.execute("DELETE FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s AND granted_by = %s",
                        (g["principal"], node_ids.get(g["full_name"], ""), owner)).rowcount:
            changed = withdraw_needed = True
    for g in change["grants"]:
        if g["privilege"] not in ("browse", "read"):
            raise ConnectorError("a mirrored grant is browse or read")
        sid = scope(g["full_name"])
        conn.execute("""UPDATE cc_catalog_grants SET privilege = %s, granted_at = NOW()
                        WHERE principal = %s AND scope_id = %s AND granted_by = %s""",
                     (g["privilege"], g["principal"], sid, owner))
        changed = True
        if rank(g["privilege"]) < rank(g.get("previous", "manage")):
            withdraw_needed = True
    for g in add["grants"]:
        if g["privilege"] not in ("browse", "read"):
            raise ConnectorError("a mirrored grant is browse or read")
        sid = scope(g["full_name"])
        old = conn.execute("SELECT privilege FROM cc_catalog_grants WHERE principal = %s AND scope_id = %s FOR UPDATE",
                           (g["principal"], sid)).fetchone()
        conn.execute("""INSERT INTO cc_catalog_grants (principal, scope_id, privilege, granted_by)
                        VALUES (%s, %s, %s, %s) ON CONFLICT (principal, scope_id) DO UPDATE
                        SET privilege = EXCLUDED.privilege, granted_by = EXCLUDED.granted_by, granted_at = NOW()""",
                     (g["principal"], sid, g["privilege"], owner))
        changed = True
        if old is not None and old[0] in catalog.PRIVILEGES and rank(g["privilege"]) < rank(old[0]):
            withdraw_needed = True

    for lab in remove["labels"]:
        if conn.execute("DELETE FROM cc_node_labels WHERE node_id = %s AND label = %s AND source = %s",
                        (node_ids.get(lab["full_name"], ""), lab["label"], owner)).rowcount:
            changed = True
    for lab in add["labels"]:
        conn.execute("""INSERT INTO cc_node_labels (node_id, label, source) VALUES (%s, %s, %s)
                        ON CONFLICT (node_id, label) DO NOTHING""", (scope(lab["full_name"]), lab["label"], owner))
        changed = True

    if changed:
        _bump(conn)
    if withdraw_needed:
        withdraw(conn)
    return withdraw_needed


def _retype(conn: Any, connector_id: str, owner: str, spaces: dict, node_id: str, old_type: str, n: dict) -> str:
    """A node whose asset kind changes (a table that became a function): a new asset takes over its grants and
    labels, the old one goes. Returns the new node id."""
    full, typ = n["source_full_name"], n["source_type"]
    if typ == "schema" or old_type == "schema":
        raise ConnectorError("a node cannot change between schema and a securable")
    if NODE_TYPES[typ][1] == NODE_TYPES[old_type][1]:
        return node_id
    parent = spaces.get(_parent_namespace(full))
    if parent is None:
        raise ConnectorError("a node has no schema node to live in")
    from context_compiler import prompt_registry
    prompt_registry.erase(conn, [node_id])
    conn.execute("DELETE FROM cc_assets WHERE asset_id = %s", (node_id,))
    new_id = cs.add_asset(conn, parent, NODE_TYPES[typ][1], full.split(".")[2], n["comment"], owner, bump=False,
                          connector=connector_id)
    conn.execute("UPDATE cc_catalog_grants SET scope_id = %s WHERE scope_id = %s", (new_id, node_id))
    conn.execute("UPDATE cc_node_labels SET node_id = %s WHERE node_id = %s", (new_id, node_id))
    conn.execute("UPDATE cc_connector_nodes SET node_id = %s WHERE connector_id = %s AND source_full_name = %s",
                 (new_id, connector_id, full))
    return new_id


def mirror(conn: Any, connector_id: str, desired: dict) -> Optional[bool]:
    """Diff the connector's current rows against `desired` (`{"nodes", "grants", "labels"}`) in Rust and apply it.
    Returns whether access was withdrawn; None when the core could not decide (nothing written)."""
    diff = idp.mirror_diff(current_mirror(conn, connector_id), desired)
    return None if diff is None else apply_diff(conn, connector_id, diff)


def replace_unmatched(conn: Any, connector_id: str, unmatched: list) -> int:
    """Replace the connector's unmatched-principal list with `[{principal, grant_count, kind?, reason?}]` (the shape
    `idp.uc_translate_grants` returns; `kind` defaults to `user` and must be one of UNMATCHED_KINDS; `reason` is a
    short code, at most 24 characters, default ''). Names are cut to 255 characters. Returns the number stored."""
    rows: dict = {}
    for u in unmatched:
        kind, reason = u.get("kind", "user"), u.get("reason", "")
        if (kind not in UNMATCHED_KINDS or not isinstance(u.get("principal"), str) or not u["principal"]
                or not isinstance(reason, str) or len(reason) > 24):
            raise ConnectorError("an unmatched principal needs a name, a known kind and a short reason")
        count = u.get("grant_count", 0)
        rows[u["principal"][:255]] = (kind, count if isinstance(count, int) and count >= 0 else 0, reason)
    conn.execute("DELETE FROM cc_connector_unmatched WHERE connector_id = %s", (connector_id,))
    with conn.cursor() as c:
        c.executemany("""INSERT INTO cc_connector_unmatched (connector_id, source_principal, kind, grant_count, reason)
                         VALUES (%s, %s, %s, %s, %s)""",
                      [(connector_id, p, k, n, r) for p, (k, n, r) in sorted(rows.items())])
    return len(rows)


def list_unmatched(conn: Any, connector_id: str) -> list:
    return [{"principal": p, "kind": k, "grant_count": n, "reason": r, "seen_at": t.isoformat()}
            for p, k, n, r, t in conn.execute(
                """SELECT source_principal, kind, grant_count, reason, seen_at FROM cc_connector_unmatched
                   WHERE connector_id = %s ORDER BY source_principal""", (connector_id,))]


def record_run(conn: Any, connector_id: str, started_at: datetime, outcome: str, error_code: Optional[str] = None,
               counts: Optional[dict] = None, skip_reasons: Optional[dict] = None,
               notes: Optional[dict] = None) -> int:
    """Record one sync run and return its id. `counts` may carry nodes_/grants_/labels_ + added/changed/removed (the
    keys of cc_connector_runs; others are ignored). `skip_reasons` is `{reason: count}` for the securables the sync
    could not mirror (their sum is `nodes_skipped`); `notes` is `{note: count}` for anything else worth showing (e.g.
    `tags_unavailable`). Both are stored together in `notes` as `key=count,...` (sorted, 255 characters). Keeps the
    newest RUN_HISTORY runs per connector."""
    if outcome not in ("ok", "stale", "error"):
        raise ConnectorError("outcome must be ok, stale or error")
    keys = [f"{a}_{b}" for a in ("nodes", "grants", "labels") for b in ("added", "changed", "removed")]
    vals = [max(0, int((counts or {}).get(k, 0) or 0)) for k in keys]
    skips = {str(k): int(v) for k, v in (skip_reasons or {}).items() if int(v or 0) > 0}
    shown = {**skips, **{str(k): int(v) for k, v in (notes or {}).items() if int(v or 0) > 0}}
    reasons = ",".join(f"{k}={v}" for k, v in sorted(shown.items()))[:255] or None
    row = conn.execute(f"""INSERT INTO cc_connector_runs (connector_id, started_at, outcome, error_code,
                           {', '.join(keys)}, nodes_skipped, notes)
                           VALUES (%s, %s, %s, %s, {', '.join(['%s'] * (len(keys) + 2))}) RETURNING run_id""",
                       (connector_id, started_at, outcome, (error_code or None) and error_code[:64], *vals,
                        sum(skips.values()), reasons)).fetchone()
    conn.execute("""DELETE FROM cc_connector_runs WHERE connector_id = %s AND run_id NOT IN (
                    SELECT run_id FROM cc_connector_runs WHERE connector_id = %s ORDER BY run_id DESC LIMIT %s)""",
                 (connector_id, connector_id, RUN_HISTORY))
    return int(row[0])


def list_runs(conn: Any, connector_id: str, limit: int = 20) -> list:
    cols = ["run_id", "started_at", "finished_at", "outcome", "error_code"] + [
        f"{a}_{b}" for a in ("nodes", "grants", "labels") for b in ("added", "changed", "removed")] + [
        "nodes_skipped", "notes"]
    rows = conn.execute(f"SELECT {', '.join(cols)} FROM cc_connector_runs WHERE connector_id = %s "
                        "ORDER BY run_id DESC LIMIT %s", (connector_id, max(1, min(int(limit), RUN_HISTORY)))).fetchall()
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        d["started_at"], d["finished_at"] = d["started_at"].isoformat(), d["finished_at"].isoformat()
        out.append(d)
    return out


def set_status(conn: Any, connector_id: str, status: str, error_code: Optional[str] = None) -> bool:
    """Set the connector's status. `ok` stamps last_sync_at and clears the error code; any other status keeps the
    last good sync time and stores the (64-character) error code. False when no such connector."""
    if status not in STATUSES:
        raise ConnectorError("status must be one of: " + ", ".join(STATUSES))
    if status == "ok":
        n = conn.execute("""UPDATE cc_connectors SET status = 'ok', last_error_code = NULL, last_sync_at = NOW()
                            WHERE connector_id = %s""", (connector_id,)).rowcount
    else:
        n = conn.execute("UPDATE cc_connectors SET status = %s, last_error_code = %s WHERE connector_id = %s",
                         (status, (error_code or None) and error_code[:64], connector_id)).rowcount
    return bool(n)
