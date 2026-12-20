"""Opt-in content capture of embedded hosts, control-plane side (spec 2026-11-21-embedded-content-capture).

Thin I/O around decisions Rust makes: the effective policy is `_core.protection_resolve` over the same four levels the
proxy uses (install floor > organization > workspace > client profile, strictest wins); the privacy mode's storable form
is `privacy_mode` / `content_protect` (Rust `cc_safety`). The ingest check (`cc-embed::ingest`) takes `content_store`
and `content_mode` from `policy()` at the moment of the upload, never from the host's bundle, and refuses a `content`
record unless the store is on and the mode is not Sealed. Everything here fails closed: an unreadable setting is off.

Embedded content is always stored redacted (or encrypted), never vault-tokenized, and is never restorable.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

from context_compiler import _core
from context_compiler import privacy_mode as pm
from context_compiler import protection_settings as ps

logger = logging.getLogger(__name__)

OFF = {"store": False, "mode": "standard"}
#: cc_content.source_type per record role (VARCHAR(20)).
SOURCE_TYPE = {"system": "emb_prompt", "user": "emb_prompt", "assistant": "emb_reply", "tool": "emb_tool"}
_NS = uuid.UUID("5d1c1e0e-6f0a-5b57-9c52-6ea6b3c3a7aa")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cc_embedded_content (
    workspace_id VARCHAR(48) NOT NULL,
    request_id   UUID NOT NULL,
    run_id       UUID,
    seq          INT NOT NULL CHECK (seq >= 0),
    packet_id    UUID NOT NULL,
    role         VARCHAR(12) NOT NULL,
    slot         VARCHAR(20) NOT NULL DEFAULT '',
    truncated    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (workspace_id, request_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_embedded_content_run ON cc_embedded_content(run_id)
"""


def _client_levels(conn: Any, workspace: str, principal: Optional[str]) -> dict:
    """The client profile's own levels for the application the credential belongs to (else the built-in `embedded_sdk` profile)."""
    from context_compiler import application_store, client_profiles
    table = client_profiles.effective()
    prof = None
    if principal:
        try:
            app = application_store.resolve(conn, workspace, principal)
        except Exception:  # noqa: BLE001 - a credential that is not an application: the default client
            app = None
        cid = (app or {}).get("client_profile")
        prof = (table.get("clients") or {}).get(cid) if cid else None
    if not isinstance(prof, dict):
        # the built-in client-neutral profile of an embedded application (storage follows the install)
        prof = (table.get("clients") or {}).get("embedded_sdk")
    lv = prof.get("protection_levels") if isinstance(prof, dict) else None
    return lv if isinstance(lv, dict) else {}


def policy(conn: Any, workspace: str, principal: Optional[str] = None) -> dict:
    """`{"store": bool, "mode": "standard"|"encrypted"|"sealed"}` for the workspace and the principal's client
    profile, as of now. Off by default and on any failure."""
    try:
        floor = ps.install_floor()
        org, ws = ps.read_rows(conn, workspace)
        lv = _client_levels(conn, workspace, principal)
        store, *_ = _core.protection_resolve("content_storage", [floor["content_storage"], None, ws["content_storage"],
                                                                  lv.get("content_storage")])
        mode, *_ = _core.protection_resolve("privacy_mode", [floor["privacy_mode"], org, ws["privacy_mode"],
                                                              lv.get("privacy_mode")])
        if mode not in pm.MODES:
            return dict(OFF)
        if mode == "encrypted" and not ps.key_present(workspace):
            return dict(OFF)  # Encrypted without a key would lose the text: store nothing
        return {"store": store == "on", "mode": mode}
    except Exception as e:  # noqa: BLE001 - fail closed; driver text can carry the DSN
        logger.warning("embedded content policy unreadable: %s", type(e).__name__)
        return dict(OFF)


def bundle_field(pol: dict) -> dict:
    """The signed bundle's `content` field for `pol` (the host's early hint; the upload check is `policy()` again)."""
    return {"v": 1, "store": bool(pol["store"]), "mode": pol["mode"]}


def packet_id(workspace: str, request_uuid: str, seq: int) -> str:
    return str(uuid.uuid5(_NS, f"{workspace}/{request_uuid}/{seq}"))


def _storable(text: str, mode: str, workspace: str):
    """(text, protection) as it may be stored under `mode`, or None when it must not be (fail closed)."""
    if mode == "standard":
        from context_compiler import content_protect
        return content_protect.protect_text(text, strict=True), "redacted"
    if mode == "encrypted":
        out = pm.protect_pair(text, text, "encrypted", workspace=workspace)
        return None if out is None else (out[0], out[2])
    return None  # sealed: no text, ever


def store(conn: Any, workspace: str, rec: dict, request_uuid: str, run_uuid: Optional[str], mode: str) -> bool:
    """Store one accepted `content` record under `mode`. False: not stored (refused and counted by the caller)."""
    try:
        got = _storable(rec["text"], mode, workspace)
    except Exception as e:  # noqa: BLE001
        logger.warning("embedded content not stored: %s", type(e).__name__)
        return False
    if got is None:
        return False
    text, protection = got
    pid = packet_id(workspace, request_uuid, int(rec["seq"]))
    role = rec["role"]
    n = max(1, len(rec["text"]) // 4)
    conn.execute(
        """INSERT INTO cc_content (packet_id, original_text, compressed_text, original_tokens, compressed_tokens,
               source_type, source_name, protection, restorable)
           VALUES (%s::uuid, %s, %s, %s, %s, %s, %s, %s, FALSE) ON CONFLICT (packet_id) DO NOTHING""",
        (pid, text, text, n, n, SOURCE_TYPE[role], (rec.get("slot") or "")[:255], protection))
    conn.execute(
        """INSERT INTO cc_embedded_content (workspace_id, request_id, run_id, seq, packet_id, role, slot, truncated)
           VALUES (%s, %s::uuid, %s::uuid, %s, %s::uuid, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (workspace, request_uuid, run_uuid, int(rec["seq"]), pid, role, (rec.get("slot") or "")[:20],
         bool(rec.get("truncated"))))
    return True


# -- the read path: what the run page says about each request's content ------------------------------------------------

STATES = ("stored", "encrypted", "withheld", "not_stored_by_policy", "sealed", "not_uploaded")
_WHY = {
    "stored": "Stored under the workspace's privacy mode.",
    "encrypted": "Stored encrypted; the dashboard shows metadata only.",
    "withheld": "Stored, but your role does not include the content permission.",
    "not_stored_by_policy": "Not stored: content storage is off for this workspace, its client profile or the install.",
    "sealed": "Not stored: the workspace's privacy mode is Sealed (no text is kept, not even encrypted).",
    "not_uploaded": "Not uploaded by the embedded SDK for this call (the host is older than content capture, the call was "
                    "refused, the reply was streamed, or the policy was off when it ran).",
}


def read_states(conn: Any, requests: list, can_view: bool) -> None:
    """Add `content: {state, why, items}` to each request of an embedded or hybrid run, in place (proxy runs are left
    as they are: their content is read through the existing content paths). Text only for a principal with the
    `content` permission, and never for ciphertext. `state` is as of the stored rows; for a request with none, the
    policy as of now says why."""
    run_ids = sorted({r["run_id"] for r in requests if r.get("run_id")})
    if not run_ids:
        return
    runs = {rid: (path, ws) for rid, path, ws in conn.execute(
        """SELECT r.run_id::text, r.path, w.workspace_id FROM cc_runs r
           LEFT JOIN cc_run_workspaces w ON w.run_id = r.run_id WHERE r.run_id = ANY(%s::uuid[])""",
        (run_ids,)).fetchall()}
    mine = [r for r in requests if (runs.get(r.get("run_id")) or ("",))[0] in ("embedded", "hybrid")]
    if not mine:
        return
    rows: dict = {}
    for rid, seq, role, slot, trunc, text, prot in conn.execute(
            """SELECT e.request_id::text, e.seq, e.role, e.slot, e.truncated, c.original_text, c.protection
               FROM cc_embedded_content e LEFT JOIN cc_content c ON c.packet_id = e.packet_id
               WHERE e.request_id = ANY(%s::uuid[]) ORDER BY e.request_id, e.seq""",
            ([r["request_id"] for r in mine],)).fetchall():
        rows.setdefault(rid, []).append((seq, role, slot, trunc, text, prot))
    pol: dict = {}
    for r in mine:
        got = rows.get(r["request_id"])
        if got:
            enc = any(p == "encrypted" for *_, p in got)
            state = "encrypted" if enc else ("stored" if can_view else "withheld")
            items = [{"seq": s, "role": ro, "slot": sl, "truncated": bool(t),
                      **({"text": tx} if state == "stored" and p == "redacted" else {})}
                     for s, ro, sl, t, tx, p in got]
        else:
            ws = runs[r["run_id"]][1] or ""
            if ws not in pol:
                pol[ws] = policy(conn, ws) if ws else dict(OFF)
            p = pol[ws]
            state = "sealed" if p["mode"] == "sealed" else ("not_stored_by_policy" if not p["store"] else "not_uploaded")
            items = []
        r["content"] = {"state": state, "why": _WHY[state], "items": items}
