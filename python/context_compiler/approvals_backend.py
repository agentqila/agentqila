"""The approvals backend interface (slice 8, part B): where registration requests live and move.

Responsibilities (docs/registry-approvals.md):
- `registry_authz` (Rust `decide`) says WHO MAY act at a scope. The routes ask it BEFORE any backend method is called.
- The approvals engine (CapMesh, behind a backend) says WHAT THE RULES REQUIRE: quorum, stages, separation of duties,
  two-key, delegation windows, the explanation text.
- The dashboard shows the queue and sends the person's action.

A backend never learns who may do what; it is told who acts (`principal`: the authenticated actor, built from the
session) and applies the rules. Every change carries `expected_version` (compare-and-set): a stale one is
`stale_request` (409). `reason` is required for every change.

`FakeApprovalsBackend` is in memory, for tests and demos; it applies a small copy of the engine's rules (one approval
from someone other than the submitter, two keys across organizations) and nothing else. `RemoteCapMeshBackend` is a stub
until slice 9 wires CapMesh's REST: every call raises `approvals_unavailable`.
"""
from __future__ import annotations

import copy
import itertools
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Optional

ACTIONS = ("approve", "reject", "request_changes", "comment", "delegate", "withdraw", "revoke")
OPEN_STATUSES = ("pending_review", "in_workflow", "changes_requested")
STATUSES = ("pending_review", "in_workflow", "changes_requested", "approved", "rejected", "withdrawn", "revoked")


class ApprovalError(Exception):
    """A refusal with a stable code and the HTTP status a route answers."""

    STATUS = {"not_found": 404, "stale_request": 409, "illegal_transition": 409, "separation_of_duties": 409,
              "already_acted": 409, "approvals_unavailable": 503, "invalid_request": 422, "reason_required": 422}

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.status = self.STATUS.get(code, 400)


class ApprovalsBackend(ABC):
    """The operations the dashboard needs. `principal` is the actor dict of `registry_authz.actor_for`."""

    #: Whether a real approvals engine is behind this backend (false for the stub: the page says so).
    connected: bool = False
    name: str = "none"

    @abstractmethod
    def list_requests(self, filters: dict, principal: dict) -> list: ...

    @abstractmethod
    def get_request(self, request_id: str) -> dict: ...

    @abstractmethod
    def approve(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...

    @abstractmethod
    def reject(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...

    @abstractmethod
    def request_changes(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...

    @abstractmethod
    def comment(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...

    @abstractmethod
    def delegate(self, request_id: str, principal: dict, reason: str, expected_version: int, to: str = "") -> dict: ...

    @abstractmethod
    def withdraw(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...

    @abstractmethod
    def revoke(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict: ...


class RemoteCapMeshBackend(ApprovalsBackend):
    """CapMesh's REST, wired in slice 9. Until then nothing is connected and every call says so."""

    connected = False
    name = "capmesh (not wired)"

    def __init__(self, base_url: str = ""):
        self.base_url = base_url

    def _no(self, *a: Any, **k: Any) -> Any:
        raise ApprovalError("approvals_unavailable", "No approvals backend is connected: the CapMesh connection arrives with slice 9.")

    list_requests = get_request = approve = reject = request_changes = comment = delegate = withdraw = revoke = _no  # type: ignore[assignment]


class FakeApprovalsBackend(ApprovalsBackend):
    """In-memory requests for tests. `seed()` adds one; the rest is the contract."""

    connected = True
    name = "in-memory (test)"

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._rows: dict = {}
        self._seq = itertools.count(1)

    # --- test setup ---------------------------------------------------------------------------------------------
    def seed(self, *, name: str, scope: str, org: str = "org_default", submitter: str = "submitter", owner: str = "",
             environment: Optional[str] = None, kind: str = "agent", status: str = "pending_review",
             partner_org: str = "", partner_scope: str = "", asset_namespace: str = "", id: str = "") -> dict:
        rid = id or f"apr_{next(self._seq)}"
        row = {"id": rid, "name": name, "kind": kind, "scope": scope, "asset_namespace": asset_namespace, "org": org,
               "partner_org": partner_org, "partner_scope": partner_scope, "environment": environment,
               "submitter": submitter, "owner": owner or submitter, "status": status, "version": 1, "keys": {},
               "delegates": [], "events": [self._event(submitter, "submitted", "")]}
        self._explain(row)
        with self._lock:
            self._rows[rid] = row
        return copy.deepcopy(row)

    # --- helpers ------------------------------------------------------------------------------------------------
    def _event(self, actor: str, action: str, reason: str) -> dict:
        return {"at": self._clock(), "actor": actor, "action": action, "reason": reason}

    @staticmethod
    def _explain(row: dict) -> None:
        s = row["status"]
        if s in OPEN_STATUSES and row.get("partner_org"):
            have = sorted(row["keys"])
            need = [o for o in (row["org"], row["partner_org"]) if o not in row["keys"]]
            row["explain"] = (f"Waiting for two keys: an approver from each organization. Held by: {', '.join(have) or 'nobody yet'}. "
                              f"Still needed from: {', '.join(need)}. The submitter and owner cannot approve.")
        elif s == "pending_review":
            row["explain"] = "Waiting for one approval from an approver of this scope. The submitter and owner cannot approve."
        elif s == "changes_requested":
            row["explain"] = "A reviewer asked for changes. The submitter edits and resubmits."
        elif s == "approved":
            row["explain"] = "Approved: all required approvals are recorded."
        elif s == "rejected":
            row["explain"] = "Rejected by a reviewer. This is final."
        elif s == "withdrawn":
            row["explain"] = "Withdrawn by the submitter."
        elif s == "revoked":
            row["explain"] = "Revoked after approval. It no longer resolves."
        else:
            row["explain"] = ""
        row["two_key"] = {"required": bool(row.get("partner_org")), "held": sorted(row["keys"].items())} if row.get("partner_org") else None

    def _row(self, rid: str, expected_version: Optional[int]) -> dict:
        row = self._rows.get(rid)
        if row is None:
            raise ApprovalError("not_found")
        if expected_version is not None and int(expected_version) != row["version"]:
            raise ApprovalError("stale_request", "This request changed since you opened it. Reload and try again.")
        return row

    def _commit(self, row: dict, actor: str, action: str, reason: str) -> dict:
        if not str(reason or "").strip():
            raise ApprovalError("reason_required", "A reason is required.")
        row["events"].append(self._event(actor, action, reason.strip()))
        row["version"] += 1
        self._explain(row)
        return copy.deepcopy(row)

    # --- reads --------------------------------------------------------------------------------------------------
    def list_requests(self, filters: dict, principal: dict) -> list:
        view, status, q = filters.get("view", "all"), filters.get("status", ""), str(filters.get("q", "")).lower()
        sub, org = principal.get("sub", ""), principal.get("org", "")
        out = []
        with self._lock:
            rows = [copy.deepcopy(r) for r in self._rows.values()]
        for r in rows:
            if org not in (r["org"], r["partner_org"]):
                continue  # a request of other organizations is not visible
            if view == "mine" and r["submitter"] != sub:
                continue
            if view == "pending" and r["status"] not in OPEN_STATUSES:
                continue
            if status and r["status"] != status:
                continue
            if q and q not in f"{r['name']} {r['scope']} {r['submitter']}".lower():
                continue
            out.append(r)
        return sorted(out, key=lambda r: r["id"])

    def get_request(self, request_id: str) -> dict:
        with self._lock:
            return copy.deepcopy(self._row(request_id, None))

    # --- changes ------------------------------------------------------------------------------------------------
    def approve(self, request_id: str, principal: dict, reason: str, expected_version: int) -> dict:
        with self._lock:
            row = self._row(request_id, expected_version)
            sub, org = principal.get("sub", ""), principal.get("org", "")
            if row["status"] not in OPEN_STATUSES:
                raise ApprovalError("illegal_transition", f"A {row['status']} request cannot be approved.")
            if sub in (row["submitter"], row["owner"]):
                raise ApprovalError("separation_of_duties", "The submitter and the owner cannot approve their own request.")
            if org not in (row["org"], row["partner_org"]):
                raise ApprovalError("separation_of_duties", "This approver belongs to neither organization.")
            if org in row["keys"]:
                raise ApprovalError("already_acted", "This organization already holds its key.")
            if sub in row["keys"].values():
                raise ApprovalError("separation_of_duties", "One person cannot hold both keys.")
            row["keys"][org] = sub
            if not row["partner_org"] or {row["org"], row["partner_org"]} <= set(row["keys"]):
                row["status"] = "approved"
            return self._commit(row, sub, "approved", reason)

    def _close(self, request_id: str, principal: dict, reason: str, expected_version: int, status: str, action: str,
               allowed_from: tuple = OPEN_STATUSES) -> dict:
        with self._lock:
            row = self._row(request_id, expected_version)
            if row["status"] not in allowed_from:
                raise ApprovalError("illegal_transition", f"A {row['status']} request cannot be {action}.")
            if action == "withdrawn" and principal.get("sub") != row["submitter"]:
                raise ApprovalError("separation_of_duties", "Only the submitter withdraws a request.")
            if action == "rejected" and principal.get("sub") in (row["submitter"], row["owner"]):
                raise ApprovalError("separation_of_duties", "The submitter and the owner cannot decide their own request.")
            row["status"] = status
            return self._commit(row, principal.get("sub", ""), action, reason)

    def reject(self, request_id, principal, reason, expected_version):
        return self._close(request_id, principal, reason, expected_version, "rejected", "rejected")

    def request_changes(self, request_id, principal, reason, expected_version):
        return self._close(request_id, principal, reason, expected_version, "changes_requested", "changes_requested")

    def withdraw(self, request_id, principal, reason, expected_version):
        return self._close(request_id, principal, reason, expected_version, "withdrawn", "withdrawn")

    def revoke(self, request_id, principal, reason, expected_version):
        return self._close(request_id, principal, reason, expected_version, "revoked", "revoked", ("approved",))

    def comment(self, request_id, principal, reason, expected_version):
        with self._lock:
            row = self._row(request_id, expected_version)
            return self._commit(row, principal.get("sub", ""), "commented", reason)

    def delegate(self, request_id, principal, reason, expected_version, to: str = ""):
        with self._lock:
            row = self._row(request_id, expected_version)
            if row["status"] not in OPEN_STATUSES:
                raise ApprovalError("illegal_transition", f"A {row['status']} request cannot be delegated.")
            if not to or to in (row["submitter"], row["owner"]):
                raise ApprovalError("separation_of_duties", "Delegate to a named person who is not the submitter or the owner.")
            row["delegates"].append({"from": principal.get("sub", ""), "to": to})
            return self._commit(row, principal.get("sub", ""), f"delegated to {to}", reason)
