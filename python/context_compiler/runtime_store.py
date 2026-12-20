"""C3 R3 embedded SDK control-plane storage (plan 2026-10-22-c3-r3-embedded-sdk, EM3, EM13, EM15, EM16, EM28): the
`-- C3 R3 embedded SDK` tables of catalog_store.CATALOG_SCHEMA_SQL. Postgres I/O only: lease sizes are cc-embed's
(`lease_size` through context_compiler.embedded_core) and prices are cc-rules' (the proxy's budget book pricing,
`budget_sync.new_book().charge`); this module stores and sums.

Each function takes the caller's connection and runs in the caller's transaction; the caller commits (and rolls back
on any exception). Refusals raise RuntimeStoreError with a fixed code that never echoes input. Rows hold ids, codes
and numbers only (no token, prompt, key or cost figure from a host).

- Placement (`cc_workspace_runtime`, EM3): one row per workspace, `proxy_only` when there is none (fail closed). A
  change is audited (`runtime.set`) and withdraws (`cc_auth_meta.epoch` bump and `NOTIFY cc_auth`), so every replica
  drops cached credentials and every SDK's epoch poll refetches its bundle.
- Leases (`cc_budget_leases`, EM13): `grant_lease` locks the workspace's budget row (`SELECT ... FOR UPDATE`), so two
  grants for one workspace are serialised, then reads the period's spend (the ledger) and reservations (active
  leases) and asks cc-embed for the size. The `exhausted` flag is stored on every row and carried into the next grant
  of the period while the budget's limit and enforcement are unchanged (the proxy's sticky exhaustion: a raised
  limit unblocks, a dip in spend does not).
- Money (EM15). Every priced usage row of a workspace is charged once (`cc_runtime_charges`, key (workspace,
  request_id)) into the workspace's `cc_budget_ledger` row under the replica id `embedded`, and onto its lease's
  `used_micros`. What every budget read adds (`cost_store.read_book` / `ledger_totals`): each *active* lease's unused
  part, `GREATEST(micros - used_micros, 0)`, so an active lease counts as spent in full and nothing is counted twice.
  Settling a lease drops that reservation (its usage is already in the ledger). An active lease past its expiry is
  charged in full by `expire_leases`: its unused part goes into the ledger (`excess_micros`) and the lease becomes
  `expired_charged`; usage arriving later is absorbed by that excess first. `correct_lease` (or a settlement) within
  24 h of the expiry takes the remaining excess back out (`corrected`); later, both and any usage naming the lease are
  refused `lease_settlement_late` and the full charge stands.
- Hosts (`cc_runtime_hosts`, EM28): bound to the first workspace and principal that report them; another one using
  the same host id is refused `host_conflict` (a host cannot touch another workspace's row).
- Batches (`cc_runtime_batches`, EM16): an idempotency key per host (`<host_id>/<key>`), claimed in the upload's
  transaction; a repeated key returns the stored counts.

RLS (rls.py): placement, leases, hosts and charges carry `workspace_id` (direct); batches reach their workspace
through their host. Retention (metrics.postgres): batches 7 days; leases and charges at least 62 days (the period
and the one before it); hosts by `last_seen` with the general retention."""
from __future__ import annotations

import re
import secrets
import time
from typing import Any, Iterable, Optional

from context_compiler import budget_sync, budgets, embedded_core
from context_compiler import cost_store as cs
from context_compiler.workspace_store import withdraw

TABLES = ("cc_workspace_runtime", "cc_runtime_hosts", "cc_budget_leases", "cc_runtime_charges", "cc_runtime_batches")
PLACEMENTS = ("proxy_only", "proxy_or_embedded")
DEFAULTS = {"placement": "proxy_only", "bundle_ttl_s": 120, "max_lease_micros": 2_000_000}
TTL_RANGE = (30, 300)
#: The largest budget in micro-dollars (cost_store.MAX_LIMIT_USD), also the largest lease (cc-embed's range).
MAX_LEASE_MICROS = 10_000_000 * 1_000_000
LEASE_TTL_S = 60
#: How long after its expiry an expired lease may still be corrected (EM15).
CORRECTION_S = 24 * 3600
#: The ledger replica id embedded charges are written under.
EMBEDDED_REPLICA = "embedded"
LANGUAGES = ("python", "node")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
#: A principal id: a user name (workspace_store.USERNAME_RE keeps an email's or UPN's '@') or an id (cc-embed's
#: `is_principal`).
PRINCIPAL_RE = re.compile(r"[A-Za-z0-9_.:@-]{1,128}")
HOST_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
LEASE_RE = re.compile(r"lease_[0-9a-f]{24}")
VERSION_RE = re.compile(r"[A-Za-z0-9_.+-]{0,32}")
BUILD_RE = re.compile(r"[A-Za-z0-9_.+-]{0,64}")
MAX_COUNT = 10**12
_COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens")
#: Every active lease's unused part: what each budget read adds to the ledger.
RESERVE_SQL = cs.LEASE_RESERVE


class RuntimeStoreError(ValueError):
    """A write the store refuses; the message is a fixed code, safe to show."""


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _now(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, bool) or not isinstance(now, (int, float)) or now != now:
        raise RuntimeStoreError("invalid_time")
    return float(now)


def _iso(v: Any) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _workspace_active(conn: Any, workspace_id: Any) -> None:
    if not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 48:
        raise RuntimeStoreError("workspace_not_found")
    row = conn.execute("SELECT status FROM cc_workspaces WHERE workspace_id = %s FOR SHARE",
                       (workspace_id,)).fetchone()
    if row is None:
        raise RuntimeStoreError("workspace_not_found")
    if row[0] == "archived":
        raise RuntimeStoreError("workspace_archived")


# --- placement -------------------------------------------------------------------------------------------------------

def get_runtime(conn: Any, workspace_id: Any) -> Optional[dict]:
    """`{placement, bundle_ttl_s, max_lease_micros, updated_at, updated_by}` of a workspace (the defaults, with
    `updated_at` None, when it has no row); None for an unknown workspace."""
    if not isinstance(workspace_id, str):
        return None
    row = conn.execute("""SELECT r.placement, r.bundle_ttl_s, r.max_lease_micros, r.updated_at, r.updated_by
                          FROM cc_workspaces w LEFT JOIN cc_workspace_runtime r ON r.workspace_id = w.workspace_id
                          WHERE w.workspace_id = %s""", (workspace_id,)).fetchone()
    if row is None:
        return None
    if row[0] is None:
        return {**DEFAULTS, "updated_at": None, "updated_by": None}
    return {"placement": row[0], "bundle_ttl_s": int(row[1]), "max_lease_micros": int(row[2]),
            "updated_at": _iso(row[3]), "updated_by": row[4]}


def _valid_changes(changes: Any) -> dict:
    if not isinstance(changes, dict) or not changes or set(changes) - set(DEFAULTS):
        raise RuntimeStoreError("invalid_field")
    if "placement" in changes and changes["placement"] not in PLACEMENTS:
        raise RuntimeStoreError("invalid_placement")
    if "bundle_ttl_s" in changes:
        ttl = _int(changes["bundle_ttl_s"])
        if ttl is None or not TTL_RANGE[0] <= ttl <= TTL_RANGE[1]:
            raise RuntimeStoreError("invalid_bundle_ttl")
    if "max_lease_micros" in changes:
        m = _int(changes["max_lease_micros"])
        if m is None or not 1 <= m <= MAX_LEASE_MICROS:
            raise RuntimeStoreError("invalid_max_lease")
    return dict(changes)


def set_runtime(conn: Any, workspace_id: Any, changes: Any, actor: str = "system") -> bool:
    """Change a workspace's runtime settings (`placement`, `bundle_ttl_s`, `max_lease_micros`; any subset). True when
    something changed: then audited (`runtime.set`) and withdrawn (epoch bump + `NOTIFY cc_auth`) in this
    transaction. Unknown workspace → `workspace_not_found`; archived → `workspace_archived`."""
    new = _valid_changes(changes)
    _workspace_active(conn, workspace_id)
    conn.execute("SELECT 1 FROM cc_workspace_runtime WHERE workspace_id = %s FOR UPDATE", (workspace_id,))
    old = get_runtime(conn, workspace_id)
    before = {k: old[k] for k in DEFAULTS}
    after = {**before, **new}
    if after == before:
        return False
    who = (actor or "unknown")[:255]
    conn.execute("""INSERT INTO cc_workspace_runtime (workspace_id, placement, bundle_ttl_s, max_lease_micros,
                                                      updated_by)
                    VALUES (%(ws)s, %(placement)s, %(bundle_ttl_s)s, %(max_lease_micros)s, %(who)s)
                    ON CONFLICT (workspace_id) DO UPDATE SET placement = EXCLUDED.placement,
                        bundle_ttl_s = EXCLUDED.bundle_ttl_s, max_lease_micros = EXCLUDED.max_lease_micros,
                        updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
                 {"ws": workspace_id, "who": who, **after})
    cs._audit(conn, actor, "runtime.set", workspace_id, before, after)
    withdraw(conn)
    return True


# --- leases ----------------------------------------------------------------------------------------------------------

_LEASE_COLS = ("lease_id, workspace_id, host_id, period, micros, limit_micros, exhausted, used_micros, requests, "
               "excess_micros, spent_micros, state, granted_at, expires_at, settled_at")


def _lease_row(r: tuple) -> dict:
    keys = [k.strip() for k in _LEASE_COLS.split(",")]
    d = dict(zip(keys, r))
    for k in ("granted_at", "expires_at", "settled_at"):
        d[k] = _iso(d[k])
    return d


def _ledger_add(conn: Any, workspace_id: str, period: str, micros: int, requests: int) -> None:
    if micros == 0 and requests == 0:
        return
    conn.execute("""INSERT INTO cc_budget_ledger (workspace_id, period, replica_id, usd_micros, requests)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (workspace_id, period, replica_id) DO UPDATE SET
                        usd_micros = cc_budget_ledger.usd_micros + EXCLUDED.usd_micros,
                        requests = cc_budget_ledger.requests + EXCLUDED.requests, updated_at = NOW()""",
                 (workspace_id, period, EMBEDDED_REPLICA, micros, requests))


def _host_id(host_id: Any) -> str:
    if not isinstance(host_id, str) or not HOST_RE.fullmatch(host_id):
        raise RuntimeStoreError("invalid_host")
    return host_id


def _host_in(conn: Any, workspace_id: str, host_id: str) -> bool:
    """Whether the host row exists (in this workspace); `host_conflict` when it belongs to another one."""
    row = conn.execute("SELECT workspace_id FROM cc_runtime_hosts WHERE host_id = %s", (host_id,)).fetchone()
    if row is not None and row[0] != workspace_id:
        raise RuntimeStoreError("host_conflict")
    return row is not None


def _expire(conn: Any, now: float, workspace_id: Optional[str] = None, lease_ids: Optional[list] = None) -> int:
    """Charge every active lease past its expiry in full (see the module docs), optionally only `workspace_id`'s or
    only `lease_ids`; returns how many. Lock order (every function here): lease rows by lease_id, then ledger rows."""
    ids = [r[0] for r in conn.execute(
        """SELECT lease_id FROM cc_budget_leases
           WHERE state = 'active' AND expires_at <= to_timestamp(%(now)s)
             AND (%(ws)s::text IS NULL OR workspace_id = %(ws)s::text)
             AND (%(ids)s::text[] IS NULL OR lease_id = ANY(%(ids)s::text[]))
           ORDER BY lease_id FOR UPDATE""", {"now": now, "ws": workspace_id, "ids": lease_ids}).fetchall()]
    if not ids:
        return 0
    rows = conn.execute(
        """UPDATE cc_budget_leases SET state = 'expired_charged', excess_micros = GREATEST(micros - used_micros, 0)
           WHERE lease_id = ANY(%s::text[]) RETURNING workspace_id, period, excess_micros""", (ids,)).fetchall()
    for ws, period, excess in sorted(rows):
        _ledger_add(conn, ws, period, int(excess), 0)
    return len(rows)


def expire_leases(conn: Any, now: Optional[float] = None) -> int:
    """Charge every active lease whose expiry passed at `now` in full (state `expired_charged`); returns how many."""
    return _expire(conn, _now(now))


def grant_lease(conn: Any, workspace_id: Any, host_id: Any, now: Optional[float] = None) -> dict:
    """One lease for `host_id` in `workspace_id`, in the caller's transaction: `{"ok": True, "reason": "granted" |
    "budget_exhausted" (the ledger reached the limit: sticky for the period) | "budget_unavailable" (other leases hold
    what remains: a 0 lease, not sticky; ask again), "lease": {lease_id, workspace, period, micros, spent_snapshot_micros, limit_micros, warn_pct,
    enforce, exhausted, iat, ttl_s}}` (the body Task 7 signs), or `{"ok": False, "reason": "no_budget"}` for a
    workspace without a budget. Locks the budget row first, so concurrent grants of a workspace see each other's
    leases. Any cc-embed error → RuntimeStoreError("lease_unavailable") (no lease, fail closed)."""
    t = _now(now)
    hid = _host_id(host_id)
    _workspace_active(conn, workspace_id)
    has_host = _host_in(conn, workspace_id, hid)
    row = conn.execute("""SELECT limit_usd::text, warn_pct, enforce FROM cc_workspace_budgets
                          WHERE workspace_id = %s FOR UPDATE""", (workspace_id,)).fetchone()
    if row is None:
        return {"ok": False, "reason": "no_budget"}
    limit = budgets.usd_to_micros(row[0])
    if limit is None:
        raise RuntimeStoreError("lease_unavailable")
    warn_pct, enforce = int(row[1]), row[2]
    _expire(conn, t, workspace_id)
    period = budgets.period_of(t)["key"]
    max_lease = (get_runtime(conn, workspace_id) or DEFAULTS)["max_lease_micros"]
    spent, reserved, exhausted = conn.execute(
        f"""SELECT (SELECT COALESCE(SUM(usd_micros), 0)::bigint FROM cc_budget_ledger
                    WHERE workspace_id = %(ws)s AND period = %(p)s),
                   (SELECT COALESCE(SUM({RESERVE_SQL}), 0)::bigint FROM cc_budget_leases
                    WHERE workspace_id = %(ws)s AND period = %(p)s AND state = 'active'),
                   EXISTS (SELECT 1 FROM cc_budget_leases WHERE workspace_id = %(ws)s AND period = %(p)s
                           AND exhausted AND limit_micros = %(limit)s AND %(enforce)s = 'block')""",
        {"ws": workspace_id, "p": period, "limit": limit, "enforce": enforce}).fetchone()
    out = embedded_core.handle("lease_size", workspace=workspace_id, period=period, limit_micros=limit,
                               warn_pct=warn_pct, enforce=enforce, spent_micros=max(int(spent), 0),
                               reserved_micros=int(reserved), max_lease_micros=int(max_lease),
                               exhausted=bool(exhausted))
    lease = out.get("lease") if isinstance(out, dict) and out.get("ok") is True else None
    if not isinstance(lease, dict) or out.get("reason") not in ("granted", "budget_exhausted", "budget_unavailable") \
            or lease.get("workspace") != workspace_id or lease.get("period") != period \
            or _int(lease.get("micros")) is None or lease["micros"] < 0:
        raise RuntimeStoreError("lease_unavailable")
    lease_id = "lease_" + secrets.token_hex(12)
    conn.execute("""INSERT INTO cc_budget_leases (lease_id, workspace_id, host_id, period, micros, limit_micros,
                                                  exhausted, state, granted_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', to_timestamp(%s), to_timestamp(%s))""",
                 (lease_id, workspace_id, hid, period, lease["micros"], limit, bool(lease.get("exhausted")), t,
                  t + LEASE_TTL_S))
    if has_host:
        conn.execute("UPDATE cc_runtime_hosts SET lease_grants = lease_grants + 1 WHERE host_id = %s", (hid,))
    return {"ok": True, "reason": out["reason"],
            "lease": {**lease, "lease_id": lease_id, "iat": int(t), "ttl_s": LEASE_TTL_S}}


def _lease_for_update(conn: Any, workspace_id: Any, lease_id: Any, now: float) -> dict:
    """Lock and read a lease of `workspace_id`. An active lease past its expiry at `now` is expired first (charged
    in full, as expire_leases would), so a settle or an upload that arrives before the sweep takes the expired path
    (24 h rule) and never settles an overdue lease as if it were current."""
    if not isinstance(lease_id, str) or not LEASE_RE.fullmatch(lease_id) or not isinstance(workspace_id, str):
        raise RuntimeStoreError("lease_not_found")
    sql = f"SELECT {_LEASE_COLS} FROM cc_budget_leases WHERE lease_id = %s AND workspace_id = %s FOR UPDATE"
    row = conn.execute(sql, (lease_id, workspace_id)).fetchone()
    if row is None:
        raise RuntimeStoreError("lease_not_found")
    if row[11] == "active" and _expire(conn, now, workspace_id, [lease_id]):
        row = conn.execute(sql, (lease_id, workspace_id)).fetchone()
    return _lease_row(row)


def _late(conn: Any, lease_id: str, now: float) -> bool:
    return bool(conn.execute("SELECT expires_at + make_interval(secs => %s) < to_timestamp(%s) "
                             "FROM cc_budget_leases WHERE lease_id = %s", (CORRECTION_S, now, lease_id)).fetchone()[0])


def _view(lease: dict) -> dict:
    return {k: lease[k] for k in ("lease_id", "state", "micros", "used_micros", "spent_micros", "settled_at")}


def correct_lease(conn: Any, workspace_id: Any, lease_id: Any, now: Optional[float] = None) -> dict:
    """Correct an expired lease down to its priced usage (state `corrected`, `spent_micros` = usage), at most 24 h
    after its expiry (else `lease_settlement_late`; the full charge stands). Idempotent: a corrected lease is
    returned as it is. An active or settled lease → `lease_not_expired`. Returns `{lease_id, state, micros,
    used_micros, spent_micros, settled_at}`."""
    t = _now(now)
    lease = _lease_for_update(conn, workspace_id, lease_id, t)
    if lease["state"] == "corrected":
        return _view(lease)
    if lease["state"] != "expired_charged":
        raise RuntimeStoreError("lease_not_expired")
    if _late(conn, lease["lease_id"], t):
        raise RuntimeStoreError("lease_settlement_late")
    _ledger_add(conn, lease["workspace_id"], lease["period"], -int(lease["excess_micros"]), 0)
    row = conn.execute(f"""UPDATE cc_budget_leases SET state = 'corrected', excess_micros = 0,
                               spent_micros = used_micros, settled_at = to_timestamp(%s)
                           WHERE lease_id = %s RETURNING {_LEASE_COLS}""", (t, lease["lease_id"])).fetchone()
    return _view(_lease_row(row))


def settle_lease(conn: Any, workspace_id: Any, lease_id: Any, now: Optional[float] = None,
                 host_id: Optional[str] = None) -> dict:
    """Settle a lease: an active one becomes `settled` (`spent_micros` = its priced usage; the unused part stops
    counting); an expired one is corrected (`correct_lease`, 24 h rule); a settled or corrected one is returned as it
    is (idempotent). Another workspace's lease → `lease_not_found`; with `host_id`, so is another host's (a lease
    replayed by a second process cannot release the reservation of the host that holds it)."""
    t = _now(now)
    if host_id is not None:
        row = conn.execute("SELECT host_id FROM cc_budget_leases WHERE lease_id = %s AND workspace_id = %s",
                           (lease_id if isinstance(lease_id, str) else None, workspace_id)).fetchone()
        if row is None or row[0] != host_id:
            raise RuntimeStoreError("lease_not_found")
    lease = _lease_for_update(conn, workspace_id, lease_id, t)
    if lease["state"] in ("settled", "corrected"):
        return _view(lease)
    if lease["state"] == "expired_charged":
        return correct_lease(conn, workspace_id, lease_id, t)
    row = conn.execute(f"""UPDATE cc_budget_leases SET state = 'settled', spent_micros = used_micros,
                               settled_at = to_timestamp(%s)
                           WHERE lease_id = %s RETURNING {_LEASE_COLS}""", (t, lease["lease_id"])).fetchone()
    return _view(_lease_row(row))


# --- charges ---------------------------------------------------------------------------------------------------------

def _usage_row(row: Any) -> Optional[dict]:
    """A valid usage row (ids, model, token counts) or None. Any cost figure a host sends is ignored."""
    if not isinstance(row, dict):
        return None
    rid, model, lease_id = row.get("request_id"), row.get("model"), row.get("lease_id")
    if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
        return None
    if not isinstance(model, str) or not 1 <= len(model) <= 128 or any(ord(ch) < 32 for ch in model):
        return None
    if lease_id is not None and (not isinstance(lease_id, str) or not ID_RE.fullmatch(lease_id)):
        return None
    counts = {}
    for k in _COUNTS:
        v = row.get(k, 0 if k not in ("input_tokens", "output_tokens") else None)
        if _int(v) is None or not 0 <= v <= MAX_COUNT:
            return None
        counts[k] = v
    return {"request_id": rid, "model": model, "lease_id": lease_id, **counts}


def _priced(book: Any, workspace_id: str, u: dict, now: float) -> Optional[int]:
    cw, cw1h = u["cache_write_tokens"], min(u["cache_write_1h_tokens"], u["cache_write_tokens"])
    usage = {"input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"],
             "cache_read_input_tokens": u["cache_read_tokens"], "cache_creation_input_tokens": cw}
    if cw1h:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw - cw1h, "ephemeral_1h_input_tokens": cw1h}
    r = book.charge(workspace_id, u["model"], usage, now)
    return r["micros"] if r.get("ok") and _int(r.get("micros")) is not None and r["micros"] >= 0 else None


def charge_usage(conn: Any, workspace_id: Any, rows: Iterable, now: Optional[float] = None,
                 host_id: Optional[str] = None) -> list:
    """Price and charge usage rows (`{request_id, model, input_tokens, output_tokens, cache_read_tokens?,
    cache_write_tokens?, cache_write_1h_tokens?, lease_id?}`) once per (workspace, request_id). One answer per row,
    in order: `{request_id, outcome: "charged", micros}`, or outcome `duplicate`, `invalid`, `lease_not_found` (no
    such lease in this workspace), `lease_settlement_late` (its lease, expired or corrected, expired more than 24 h
    ago) or `unpriced` (pricing failed; nothing charged). The workspace must exist (else `workspace_not_found`); a
    `host_id` must be one of its hosts (`invalid_host`, `host_conflict`, `host_not_found`). A row from `host_id` naming
    another host's lease is charged without the lease (its spend is recorded; the other host's lease is untouched)."""
    t = _now(now)
    if not isinstance(workspace_id, str) or conn.execute(
            "SELECT 1 FROM cc_workspaces WHERE workspace_id = %s", (workspace_id,)).fetchone() is None:
        raise RuntimeStoreError("workspace_not_found")
    hid = None
    if host_id is not None:
        hid = _host_id(host_id)
        if not _host_in(conn, workspace_id, hid):
            raise RuntimeStoreError("host_not_found")
    rows = list(rows or ())
    named = sorted({r["lease_id"] for r in rows if isinstance(r, dict) and isinstance(r.get("lease_id"), str)
                    and LEASE_RE.fullmatch(r["lease_id"])})
    if named:  # every named lease locked up front, in lease_id order, before any ledger row (one lock order)
        conn.execute("SELECT 1 FROM cc_budget_leases WHERE workspace_id = %s AND lease_id = ANY(%s::text[]) "
                     "ORDER BY lease_id FOR UPDATE", (workspace_id, named))
        _expire(conn, t, workspace_id, named)
    book = budget_sync.new_book()
    out = []
    for raw in rows:
        u = _usage_row(raw)
        rid = raw.get("request_id") if isinstance(raw, dict) and isinstance(raw.get("request_id"), str) else None
        rid = rid if rid is not None and ID_RE.fullmatch(rid) else None
        if u is None:
            out.append({"request_id": rid, "outcome": "invalid"})
            continue
        lease = None
        if u["lease_id"] is not None:
            try:
                lease = _lease_for_update(conn, workspace_id, u["lease_id"], t)
            except RuntimeStoreError:
                out.append({"request_id": rid, "outcome": "lease_not_found"})
                continue
            if hid is not None and lease["host_id"] != hid:
                # another host names this lease (a replay): charged to the ledger, never against that lease
                lease, u = None, {**u, "lease_id": None}
            elif lease["state"] in ("expired_charged", "corrected") and _late(conn, lease["lease_id"], t):
                out.append({"request_id": rid, "outcome": "lease_settlement_late"})
                continue
        micros = _priced(book, workspace_id, u, t)
        if micros is None:
            out.append({"request_id": rid, "outcome": "unpriced"})
            continue
        period = lease["period"] if lease is not None else budgets.period_of(t)["key"]
        new = conn.execute(
            """INSERT INTO cc_runtime_charges (workspace_id, request_id, lease_id, host_id, period, model,
                   input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens, micros,
                   created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, to_timestamp(%s))
               ON CONFLICT (workspace_id, request_id) DO NOTHING RETURNING 1""",
            (workspace_id, rid, u["lease_id"], hid, period, u["model"], u["input_tokens"], u["output_tokens"],
             u["cache_read_tokens"], u["cache_write_tokens"], u["cache_write_1h_tokens"], micros, t)).fetchone()
        if new is None:
            out.append({"request_id": rid, "outcome": "duplicate"})
            continue
        add = micros
        if lease is not None:
            absorbed = min(micros, int(lease["excess_micros"])) if lease["state"] == "expired_charged" else 0
            conn.execute("""UPDATE cc_budget_leases SET used_micros = used_micros + %s, requests = requests + 1,
                                excess_micros = excess_micros - %s,
                                spent_micros = CASE WHEN state IN ('settled', 'corrected')
                                                    THEN spent_micros + %s ELSE spent_micros END
                            WHERE lease_id = %s""", (micros, absorbed, micros, lease["lease_id"]))
            add = micros - absorbed
        _ledger_add(conn, workspace_id, period, add, 1)
        out.append({"request_id": rid, "outcome": "charged", "micros": micros})
    return out


# --- hosts -----------------------------------------------------------------------------------------------------------

def _valid_host(h: Any) -> dict:
    if not isinstance(h, dict):
        raise RuntimeStoreError("invalid_host")
    hid = _host_id(h.get("host_id"))
    principal, lang = h.get("principal_id"), h.get("sdk_language")
    version, build, bundle = h.get("sdk_version", ""), h.get("core_build", ""), h.get("bundle_version", 0)
    if (not isinstance(principal, str) or not PRINCIPAL_RE.fullmatch(principal) or lang not in LANGUAGES
            or not isinstance(version, str) or not VERSION_RE.fullmatch(version)
            or not isinstance(build, str) or not BUILD_RE.fullmatch(build)
            or _int(bundle) is None or not 0 <= bundle <= 2**62):
        raise RuntimeStoreError("invalid_host")
    return {"host_id": hid, "principal_id": principal, "sdk_language": lang, "sdk_version": version,
            "core_build": build, "bundle_version": bundle}


def upsert_host(conn: Any, host: Any, now: Optional[float] = None) -> None:
    """Record a host seen on a fetch or upload (`{host_id, workspace_id, principal_id, sdk_language, sdk_version,
    core_build, bundle_version}`): first seen once, last seen and versions every time. A host id already bound to
    another workspace or principal → `host_conflict`."""
    t = _now(now)
    h = _valid_host(host)
    ws = host.get("workspace_id")
    if not isinstance(ws, str) or conn.execute("SELECT 1 FROM cc_workspaces WHERE workspace_id = %s",
                                               (ws,)).fetchone() is None:
        raise RuntimeStoreError("workspace_not_found")
    row = conn.execute(
        """INSERT INTO cc_runtime_hosts (host_id, workspace_id, principal_id, sdk_language, sdk_version, core_build,
                                         bundle_version, first_seen, last_seen)
           VALUES (%(host_id)s, %(ws)s, %(principal_id)s, %(sdk_language)s, %(sdk_version)s, %(core_build)s,
                   %(bundle_version)s, to_timestamp(%(t)s), to_timestamp(%(t)s))
           ON CONFLICT (host_id) DO UPDATE SET sdk_language = EXCLUDED.sdk_language,
               sdk_version = EXCLUDED.sdk_version, core_build = EXCLUDED.core_build,
               bundle_version = EXCLUDED.bundle_version,
               last_seen = GREATEST(cc_runtime_hosts.last_seen, EXCLUDED.last_seen)
           WHERE cc_runtime_hosts.workspace_id = EXCLUDED.workspace_id
             AND cc_runtime_hosts.principal_id = EXCLUDED.principal_id
           RETURNING 1""", {**h, "ws": ws, "t": t}).fetchone()
    if row is None:
        raise RuntimeStoreError("host_conflict")


def count_host(conn: Any, workspace_id: Any, host_id: Any, accepted: int = 0, refused: int = 0,
               dropped: int = 0) -> bool:
    """Add record counts to a host of `workspace_id`; False when the host is unknown, `host_conflict` when it is
    another workspace's."""
    hid = _host_id(host_id)
    if any(_int(n) is None or not 0 <= n <= MAX_COUNT for n in (accepted, refused, dropped)):
        raise RuntimeStoreError("invalid_count")
    if not _host_in(conn, workspace_id, hid):
        return False
    conn.execute("""UPDATE cc_runtime_hosts SET records_accepted = records_accepted + %s,
                        records_refused = records_refused + %s, records_dropped = records_dropped + %s
                    WHERE host_id = %s""", (accepted, refused, dropped, hid))
    return True


def list_hosts(conn: Any, workspace_id: Any) -> list:
    """A workspace's hosts, most recently seen first (ids, versions, times and counts)."""
    rows = conn.execute("""SELECT host_id, principal_id, sdk_language, sdk_version, core_build, bundle_version,
                                  first_seen, last_seen, records_accepted, records_refused, records_dropped,
                                  lease_grants
                           FROM cc_runtime_hosts WHERE workspace_id = %s ORDER BY last_seen DESC, host_id""",
                        (workspace_id,)).fetchall()
    keys = ("host_id", "principal_id", "sdk_language", "sdk_version", "core_build", "bundle_version", "first_seen",
            "last_seen", "records_accepted", "records_refused", "records_dropped", "lease_grants")
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["first_seen"], d["last_seen"] = _iso(d["first_seen"]), _iso(d["last_seen"])
        out.append(d)
    return out


# --- settings digests ------------------------------------------------------------------------------------------------

DIGEST_KEYS = ("config_rules", "env")
DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def sync_digest(conn: Any, key: Any, digest: Any) -> bool:
    """Record the digest of a bundle input that lives outside the database (`config_rules`: cc.config.json's rules;
    `env`: the proxy settings read from the environment) in `cc_runtime_meta`. When it differs from the stored one
    (or none is stored) it is stored and the auth epoch bumped in this transaction (every embedded host refetches at
    its next epoch poll); True then. An unchanged digest is one primary-key read, no lock."""
    if key not in DIGEST_KEYS or not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise RuntimeStoreError("invalid_digest")
    row = conn.execute("SELECT digest FROM cc_runtime_meta WHERE key = %s", (key,)).fetchone()
    if row is not None and row[0] == digest:
        return False
    row = conn.execute("""INSERT INTO cc_runtime_meta (key, digest) VALUES (%s, %s)
                          ON CONFLICT (key) DO UPDATE SET digest = EXCLUDED.digest, updated_at = NOW()
                          WHERE cc_runtime_meta.digest <> EXCLUDED.digest RETURNING 1""", (key, digest)).fetchone()
    if row is None:  # a concurrent writer stored the same digest first
        return False
    withdraw(conn)
    return True


# --- batches ---------------------------------------------------------------------------------------------------------

def _batch_key(host_id: Any, key: Any) -> str:
    hid = _host_id(host_id)
    if not isinstance(key, str) or not ID_RE.fullmatch(key):
        raise RuntimeStoreError("invalid_batch")
    return f"{hid}/{key}"


def _batch_host(conn: Any, workspace_id: Any, host_id: Any, key: Any) -> str:
    """The stored key of a batch of a host of `workspace_id` (`host_conflict` for another workspace's host,
    `host_not_found` for an unknown one)."""
    bk = _batch_key(host_id, key)
    if not isinstance(workspace_id, str) or not _host_in(conn, workspace_id, host_id):
        raise RuntimeStoreError("host_not_found")
    return bk


def claim_batch(conn: Any, workspace_id: Any, host_id: Any, key: Any, now: Optional[float] = None) -> Optional[dict]:
    """Claim an upload's idempotency key for a host of `workspace_id` in the caller's transaction: None when it is
    new (the caller processes the batch and calls finish_batch), else the stored `{accepted, refused}` of the first
    upload. A concurrent upload of the same key waits for the first one's transaction."""
    t = _now(now)
    bk = _batch_host(conn, workspace_id, host_id, key)
    row = conn.execute("""INSERT INTO cc_runtime_batches (batch_key, host_id, received_at)
                          VALUES (%s, %s, to_timestamp(%s)) ON CONFLICT (batch_key) DO NOTHING RETURNING 1""",
                       (bk, host_id, t)).fetchone()
    if row is not None:
        return None
    acc, ref = conn.execute("SELECT accepted, refused FROM cc_runtime_batches WHERE batch_key = %s",
                            (bk,)).fetchone()
    return {"accepted": int(acc), "refused": int(ref)}


def finish_batch(conn: Any, workspace_id: Any, host_id: Any, key: Any, accepted: int, refused: int) -> None:
    """Store a claimed batch's counts (a host of `workspace_id`, as claim_batch)."""
    bk = _batch_host(conn, workspace_id, host_id, key)
    if any(_int(n) is None or not 0 <= n <= 2**31 - 1 for n in (accepted, refused)):
        raise RuntimeStoreError("invalid_count")
    conn.execute("UPDATE cc_runtime_batches SET accepted = %s, refused = %s WHERE batch_key = %s",
                 (accepted, refused, bk))
