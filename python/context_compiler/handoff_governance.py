"""Governed context handoffs between agents (spec: docs/superpowers/specs/2026-10-16-governed-handoff-m1-design.md).

Every decision is made in Rust (crates/cc-handoff-gov, bound as `_core.HandoffGovernor`): sealing, the integrity
check, the built-in checks, the policy controls and their precedence, redaction, restriction inheritance and the
decision record. This module keeps the host chores only: the project key file, the clock, configuration, and
handing each decision record to an audit sink.
"""
from __future__ import annotations

import collections
import inspect
import json
import logging
import os
import secrets
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from context_compiler import _core
from context_compiler.telemetry_guard import load_or_create_key

logger = logging.getLogger("context_compiler.handoff")

KEY_ENV = "CC_HANDOFF_KEY_PATH"
MODE_ENV = "CC_HANDOFF_MODE"
RECORDS_KEPT = 10_000


def default_key_path() -> Path:
    env = os.environ.get(KEY_ENV, "").strip()
    return Path(env) if env else Path.home() / ".context-compiler" / "handoff.key"


def deployment_from_env() -> str:
    """`local` (the default: one person on loopback) or `shared`. CC_HANDOFF_MODE wins; unset, the install mode
    (CC_INSTALL_MODE, context_compiler.catalog) applies. Any other value means shared: the stricter reading wins
    (ruling R1)."""
    value = (os.environ.get(MODE_ENV, "").strip() or os.environ.get("CC_INSTALL_MODE", "")).strip().lower()
    if value in ("", "local"):
        return "local"
    if value != "shared":
        logger.warning("%s is not 'local' or 'shared': treating this install as shared", MODE_ENV)
    return "shared"


class HandoffRefused(ValueError):
    """A package could not be sealed. `code` is the Rust refusal code (`export_not_permitted`, ...)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.code = message.split(":", 1)[0]


def _package_json(package: Any) -> str:
    if isinstance(package, str):
        return package
    if isinstance(package, (bytes, bytearray)):
        return bytes(package).decode("utf-8", errors="replace")
    to_json = getattr(package, "to_json", None)
    if callable(to_json):
        return to_json()
    try:
        return json.dumps(package)
    except (TypeError, ValueError):  # not JSON-serializable: the Rust parser blocks it as malformed_package
        return "{"


class HandoffGovernance:
    """One project's handoff governor. Share one instance between every agent of the project: the replay and
    blocked sets live in it.

    `key`: the 32-byte project key; when None it is read from (or created at) `key_path`, default
    `~/.context-compiler/handoff.key` or `CC_HANDOFF_KEY_PATH`. No key, no governor: RuntimeError.
    `roles`: agent id -> roles (e.g. {"analyst": ["finance"]}). `policy_json`: None for the shipped policy.
    `client` / `provider`: names `cc-policy` knows, for client defaults. `vault_key`: 32 bytes to tokenize PII instead
    of one-way redaction (the decision's `vault_entries` are then the host's to encrypt and store).
    `sink`: anything with `emit_handoff_decision(record)` (PostgresSink has it). `clock`: seconds since the epoch.

    Restart: when `sink` has a callable `handoff_records(project)` returning `(records_json, total_count)`, the
    replay and blocked sets are rebuilt from those stored decision records at construction (in Rust,
    `restore_from_records`, with `total_count` as the decision-id floor). If that fails the governor refuses to
    start (RuntimeError "handoff state unreadable"): it never starts with silently empty sets. Persistence only
    works with a persistent key (`key=` or a key file): with `.ephemeral` the stored packages cannot verify
    after a restart anyway, so use a fixed key for any install that restores.

    `replay` (C3 R4 AG25, SO15): the shared single-use check of a host with replicas, a callable `(package_id) ->
    "inserted" | "conflict" | "error" | "timeout"` (`scale.PostgresSingleUse.insert("handoff", ...)`). It is asked only
    for a package the governor did not block (so the id is a verified one), and its answer is mapped by cc-scale's
    single-use rule (`scale_single_use_decide`): only a row this call inserted admits; a conflict is a replay
    (`replayed`) and an error, a timeout or a raising hook blocks too (`replay_unavailable`): never admitted.

    Record volume: every import creates one decision record, and a host that feeds repeated legacy (unsigned)
    imports creates one each time. Limiting how many decisions such imports can create is the host's job; `.records`
    only keeps the last 10,000 in memory.
    """

    def __init__(self, project: str = "local", *, deployment: Optional[str] = None, key: Optional[bytes] = None,
                 key_path: Any = None, roles: Optional[dict] = None, policy_json: Optional[str] = None,
                 client: str = "sdk", provider: str = "generic", vault_key: Optional[bytes] = None,
                 sink: Any = None, clock: Callable[[], float] = time.time,
                 replay: Optional[Callable[[str], str]] = None):
        if key is None:
            path = key_path or default_key_path()
            key = load_or_create_key(path)
            if key is None:
                raise RuntimeError("no handoff key: governed handoffs need a readable 32-byte key file "
                                   f"(fix {path} or set {KEY_ENV})")
        self.project = project
        self.deployment = deployment or deployment_from_env()
        config = {"project": project, "deployment": self.deployment, "client": client, "provider": provider,
                  "roles": {agent: sorted(set(r)) for agent, r in (roles or {}).items()}}
        self._gov = _core.HandoffGovernor(json.dumps(config), key, policy_json, vault_key, secrets.token_bytes(16))
        self._sink = sink
        self._clock = clock
        self._replay = replay
        self.records: collections.deque = collections.deque(maxlen=RECORDS_KEPT)
        self._warned_engine_error = False
        self._restore_from_sink()

    def _restore_from_sink(self) -> None:
        load = getattr(self._sink, "handoff_records", None) if self._sink is not None else None
        if not callable(load):
            if self._sink is not None and callable(getattr(self._sink, "emit_handoff_decision", None)):
                logger.warning("handoff sink stores decisions but cannot restore them: replay protection and "
                               "the blocked set start empty after a restart")
            return
        try:
            now = self._now()
            if "now" in inspect.signature(load).parameters:  # the sink filters live replay entries by our clock
                records_json, total = load(self.project, now=now)
            else:  # a sink whose handoff_records takes the project only
                records_json, total = load(self.project)
            self._gov.restore_from_records(records_json, now, int(total))
        except Exception as e:
            logger.error("handoff state could not be restored (%s): refusing to start", type(e).__name__)
            raise RuntimeError("handoff state unreadable") from None

    @classmethod
    def ephemeral(cls, project: str = "local", **kwargs: Any) -> "HandoffGovernance":
        """A governor with a random in-memory key (never written): packages it seals verify only in this process."""
        return cls(project, key=secrets.token_bytes(32), **kwargs)

    def _now(self) -> int:
        return int(self._clock())

    @property
    def policy(self) -> dict:
        """{"id", "version", "digest"} of the policy in force."""
        return json.loads(self._gov.policy_ref())

    def seal(self, sender: str, recipients: Iterable[str], items: list, ttl_s: int = 3600,
             package_id: Optional[str] = None) -> str:
        """Seal `items` (item dicts) from `sender` for `recipients`. Returns the package JSON to hand over.
        Raises HandoffRefused when Rust refuses (an item that may not be passed on, an original that may not
        leave, a bad id or ttl)."""
        draft = {"package_id": package_id or uuid.uuid4().hex, "sender": sender, "recipients": list(recipients),
                 "ttl_s": int(ttl_s), "items": list(items)}
        try:
            return self._gov.seal(json.dumps(draft), self._now())
        except ValueError as e:
            raise HandoffRefused(str(e)) from None

    def _shared_replay(self, package_id: Any) -> Optional[str]:
        """None when the shared store admits `package_id`, else the block code (`replayed`, `replay_unavailable`)."""
        try:
            shared = str(self._replay(str(package_id)))
            outcome = _core.scale_single_use_decide(False, shared)
        except Exception as e:  # noqa: BLE001 - a hook or core failure never admits; the type name only
            logger.warning("handoff replay check failed: %s", type(e).__name__)
            return "replay_unavailable"
        return None if outcome == "admit" else "replayed" if outcome == "replay" else "replay_unavailable"

    @staticmethod
    def _blocked_by(decision: dict, code: str) -> dict:
        """The decision as the governor's own replay block reads (verdict `block`, no items released, every item
        `blocked`, the one builtin reason), for a package the shared store refused."""
        record = dict(decision["record"])
        record.update(verdict="block", controls={}, shadow=[], findings=[],
                      reasons=[{"code": code, "effect": "block", "rule_id": "builtin.replayed", "rule_version": 1,
                                "tier": "builtin"}],
                      items=[{k: v for k, v in it.items() if k != "digest_out"} | {"action": "blocked"}
                             for it in record.get("items") or ()])
        return {"verdict": "block", "record": record, "items": [], "vault_entries": []}

    def import_package(self, package: Any, recipient: str, *, annotate: Optional[dict] = None) -> dict:
        """Decide one import. `package`: package JSON (str/bytes), a ContextPackage, or a dict. Returns
        {"verdict": "allow"|"redact"|"block", "record": {...}, "items": [...], "vault_entries": [...]}. Never raises
        for a bad package: it is blocked and recorded. With a `replay` hook a package the governor did not block is
        also checked in the shared single-use store (see the class). `annotate`: ids (never content) added to the copy
        of the record the sink stores, e.g. `{"a2a_task": <gateway task id>}`."""
        decision = json.loads(self._gov.import_package(_package_json(package), recipient, self._now()))
        if self._replay is not None and decision["verdict"] != "block":
            code = self._shared_replay(decision["record"].get("package_id"))
            if code is not None:
                decision = self._blocked_by(decision, code)
        record = decision["record"]
        self.records.append(record)
        emit = getattr(self._sink, "emit_handoff_decision", None) if self._sink is not None else None
        if emit is not None:
            try:
                emit({**record, **{k: v for k, v in (annotate or {}).items() if isinstance(v, (str, int))}})
            except Exception as e:  # the decision stands; only its storage failed
                logger.warning("handoff decision %s not stored (%s)", record["decision_id"], type(e).__name__)
        if any(r["code"] == "engine_error" for r in record["reasons"]) and not self._warned_engine_error:
            self._warned_engine_error = True
            logger.warning("handoff import failed closed (engine_error). If the blocked or replay set is full, "
                           "handoff imports are blocked until an operator restores or clears the set "
                           "(HandoffGovernance.clear_blocked); this is logged once per governor")
        if decision["verdict"] == "block":
            logger.warning("handoff to %s blocked: %s", record["recipient"],
                           ", ".join(r["code"] for r in record["reasons"]))
        elif any(r["effect"] == "warn" for r in record["reasons"]):
            logger.warning("unverified (legacy) package imported by %s: allowed on a local install only",
                           record["recipient"])
        return decision

    def compress_item(self, item: dict, level: str = "O2") -> dict:
        """A compressed copy of `item` that inherits every restriction (Rust). Raises ValueError(code)."""
        return json.loads(self._gov.compress_item(json.dumps(item), level))

    def blocked(self) -> list:
        """The blocked set (ids and keyed digests only), for persisting."""
        return json.loads(self._gov.blocked())

    def restore_blocked(self, entries: list) -> None:
        self._gov.restore_blocked(json.dumps(entries))

    def clear_blocked(self, actor: str, reason: str) -> None:
        """Operator action: empty the blocked set. This removes the guarantee that blocked content never comes
        back, so it needs a named `actor` and a `reason` (both non-empty), is audited, and never runs on its own.
        The audit record goes to `sink.emit_handoff_operator_event(record)` when the sink has it (if that raises,
        nothing is cleared); otherwise a WARNING is logged."""
        if not isinstance(actor, str) or not actor.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("clear_blocked needs a non-empty actor and reason")
        entries = len(self.blocked())
        record = {"schema": "cc.handoff.operator/1", "action": "clear_blocked", "project": self.project,
                  "at": self._now(), "actor": actor.strip(), "reason": reason.strip(), "cleared_entries": entries}
        emit = getattr(self._sink, "emit_handoff_operator_event", None) if self._sink is not None else None
        if callable(emit):
            emit(record)
        else:
            logger.warning("handoff blocked set cleared by %s (%d entries): %s", record["actor"], entries,
                           record["reason"])
        self._gov.clear_blocked()


_default: Optional[HandoffGovernance] = None
_default_lock = threading.Lock()


def default_governance() -> HandoffGovernance:
    """The governance interceptors use when none was given: project `local`, deployment from CC_HANDOFF_MODE, and a
    random in-memory key, so packages it seals verify only inside this process and no key file is written."""
    global _default
    with _default_lock:
        if _default is None:
            _default = HandoffGovernance.ephemeral()
        return _default
