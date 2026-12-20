"""Prompt registry store: thin SQL around the Rust core (`cc_catalog::prompts`, catalog contract 8).

The decisions are Rust's: who may read or change a prompt (the one policy engine, `asset_decide` on the prompt asset),
what a valid name, label, template and version are, the content hash, the next state and the audit event. This module
only persists. A prompt is a catalog asset of kind `prompt` (`cc_assets`) plus one row in `cc_prompt_state`: the
state JSONB exactly as the core returned it (never edited in place by anything else), and an append-only
`cc_prompt_events` table of the core's audit events (server clock, principal chain, no template body).

Atomicity: `write` runs in the caller's transaction. It locks the state row (`SELECT ... FOR UPDATE`), hands the state
and the request's `base` to the core, and writes the returned next state and the event before the caller commits. A
second writer with the same `base` waits on the lock, then reads the updated state and gets the core's `stale_base`:
two writers never both succeed from the same base. A core refusal writes nothing.

No prompt body is ever logged or put in an audit row; errors carry the core's fixed code.

Modes (Task 8b), fixed at creation: `inline` (the registry holds the text) or `reference` (the owner's git or secrets
store holds it; versions are reported as a content hash plus variable list, see `content_hash`, and nothing here ever
receives text for them). Secret scan: `secret_findings` is the guard's secret detector (Rust, `cc_safety::
secret_findings`) and answers kinds and line numbers only, never the matched value; the routes refuse a save that
has a finding with `secret_in_prompt` unless the instance setting `CC_PROMPT_SECRET_SCAN_OVERRIDE` is on (audited).

Prompt types: system and domain/template prompts are registered; user prompts (per-request end-user text) are never
registered: they are data, not configuration, and would put personal data in the registry."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger("context_compiler.prompt_registry")

KIND = "prompt"
#: Mirrors `cc_catalog::prompts::valid_name` (the core re-validates every name on the first version); "schema" is
#: the route `GET /api/prompts/schema`, so it is not a prompt name.
NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
RESERVED_NAMES = frozenset({"schema"})
#: The labels the product offers in dropdowns (`latest` is computed and can never be set). Rust enforces the rules.
RESERVED_LABELS = ("production", "staging", "latest")
COMPUTED_LABELS = ("latest",)
LABEL_PATTERN = "^[a-z][a-z0-9_-]{0,31}$"
#: Core limits, shown in the schema route so a form can validate before sending (Rust still enforces them).
#: The state (every version's body) is sent whole to the core on every write and resolve, and the core refuses a
#: request over 4 MiB (`too_large`): a store that let the state grow to that would make the prompt unreadable. A write
#: whose next state would pass STATE_MAX_BYTES (3.5 MiB, a margin under the core's cap) is refused before it is
#: stored (`prompt_state_too_large`). Compaction is `prompt_archive` (Task 8c): old unlabelled versions move to the append-only `cc_prompt_archive`.
STATE_MAX_BYTES = 3_670_016
LIMITS = {"max_template_bytes": 65536, "max_params_bytes": 16384, "max_labels": 64,
          "max_state_bytes": STATE_MAX_BYTES,
          "approx_max_versions_at_max_template": STATE_MAX_BYTES // 65536}

WRITE_OPS = ("prompt_version", "prompt_label", "prompt_rollback", "prompt_archive")
#: Where a prompt's text lives, fixed at creation (`inline` is the default; `reference`: the owner's store).
MODES = ("inline", "reference")
#: The instance setting that lets a save with a secret finding through (off by default; every use is audited).
SECRET_OVERRIDE_SETTING = "CC_PROMPT_SECRET_SCAN_OVERRIDE"
STATE_CHECK_BYTES = 8 * 1024 * 1024  # the core refuses any request over 4 MiB (`too_large`) long before this

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS cc_prompt_state (
    asset_id   VARCHAR(48) PRIMARY KEY REFERENCES cc_assets(asset_id) ON DELETE CASCADE,
    state      JSONB NOT NULL CHECK (octet_length(state::text) <= {STATE_CHECK_BYTES}),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_by VARCHAR(255) NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_prompt_events (
    event_id BIGSERIAL PRIMARY KEY,
    asset_id VARCHAR(48) NOT NULL REFERENCES cc_assets(asset_id),
    at       TIMESTAMPTZ NOT NULL,
    action   VARCHAR(32) NOT NULL,
    actor    VARCHAR(255) NOT NULL,
    event    JSONB NOT NULL CHECK (octet_length(event::text) <= 16384)
);
CREATE INDEX IF NOT EXISTS idx_prompt_events_asset ON cc_prompt_events(asset_id, event_id);
-- Archived versions (Task 8c): the full version the state no longer holds (the state keeps a hash-only stub with the
-- same number and id). Guarded additive, append-only exactly like the events (same trigger function, same erase path),
-- one row per (asset, number): a version is archived once and its row is never rewritten.
CREATE TABLE IF NOT EXISTS cc_prompt_archive (
    asset_id    VARCHAR(48) NOT NULL REFERENCES cc_assets(asset_id),
    number      INTEGER NOT NULL CHECK (number > 0),
    version_id  VARCHAR(64) NOT NULL,
    template    TEXT NOT NULL,
    params      JSONB NOT NULL,
    created_by  VARCHAR(255) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    archived_by VARCHAR(255) NOT NULL,
    PRIMARY KEY (asset_id, number)
);
-- Append-only: no UPDATE, DELETE or TRUNCATE, except the one removal path: the SECURITY DEFINER function
-- cc_prompt_events_erase (asset deletion, erase, retention), which sets a transaction-local flag the trigger honours
-- for a row DELETE only, and only when the deleting role is that function's owner (the definer it runs as). EXECUTE on
-- it is revoked from everyone but the owner; the tenant role has no DELETE privilege, and a role that was granted
-- DELETE by mistake gets nothing from setting the flag by hand. This guards against accidents and ordinary roles, not
-- against the table owner: the owner can set the flag itself (or drop the trigger), as it owns the table.
CREATE OR REPLACE FUNCTION cc_prompt_events_append_only() RETURNS trigger AS $fn$
BEGIN
    IF TG_OP = 'DELETE' AND TG_LEVEL = 'ROW' AND current_setting('cc.prompt_erase', true) = 'on'
       AND current_user = (SELECT pg_get_userbyid(p.proowner) FROM pg_proc p
                           WHERE p.oid = to_regprocedure('public.cc_prompt_events_erase(text[])')) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END
$fn$ LANGUAGE plpgsql SET search_path = public, pg_temp;
DROP TRIGGER IF EXISTS cc_prompt_events_append_only ON cc_prompt_events;
CREATE TRIGGER cc_prompt_events_append_only BEFORE UPDATE OR DELETE ON cc_prompt_events
    FOR EACH ROW EXECUTE FUNCTION cc_prompt_events_append_only();
DROP TRIGGER IF EXISTS cc_prompt_events_no_truncate ON cc_prompt_events;
CREATE TRIGGER cc_prompt_events_no_truncate BEFORE TRUNCATE ON cc_prompt_events
    FOR EACH STATEMENT EXECUTE FUNCTION cc_prompt_events_append_only();
DROP TRIGGER IF EXISTS cc_prompt_archive_append_only ON cc_prompt_archive;
CREATE TRIGGER cc_prompt_archive_append_only BEFORE UPDATE OR DELETE ON cc_prompt_archive
    FOR EACH ROW EXECUTE FUNCTION cc_prompt_events_append_only();
DROP TRIGGER IF EXISTS cc_prompt_archive_no_truncate ON cc_prompt_archive;
CREATE TRIGGER cc_prompt_archive_no_truncate BEFORE TRUNCATE ON cc_prompt_archive
    FOR EACH STATEMENT EXECUTE FUNCTION cc_prompt_events_append_only();
CREATE OR REPLACE FUNCTION cc_prompt_events_erase(ids text[]) RETURNS bigint AS $fn$
DECLARE n bigint;
BEGIN
    PERFORM set_config('cc.prompt_erase', 'on', true);
    DELETE FROM cc_prompt_events WHERE asset_id = ANY(ids);
    GET DIAGNOSTICS n = ROW_COUNT;
    DELETE FROM cc_prompt_archive WHERE asset_id = ANY(ids);
    DELETE FROM cc_prompt_state WHERE asset_id = ANY(ids);
    PERFORM set_config('cc.prompt_erase', 'off', true);
    RETURN n;
END
$fn$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp;
REVOKE ALL ON FUNCTION cc_prompt_events_erase(text[]) FROM PUBLIC;
"""


class PromptStoreError(ValueError):
    """A refusal with a fixed message (never the input)."""


def ensure_schema(conn: Any) -> None:
    from context_compiler.migrations import ddl_enabled
    if ddl_enabled():
        conn.execute(SCHEMA)


def erase(conn: Any, asset_ids: Any, actor: str = "system") -> int:
    """The one removal path for a prompt's history: delete the state and events of these assets (call it right
    before deleting the `cc_assets` rows, in the same transaction, on the owner connection: asset deletion, erase,
    retention). Writes one audit row with counts and ids only (never a body). Returns the events removed."""
    ids = [a for a in dict.fromkeys(asset_ids or ()) if isinstance(a, str)]
    if ids:  # only assets that are prompts (the callers pass every asset they remove)
        ids = [r[0] for r in conn.execute("SELECT asset_id FROM cc_prompt_state WHERE asset_id = ANY(%s)", (ids,))]
    if not ids:
        return 0
    n = conn.execute("SELECT cc_prompt_events_erase(%s)", (ids,)).fetchone()[0]
    from context_compiler import audit_chain
    audit_chain.append(conn, action="prompt_events_erased", actor=actor, resource_id=erase_resource_id(ids),
                       detail=f"assets={len(ids)} events={n} ids={','.join(ids)}")
    return int(n)


def erase_resource_id(ids: list) -> str:
    """The audit row's resource_id for an erase: every id, comma-joined, when that fits the 255-char column; else
    `<first>..<last> (+<n between>)`. The row's detail always lists every id (ids only, never a body)."""
    joined = ",".join(ids)
    if len(joined) <= 255:
        return joined
    return f"{ids[0]}..{ids[-1]} (+{len(ids) - 2})"[:255]


def erase_in_namespaces(conn: Any, namespace_ids: Any, actor: str = "system") -> int:
    """`erase` for every prompt asset of the namespaces (a namespace removal)."""
    spaces = [n for n in namespace_ids or () if isinstance(n, str)]
    if not spaces:
        return 0
    ids = [r[0] for r in conn.execute("SELECT asset_id FROM cc_assets WHERE kind = %s AND namespace_id = ANY(%s)",
                                      (KIND, spaces))]
    return erase(conn, ids, actor)


def valid_name(name: Any) -> bool:
    return isinstance(name, str) and bool(NAME.fullmatch(name)) and name not in RESERVED_NAMES


def initial_state(asset_id: str, namespace_id: str, name: str, mode: str = "inline") -> dict:
    """The empty state the core extends (kind, name, the asset binding and, for a reference prompt, the mode; no
    versions, no labels). Nothing ever changes the mode afterwards: no route or op writes it, and the core refuses a
    state whose versions do not match it (`corrupt_state`)."""
    if mode not in MODES:
        raise PromptStoreError("mode must be inline or reference")
    state = {"kind": KIND, "name": name, "asset": {"id": asset_id, "namespace": namespace_id}}
    if mode == "reference":
        state["mode"] = "reference"
    return state


def mode_of(state: Any) -> str:
    """The mode of a stored state (`inline` when absent)."""
    return "reference" if isinstance(state, dict) and state.get("mode") == "reference" else "inline"


def secret_findings(text: Any) -> list:
    """The secret findings of `text` as `[{"kind", "line", "via"}]` (Rust; never the matched value). Raises
    PromptStoreError("secret scan unavailable") when the core lacks the detector: a save is never let through
    unscanned."""
    if not isinstance(text, str) or not text:
        return []
    try:
        from context_compiler import _core
        found = _core.safety_secret_findings(text)
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only
        logger.warning("secret scan failed: %s", type(e).__name__)
        raise PromptStoreError("secret scan unavailable") from None
    return [{"kind": str(k), "line": int(n), "via": str(v)} for k, n, v in found]


def scan_secrets(template: Any) -> int:
    """How many secret findings `template` has (0: none)."""
    return len(secret_findings(template))


def content_hash(template: str, params: Optional[dict] = None) -> dict:
    """What an owner's CI reports for a reference-mode version: `{"content_hash", "variables"}` of the text,
    computed locally (the same hash an inline version of this text gets). PromptStoreError with the core's code
    for an invalid template."""
    from context_compiler import _core
    try:
        h, variables = _core.prompt_content_hash(template, None if params is None else json.dumps(params))
    except ValueError as e:
        raise PromptStoreError(str(e)) from None
    return {"content_hash": h, "variables": list(variables)}


def create(conn: Any, namespace_id: str, name: str, actor: str, mode: str = "inline") -> str:
    """Register the prompt asset (`cc_assets` kind `prompt`, bumps the catalog version) and its empty state row.
    PromptStoreError for a bad name or a name that exists in the namespace; CatalogWriteError for an unknown
    namespace. The caller has decided that the principal may manage the namespace."""
    from context_compiler import catalog_store
    if not valid_name(name):
        raise PromptStoreError("name must be 1-64 of a-z 0-9 _ - starting with a letter")
    if mode not in MODES:
        raise PromptStoreError("mode must be inline or reference")
    try:
        asset_id = catalog_store.add_asset(conn, namespace_id, KIND, name, "", actor)
    except catalog_store.CatalogWriteError as e:
        if "exists" in str(e):
            raise PromptStoreError("a prompt of this name exists in the namespace") from None
        raise
    conn.execute("INSERT INTO cc_prompt_state (asset_id, state, updated_by) VALUES (%s, %s::jsonb, %s)",
                 (asset_id, json.dumps(initial_state(asset_id, namespace_id, name, mode)), actor))
    return asset_id


def find(conn: Any, namespace_id: str, name: str) -> Optional[str]:
    """The asset id of the prompt `name` in `namespace_id`, or None."""
    row = conn.execute("SELECT asset_id FROM cc_assets WHERE namespace_id = %s AND kind = %s AND name = %s",
                       (namespace_id, KIND, name)).fetchone()
    return row[0] if row else None


def list_in(conn: Any, namespace_id: str, limit: int = 1000) -> list:
    """Every prompt of the namespace as `{asset_id, name, versions, labels, mode}` (metadata only, never a body)."""
    rows = conn.execute(
        """SELECT a.asset_id, a.name, jsonb_array_length(COALESCE(s.state->'versions', '[]'::jsonb)),
                  COALESCE(s.state->'labels', '{}'::jsonb), COALESCE(s.state->>'mode', 'inline')
           FROM cc_assets a LEFT JOIN cc_prompt_state s ON s.asset_id = a.asset_id
           WHERE a.namespace_id = %s AND a.kind = %s ORDER BY a.name LIMIT %s""",
        (namespace_id, KIND, limit)).fetchall()
    return [{"asset_id": r[0], "name": r[1], "versions": r[2], "labels": r[3],
             "mode": "reference" if r[4] == "reference" else "inline"} for r in rows]


def lock_state(conn: Any, asset_id: str) -> Optional[dict]:
    """The state of the prompt with its row locked until the transaction ends (None: no state row)."""
    row = conn.execute("SELECT state FROM cc_prompt_state WHERE asset_id = %s FOR UPDATE", (asset_id,)).fetchone()
    return row[0] if row else None


def read_state(conn: Any, asset_id: str) -> Optional[dict]:
    """The state without locking (reads)."""
    row = conn.execute("SELECT state FROM cc_prompt_state WHERE asset_id = %s", (asset_id,)).fetchone()
    return row[0] if row else None


def ask(snap: Any, op: str, chain: list, workspace: str, asset_id: str, state: dict, **fields: Any) -> dict:
    """One contract 8 request to the core on the snapshot: the answer dict. Any engine failure is
    `{"ok": False, "error": "engine_error"}` (the type name only is logged, never values)."""
    from context_compiler import catalog
    if not catalog.core_supports_prompts():
        return {"ok": False, "error": "unsupported_core"}
    try:
        req = {"v": catalog.PROMPT_CONTRACT, "op": op, "chain": list(chain), "workspace": workspace,
               "asset": asset_id, "state": state, **fields}
        out = json.loads(snap.handle(json.dumps(req)))
        return out if isinstance(out, dict) else {"ok": False, "error": "engine_error"}
    except Exception as e:  # noqa: BLE001 - fail closed; the type name only
        logger.warning("prompt %s failed: %s", op, type(e).__name__)
        return {"ok": False, "error": "engine_error"}


def write(conn: Any, snap: Any, chain: list, workspace: str, asset_id: str, op: str, fields: dict) -> dict:
    """One change, atomically (the caller commits; on a refusal it rolls back and nothing was written). Locks the
    state row, asks the core, and on `ok and allowed` stores the next state and the event. Returns the core's answer
    (`{"ok": False, ...}` for a named error, `{"ok": True, "allowed": False, ...}` for a denial), plus `"latest"`
    (the number of versions the lock saw) so a stale caller learns the current head."""
    if op not in WRITE_OPS:
        raise PromptStoreError("not a write op")
    state = lock_state(conn, asset_id)
    if state is None:
        return {"ok": False, "error": "unknown_prompt"}
    out = ask(snap, op, chain, workspace, asset_id, state, **fields)
    out["latest"] = len(state.get("versions") or [])
    if not (out.get("ok") is True and out.get("allowed") is True):
        return out
    archived = out.pop("archived", None) if op == "prompt_archive" else None
    nxt, event = out.get("state"), out.get("event")
    if not isinstance(nxt, dict) or not isinstance(event, dict) or \
            (op == "prompt_archive" and (not isinstance(archived, list) or not archived)):
        return {"ok": False, "error": "engine_error"}
    if type(event.get("at_ms")) is not int or event["at_ms"] <= 0:  # the server clock is the core's; never store 0
        logger.warning("prompt %s answered an event without a server time", op)
        return {"ok": False, "error": "engine_error"}
    if len(json.dumps(nxt).encode("utf-8")) > STATE_MAX_BYTES:
        return {"ok": False, "error": "prompt_state_too_large", "latest": out["latest"]}
    actor = str(event.get("actor") or "")
    conn.execute("UPDATE cc_prompt_state SET state = %s::jsonb, updated_at = clock_timestamp(), updated_by = %s "
                 "WHERE asset_id = %s", (json.dumps(nxt), actor, asset_id))
    conn.execute("""INSERT INTO cc_prompt_events (asset_id, at, action, actor, event)
                    VALUES (%s, to_timestamp(%s / 1000.0), %s, %s, %s::jsonb)""",
                 (asset_id, int(event["at_ms"]), str(event.get("action") or op), actor, json.dumps(event)))
    if op == "prompt_archive":
        out["archived"] = len(archived)
        for v in archived:  # the removed versions, exactly as the core returned them (never edited here)
            conn.execute("""INSERT INTO cc_prompt_archive (asset_id, number, version_id, template, params, created_by,
                                                           created_at, archived_at, archived_by)
                            VALUES (%s, %s, %s, %s, %s::jsonb, %s, to_timestamp(%s / 1000.0),
                                    to_timestamp(%s / 1000.0), %s)""",
                         (asset_id, v["number"], v["id"], v.get("template") or "", json.dumps(v.get("params")),
                          v["created_by"], v["created_at_ms"], int(event["at_ms"]), actor))
    return out
