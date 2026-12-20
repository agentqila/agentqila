"""Custody of pseudonymised principals (telemetry stage 2, decisions 8 and 9 of
docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md).

- Sealed copy: in `pseudonymised_controlled` with a recipient public key (and a profile that is not degraded), the
  run's raw principal is also stored sealed to that key (`cc_run_workspaces.principal_sealed`, an `enc1:` token). The
  server holds only the public key, so it can never read the copy back. Every other mode stores NULL; a seal failure
  stores NULL and counts, never the raw value.
- Re-identification is dual control: a request names a stored pseudonym and a reason; two DISTINCT custodians
  (neither the requester) approve; a custodian releases the sealed tokens once, before the request expires, and opens
  them offline with the private key (`python -m context_compiler.privacy_custody open`).
- Retention: `purge` deletes expired requests (and their approvals) and clears sealed copies older than the profile's
  `retention_days`.

Who holds the custodian role is decided by the Rust catalog (`custodian`, actions `privacy_reident_*`); the route layer
passes `is_custodian`. Every transition appends a `cc_privacy_audit` row with digests only (never a raw principal or a
token). Pseudonymised data is personal data: it is never called anonymous here or in what this module returns."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import threading
import unicodedata
import uuid
from datetime import datetime
from typing import Any, List, Optional

from context_compiler import _core, privacy_stage

logger = logging.getLogger(__name__)

MIN_REASON, MAX_REASON = 10, 500
#: Longest life of a request, whatever the profile's retention.
MAX_REQUEST_DAYS = 30
REQUESTED, APPROVED, RELEASED = "requested", "approved", "released"
#: Distinct custodian approvals that move a request to `approved`.
APPROVALS_NEEDED = 2
_PSEUDONYM = re.compile(r"[0-9a-f]{16}")

_lock = threading.Lock()
_counts = {"seal_failures": 0}


class CustodyError(ValueError):
    """A refused custody step; `code` is stable (`reason`, `actor`, `unknown_pseudonym`, `not_found` (also a non-custodian
    approving or releasing, so ids cannot be probed),
    `self_approval`, `already_approved`, `not_pending`, `not_approved`, `already_released`, `expired`)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def status() -> dict:
    """Counts only."""
    with _lock:
        return dict(_counts)


# --- sealed copies --------------------------------------------------------------------------------------------------

def seal_principal(conn_or_privacy: Any, workspace: str, raw_principal: Optional[str]) -> Optional[str]:
    """The `enc1:` token of `raw_principal` sealed to the workspace's recipient, or None: None unless the mode is
    `pseudonymised_controlled`, the profile has a recipient and is not degraded. A failure is counted and is None."""
    privacy = (conn_or_privacy if isinstance(conn_or_privacy, privacy_stage.Privacy)
               else privacy_stage.of(conn_or_privacy, workspace))
    if privacy.mode != "pseudonymised_controlled" or privacy.degraded or not privacy.recipient or not raw_principal:
        return None
    try:
        r = privacy.recipient
        return _core.telemetry_seal(str(raw_principal), str(r["key_id"]), str(r["public_key"]))
    except Exception as e:  # noqa: BLE001 - fail closed: no copy, never the raw value
        logger.warning("principal seal failed (%s)", type(e).__name__)
        with _lock:
            _counts["seal_failures"] += 1
        return None


# --- audit ----------------------------------------------------------------------------------------------------------

def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _audit(conn: Any, workspace: str, actor: str, kind: str, request_id: Optional[str], after: dict) -> None:
    """before_digest: the request id's digest (or of the workspace for a purge); after_digest: the new state's digest.
    Digests only (callers never put a principal or token in `after`)."""
    conn.execute("""INSERT INTO cc_privacy_audit (workspace_id, actor, kind, before_digest, after_digest)
                    VALUES (%s, %s, %s, %s, %s)""",
                 (workspace, str(actor)[:255], kind, _digest({"request": request_id, "workspace": workspace}),
                  _digest(after)))


# --- identities -----------------------------------------------------------------------------------------------------

def _canon(principal: Any) -> str:
    """The comparable and stored form of an acting account: Unicode NFC, casefolded, stripped, then capped at 255
    characters (so a long name cannot slip past by truncating differently). CustodyError("actor") when empty."""
    if not isinstance(principal, str):
        raise CustodyError("actor")
    c = unicodedata.normalize("NFC", unicodedata.normalize("NFC", principal).casefold()).strip()[:255]
    if not c:
        raise CustodyError("actor")
    return c


# --- requests -------------------------------------------------------------------------------------------------------

def _uuid(value: Any) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise CustodyError("not_found") from None


def request(conn: Any, workspace: str, requester: str, pseudonym: str, reason: str) -> str:
    """A new request id. The reason is 10..500 characters; the pseudonym must be one stored for this workspace WITH
    a sealed copy (a raw name never is; rows migrated from raw have no sealed copy and cannot be re-identified: they
    are refused like an unknown pseudonym). It expires after the profile's retention_days, at most 30 days.

    A pseudonym is per storage epoch (privacy_stage: the pseudonym key rotates with `storage_epoch`), so one request
    covers the runs stored under THAT epoch's pseudonym only; the same person in another epoch has another pseudonym
    and needs its own request. The reason is free text and may itself contain personal data: it is stored in plain
    text in cc_reident_requests (erased and purged with the request) and never written to the audit."""
    reason = reason.strip() if isinstance(reason, str) else ""
    if not MIN_REASON <= len(reason) <= MAX_REASON:
        raise CustodyError("reason")
    if not isinstance(pseudonym, str) or not _PSEUDONYM.fullmatch(pseudonym) or not conn.execute(
            "SELECT 1 FROM cc_run_workspaces WHERE workspace_id = %s AND principal_id = %s "
            "AND principal_sealed IS NOT NULL LIMIT 1",
            (workspace, pseudonym)).fetchone():
        raise CustodyError("unknown_pseudonym")
    try:
        days = max(1, min(int(privacy_stage.of(conn, workspace).retention_days), MAX_REQUEST_DAYS))
    except (TypeError, ValueError):
        days = MAX_REQUEST_DAYS
    requester = _canon(requester)
    rid = str(uuid.uuid4())
    with conn.transaction():
        conn.execute("""INSERT INTO cc_reident_requests (id, workspace_id, requested_by, reason, subject_pseudonym,
                        status, created_at, expires_at) VALUES (%s, %s, %s, %s, %s, %s, NOW(),
                        NOW() + make_interval(days => %s))""",
                     (rid, workspace, requester, reason, pseudonym, REQUESTED, days))
        _audit(conn, workspace, requester, "reident_request", rid, {"status": REQUESTED, "days": days})
    return rid


def _locked(conn: Any, workspace: str, rid: str):
    """The request row (requested_by, subject_pseudonym, status, expired) under its advisory lock; not_found when it
    is not this workspace's."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("cc_reident:" + rid,))
    row = conn.execute("""SELECT requested_by, subject_pseudonym, status, expires_at <= NOW()
                          FROM cc_reident_requests WHERE id = %s AND workspace_id = %s FOR UPDATE""",
                       (rid, workspace)).fetchone()
    if row is None:
        raise CustodyError("not_found")
    return row


def approve(conn: Any, workspace: str, request_id: str, approver: str, is_custodian: bool) -> str:
    """The request's status after this approval (`requested` or `approved`). The approver must be a custodian, not
    the requester, and not an earlier approver; an expired or no longer pending request refuses."""
    if is_custodian is not True:  # before any lookup: a non-custodian cannot probe request ids
        raise CustodyError("not_found")
    approver = _canon(approver)
    rid = _uuid(request_id)
    with conn.transaction():
        requested_by, _, state, expired = _locked(conn, workspace, rid)
        if approver == _canon(requested_by):
            raise CustodyError("self_approval")
        if state != REQUESTED:
            raise CustodyError("not_pending")
        if expired:
            raise CustodyError("expired")
        if conn.execute("SELECT 1 FROM cc_reident_approvals WHERE request_id = %s AND approver = %s",
                        (rid, approver)).fetchone():
            raise CustodyError("already_approved")
        conn.execute("INSERT INTO cc_reident_approvals (request_id, approver, workspace_id) VALUES (%s, %s, %s)",
                     (rid, approver, workspace))
        n = conn.execute("SELECT count(*) FROM cc_reident_approvals WHERE request_id = %s", (rid,)).fetchone()[0]
        new = APPROVED if n >= APPROVALS_NEEDED else REQUESTED
        if new != state:
            conn.execute("UPDATE cc_reident_requests SET status = %s WHERE id = %s", (new, rid))
        _audit(conn, workspace, approver, "reident_approve", rid, {"status": new, "approvals": n})
    return new


def release(conn: Any, workspace: str, request_id: str, custodian: str, is_custodian: bool) -> List[str]:
    """The distinct sealed tokens stored for the request's pseudonym; marks it `released` in the same transaction
    (single use). Needs a custodian (not the requester), status `approved`, not expired."""
    if is_custodian is not True:  # before any lookup: a non-custodian cannot probe request ids
        raise CustodyError("not_found")
    custodian = _canon(custodian)
    rid = _uuid(request_id)
    with conn.transaction():
        requested_by, pseudonym, state, expired = _locked(conn, workspace, rid)
        if custodian == _canon(requested_by):
            raise CustodyError("self_approval")
        if state == RELEASED:
            raise CustodyError("already_released")
        if state != APPROVED:
            raise CustodyError("not_approved")
        if expired:
            raise CustodyError("expired")
        tokens = [r[0] for r in conn.execute(
            """SELECT DISTINCT principal_sealed FROM cc_run_workspaces WHERE workspace_id = %s
               AND principal_id = %s AND principal_sealed IS NOT NULL ORDER BY 1""", (workspace, pseudonym))]
        conn.execute("UPDATE cc_reident_requests SET status = %s, released_at = NOW() WHERE id = %s",
                     (RELEASED, rid))
        _audit(conn, workspace, custodian, "reident_release", rid, {"status": RELEASED, "tokens": len(tokens)})
    return tokens


def list_requests(conn: Any, workspace: str) -> List[dict]:
    """The workspace's requests, newest first, with their approvers: no sealed token, no raw principal."""
    rows = conn.execute(
        """SELECT r.id, r.requested_by, r.reason, r.subject_pseudonym, r.status, r.created_at, r.expires_at,
                  r.released_at, r.expires_at <= NOW(),
                  COALESCE((SELECT json_agg(a.approver ORDER BY a.ts, a.approver) FROM cc_reident_approvals a
                            WHERE a.request_id = r.id), '[]'::json)
           FROM cc_reident_requests r WHERE r.workspace_id = %s ORDER BY r.created_at DESC, r.id""",
        (workspace,)).fetchall()
    keys = ("id", "requested_by", "reason", "subject_pseudonym", "status", "created_at", "expires_at",
            "released_at", "expired", "approvers")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["id"] = str(d["id"])
        d["approvers"] = list(d["approvers"] if not isinstance(d["approvers"], str) else json.loads(d["approvers"]))
        out.append(d)
    return out


def purge(conn: Any, workspace: str, now: Optional[datetime] = None) -> dict:
    """Retention: delete expired requests and their approvals; clear sealed copies older than the profile's
    retention_days. `{"requests", "approvals", "sealed_cleared"}`; one audit row when anything changed."""
    try:
        days = int(privacy_stage.of(conn, workspace).retention_days)
        if days < 1:
            raise ValueError
    except (TypeError, ValueError):
        days = privacy_stage.DEFAULT.retention_days
    with conn.transaction():
        at = now if now is not None else conn.execute("SELECT NOW()").fetchone()[0]
        approvals = conn.execute(
            """DELETE FROM cc_reident_approvals WHERE workspace_id = %s AND request_id IN
               (SELECT id FROM cc_reident_requests WHERE workspace_id = %s AND expires_at <= %s)""",
            (workspace, workspace, at)).rowcount
        requests = conn.execute("DELETE FROM cc_reident_requests WHERE workspace_id = %s AND expires_at <= %s",
                                (workspace, at)).rowcount
        cleared = conn.execute(
            """UPDATE cc_run_workspaces SET principal_sealed = NULL WHERE workspace_id = %s
               AND principal_sealed IS NOT NULL AND attributed_at < %s - make_interval(days => %s)""",
            (workspace, at, days)).rowcount
        out = {"requests": requests, "approvals": approvals, "sealed_cleared": cleared}
        if any(out.values()):
            _audit(conn, workspace, "system", "reident_purge", None, out)
    return out


# --- offline CLI ----------------------------------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    """`open --token <enc1...> --key-file <path>`: print the plaintext. The private key is read from the file, never
    from the command line; a failure prints one fixed line (never the token or the key) and returns 2."""
    ap = argparse.ArgumentParser(prog="python -m context_compiler.privacy_custody")
    sub = ap.add_subparsers(dest="cmd", required=True)
    op = sub.add_parser("open", help="open a released sealed token with the custodian's private key (offline)")
    op.add_argument("--token", required=True)
    op.add_argument("--key-file", required=True)
    args = ap.parse_args(argv)
    try:
        with open(args.key_file, encoding="utf-8") as f:
            key = f.read().strip()
        print(_core.telemetry_seal_open(args.token, key))
        return 0
    except (OSError, ValueError):
        print("cannot open the token with this key file", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
