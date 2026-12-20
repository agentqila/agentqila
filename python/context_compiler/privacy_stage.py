"""Works-council mode accessor and the stored-data pseudonym helper.

Thin wrapper: what a mode or an epoch means is Rust's (`cc_telemetry::rules`, `cc_telemetry::keys`, bound as
`_core.telemetry_pseudonymize`). This module only reads the stored profile dict (`telemetry_rules.load`), caches it
for a few seconds and calls the binding. It never returns a raw identifier from a pseudonymous mode: when the
pseudonym cannot be computed the result is `""` and a failure is counted.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from context_compiler import _core, telemetry_rules

logger = logging.getLogger(__name__)

#: Seconds a workspace's profile is cached.
TTL_SECONDS = 5.0
#: Most workspaces kept in each per-workspace table (oldest-first eviction).
MAX_WORKSPACES = 256
#: Seconds before a missing installation key is looked for again.
KEY_RETRY_SECONDS = 5.0
PSEUDONYMOUS_MODES = frozenset({"aggregate_only", "pseudonymised_controlled"})
_MODES = frozenset({"standard", "record_nothing"}) | PSEUDONYMOUS_MODES
#: Domain separation: a session id and a person id with the same text never get the same pseudonym.
PERSON_DOMAIN = "person:"
SESSION_DOMAIN = "session:"
CREDENTIAL_DOMAIN = "credential:"

_clock: Callable[[], float] = time.monotonic
_lock = threading.Lock()
_cache: "OrderedDict[str, Tuple[float, Privacy]]" = OrderedDict()
_last_good: "OrderedDict[str, Privacy]" = OrderedDict()
_source: Optional[Callable[[str], Optional[dict]]] = None
_key_cache: Optional[bytes] = None
_key_next_try = 0.0
#: (checked at, answer) of any_aggregate_only; the last answer survives a read error.
_any_ao: Tuple[float, list] = (-1e18, [])
#: Whether any_aggregate_only_workspaces has EVER read the answer (False: a cold start or only errors so far).
_any_ao_known = False
_counts = {"profile_read_failures": 0, "pseudonym_failures": 0, "source_missing": 0, "malformed_profile": 0,
           "source_unready": 0, "floor_failures": 0}


@dataclass(frozen=True)
class Privacy:
    mode: str = "standard"
    min_group_size: int = 10
    storage_epoch: str = "monthly"
    retention_days: int = 90
    recipient: Optional[dict] = None
    #: True when the stored profile exists but is malformed: pseudonyms are stored, nothing is sealed.
    degraded: bool = False


DEFAULT = Privacy()
DEGRADED = Privacy(mode="pseudonymised_controlled", degraded=True)


def set_source(fn: Optional[Callable[[str], Optional[dict]]]) -> None:
    """Registers the process-level profile source (`fn(workspace) -> profile dict | None`) used when `of` gets no
    connection."""
    global _source
    _source = fn


#: Longest a writer waits for the source's FIRST poll (connect timeout 3 s + statement timeout 3 s), one deadline.
FIRST_POLL_WAIT_S = 6.0
#: Retry interval while no poll has ever succeeded.
UNREADY_RETRY_S = 2.0
#: What a polled source returns while no poll has ever succeeded: `of` reads it as DEGRADED, never as good.
UNREADY = object()


def polled_source(read_all: Callable[[], Optional[dict]], interval_s: float = 15.0,
                  clock: Optional[Callable[[], float]] = None, first_wait_s: float = FIRST_POLL_WAIT_S,
                  retry_s: float = UNREADY_RETRY_S) -> Callable[[str], Any]:
    """A `set_source` function for a host without a connection per write (the proxy recorder): `read_all()` returns
    `{workspace: stored profile}` (`telemetry_rules.load_all`) and is called at most every `interval_s` seconds.

    Fail closed until a poll has succeeded: callers arriving before the first attempt has completed wait for it
    (one shared deadline of `first_wait_s`); while no poll has EVER succeeded the source returns `UNREADY` for every
    workspace (`of`: DEGRADED pseudonymised, not cached, not kept as last good) and retries every `retry_s`. Cost
    (accepted): with a database configured but unreachable at start-up, even Standard workspaces store pseudonyms
    until the first successful poll. After it, refreshes never block, a failed read keeps the previous snapshot and
    a workspace missing from a successful snapshot is absent (Standard). `source.prime()` runs the first read now."""
    state = {"due": 0.0, "snap": {}, "ok": False}
    lock = threading.Lock()
    first = threading.Event()
    tick = clock or time.monotonic

    def _read(now: float) -> None:
        """Caller holds `lock`."""
        try:
            snap = read_all()
            state["snap"], state["ok"] = dict(snap or {}), True
            state["due"] = now + interval_s
        except Exception as e:  # noqa: BLE001 - keep the previous snapshot
            state["due"] = now + (interval_s if state["ok"] else retry_s)
            with _lock:
                _counts["profile_read_failures"] += 1
            logger.warning("privacy profile poll failed (kept the previous): %s", type(e).__name__)
        finally:
            first.set()

    def source(workspace: str) -> Any:
        if not first.is_set():
            deadline = time.monotonic() + first_wait_s
            if lock.acquire(timeout=first_wait_s):
                try:
                    if not first.is_set():
                        _read(tick())
                finally:
                    lock.release()
            else:
                first.wait(max(0.0, deadline - time.monotonic()))
        else:
            now = tick()
            if now >= state["due"] and lock.acquire(blocking=False):
                try:
                    _read(now)
                finally:
                    lock.release()
        if not state["ok"]:
            return UNREADY
        return state["snap"].get(workspace)

    source.prime = lambda: source("")  # type: ignore[attr-defined]
    return source


def _install_key() -> Optional[bytes]:
    from context_compiler import telemetry_guard
    return telemetry_guard.load_or_create_key()


def _key() -> Optional[bytes]:
    """The installation key, read once and kept in memory. A missing key is looked for again after a short backoff
    (so it can appear without a restart, without a disk read per identifier). Never logged."""
    global _key_cache, _key_next_try
    with _lock:
        if _key_cache is not None:
            return _key_cache
        now = _clock()
        if now < _key_next_try:
            return None
    k = _install_key()
    with _lock:
        if k:
            _key_cache = bytes(k)
        else:
            _key_next_try = now + KEY_RETRY_SECONDS
        return _key_cache


def _put(table: "OrderedDict", workspace: str, value: Any) -> None:
    """Caller holds the lock."""
    table[workspace] = value
    table.move_to_end(workspace)
    while len(table) > MAX_WORKSPACES:
        table.popitem(last=False)


def _reset_for_tests() -> None:
    global _source, _key_cache, _key_next_try, _any_ao, _any_ao_known
    with _lock:
        _key_cache, _key_next_try = None, 0.0
        _any_ao = (-1e18, [])
        _any_ao_known = False
        _cache.clear()
        _last_good.clear()
        for k in _counts:
            _counts[k] = 0
    _source = None


def _from_profile(p: Any) -> Privacy:
    """ValueError when the profile is malformed: the Rust validator refuses it, or it is not a mode this module knows."""
    if telemetry_rules.validate(p):
        raise ValueError("profile fails validation")
    mode = p.get("mode", "standard")
    if mode not in _MODES:
        raise ValueError("unknown mode")
    recipients = p.get("recipients") or []
    return Privacy(mode=mode,
                   min_group_size=int(p.get("min_group_size", DEFAULT.min_group_size)),
                   storage_epoch=str(p.get("storage_epoch", DEFAULT.storage_epoch)),
                   retention_days=int(p.get("retention_days", DEFAULT.retention_days)),
                   recipient=recipients[0] if recipients else None)


def of(conn: Any, workspace: str) -> Privacy:
    """The workspace's privacy settings (cached 5 s).

    A read ERROR returns the last good value, else Standard defaults, and counts a failure. A profile that exists
    but is malformed is `pseudonymised_controlled` with `degraded=True` (counted as `malformed_profile`). With
    `conn=None` the registered source is read; without one the last good value (else Standard defaults) is returned
    and `source_missing` is counted once per workspace per TTL."""
    now = _clock()
    with _lock:
        hit = _cache.get(workspace)
        if hit and now - hit[0] < TTL_SECONDS:
            return hit[1]
        if conn is None and _source is None:
            _counts["source_missing"] += 1
            value = _last_good.get(workspace, DEFAULT)
            _put(_cache, workspace, (now, value))
            return value
    good = True
    try:
        if conn is not None:
            state, raw = telemetry_rules.load_state(conn, workspace)
        else:
            raw = _source(workspace)
            state = "unready" if raw is UNREADY else "absent" if raw is None else "ok"
    except Exception as e:  # noqa: BLE001 - a read error keeps the last good value
        logger.warning("privacy profile read failed (%s)", type(e).__name__)
        good = False
        with _lock:
            _counts["profile_read_failures"] += 1
            value = _last_good.get(workspace, DEFAULT)
    else:
        if state == "unready":  # no poll has ever succeeded: fail closed, never cached or kept as good
            with _lock:
                _counts["source_unready"] += 1
            return DEGRADED
        try:
            if state == "absent":
                value = DEFAULT
            elif state == "malformed":
                raise ValueError("stored profile is not an object")
            else:
                value = _from_profile(raw)
        except Exception as e:  # noqa: BLE001 - a profile that exists but is malformed fails closed
            logger.warning("privacy profile malformed (%s)", type(e).__name__)
            value = DEGRADED
            with _lock:
                _counts["malformed_profile"] += 1
    with _lock:
        if good:
            _put(_last_good, workspace, value)
        _put(_cache, workspace, (now, value))
    return value


def any_aggregate_only_workspaces(conn: Any) -> list:
    """The ids of the workspaces that hold a valid `aggregate_only` profile (cached 5 s; degraded or malformed
    profiles do not count). A read error keeps the last answer and is counted: the gate built on it fails open at a
    cold start or while the database cannot be read (the org-wide lists it protects are database queries that fail
    then anyway), and a change is seen by another process within one TTL."""
    global _any_ao, _any_ao_known
    now = _clock()
    with _lock:
        at, last = _any_ao
        if now - at < TTL_SECONDS:
            return list(last)
    try:
        rows = conn.execute("SELECT workspace_id, settings -> %s FROM cc_workspace_settings "
                            "WHERE settings -> %s ->> 'mode' = 'aggregate_only' ORDER BY workspace_id",
                            (telemetry_rules.SETTINGS_KEY, telemetry_rules.SETTINGS_KEY)).fetchall()
        found = []
        for ws, p in rows:
            try:
                if _from_profile(p).mode == "aggregate_only":
                    found.append(ws)
            except Exception:  # noqa: BLE001 - malformed: degraded, not aggregate-only
                pass
    except Exception as e:  # noqa: BLE001
        logger.warning("aggregate-only scan failed (%s)", type(e).__name__)
        with _lock:
            _counts["profile_read_failures"] += 1
            return list(_any_ao[1])
    with _lock:
        _any_ao = (now, found)
        _any_ao_known = True
    return list(found)


def any_aggregate_only_known() -> bool:
    """False until any_aggregate_only_workspaces has read the answer once: a cold start (or only errors so far) means
    the list is NOT known, and a reader that must not guess (the cost floor) fails closed."""
    with _lock:
        return _any_ao_known


def any_aggregate_only(conn: Any) -> bool:
    """Whether ANY workspace of the install is aggregate-only."""
    return bool(any_aggregate_only_workspaces(conn))


def pseudonymous(privacy: Privacy) -> bool:
    """True for the modes whose stored identifiers are pseudonyms (`aggregate_only`, `pseudonymised_controlled`)."""
    return privacy.mode in PSEUDONYMOUS_MODES


def _fail() -> str:
    with _lock:
        _counts["pseudonym_failures"] += 1
    return ""


def _pseudonym(domain: str, conn: Any, workspace: str, value: str, at_ms: Optional[int]) -> str:
    """`value` unchanged in Standard/record_nothing; else its 16-hex pseudonym at `at_ms` (default now). `""` for an
    empty value, and `""` with a counted failure when it cannot be computed (never the raw value)."""
    privacy = of(conn, workspace)
    if not pseudonymous(privacy):
        return value
    if value is None or value == "":
        return ""
    try:
        key = _key()
        if not key:
            return _fail()
        at = int(time.time() * 1000) if at_ms is None else int(at_ms)
        return _core.telemetry_pseudonymize(workspace, privacy.storage_epoch, at, domain + str(value), key)
    except Exception as e:  # noqa: BLE001
        logger.warning("pseudonym failed (%s)", type(e).__name__)
        return _fail()


def person(conn: Any, workspace: str, value: str, at_ms: Optional[int] = None) -> str:
    """A principal identifier: unchanged in Standard/record_nothing, else its domain-separated 16-hex pseudonym."""
    return _pseudonym(PERSON_DOMAIN, conn, workspace, value, at_ms)


def session(conn: Any, workspace: str, value: str, at_ms: Optional[int] = None) -> str:
    """A session or conversation identifier; its pseudonym never equals a person's for the same text."""
    return _pseudonym(SESSION_DOMAIN, conn, workspace, value, at_ms)


def credential(conn: Any, workspace: str, value: str, at_ms: Optional[int] = None) -> str:
    """A credential (token) id: 1:1 with its principal, so it is pseudonymised like one, in its own domain (its
    pseudonym never equals the person's or a session's for the same text). Unchanged in Standard/record_nothing."""
    return _pseudonym(CREDENTIAL_DOMAIN, conn, workspace, value, at_ms)


def people(conn: Any, workspace: str, values: Any, at_ms: Optional[int] = None) -> list:
    """A chain of principal identifiers, each as `person` stores it (Standard: `[str(v) ...]` unchanged)."""
    return [person(conn, workspace, str(v), at_ms) for v in values or ()]


def same_person(conn: Any, workspace: str, stored: Any, raw: Any, at_ms: Optional[int] = None) -> bool:
    """Whether a stored principal (written at `at_ms`) is `raw`: compares the pseudonym in the pseudonymous modes,
    the value itself in Standard. A pseudonym that cannot be made ("") never matches."""
    if not raw:
        return False
    mine = person(conn, workspace, str(raw), at_ms)
    return bool(mine) and stored == mine


def floor_rows(rows: list, min_group_size: int, remainder_people: Optional[int] = None) -> dict:
    """Apply the minimum group size (Rust `privacy_group_floor`). Any failure hides everything (fail closed).

    Returns {"rows", "suppressed_all", "hidden_keys", "folded_into"}; `remainder_people` is the optional distinct count behind the
    hidden groups (counted by the caller over `hidden_keys` of a first pass)."""
    try:
        payload: dict = {"rows": rows, "min": int(min_group_size)}
        if remainder_people is not None:
            payload["remainder_people"] = int(remainder_people)
        out = json.loads(_core.privacy_group_floor(json.dumps(payload)))
        return {"rows": list(out["rows"]), "suppressed_all": bool(out["suppressed_all"]),
                "hidden_keys": list(out.get("hidden_keys", [])),
                "folded_into": dict(out.get("folded_into") or {})}
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except BaseException:  # PyO3 PanicException derives from BaseException
        with _lock:
            _counts["floor_failures"] += 1
        return {"rows": [], "suppressed_all": True, "hidden_keys": [], "folded_into": {}}


def status() -> dict:
    """Counts only."""
    with _lock:
        return dict(_counts)
