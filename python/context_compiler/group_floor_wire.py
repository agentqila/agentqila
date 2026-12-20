"""Minimum group size on the aggregate routes (telemetry stage 2, S4b): the glue between a route's grouped rows and
`privacy_stage.floor_rows` (the Rust reducer). No rule lives here: what a hidden group, a remainder or a floor means is
`cc_analytics::group_floor`'s. This module only (a) finds the people behind each group, (b) calls the reducer twice and
(c) hands back the result; any error hides every row (fail closed, never the raw rows).

People: a group's `people` is the number of DISTINCT stored principal values (pseudonyms in `aggregate_only`) behind it,
counted from `(group key, day, principal)` triples that the caller selects over exactly the rows' own window and
filters. A pseudonym is per storage epoch, so one person can hold several pseudonyms over a long window: counting
distinct values per UTC day and taking the MAXIMUM over days never overstates (a day lies inside every epoch), and
overstating is the only unsafe error. The remainder's people is the same exact count over the union of the groups named
in `hidden_keys` of a first pass, per day, maximum over days (two hidden groups that share one person count once)."""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Callable, Iterable, Optional

from context_compiler import privacy_stage

logger = logging.getLogger(__name__)

HIDDEN = "(hidden)"
#: SQL: the UTC day the root run's principal was recorded (its pseudonym's lifetime lies inside one epoch).
#: The bucket also names the workspace: a pseudonym is per workspace, so people are never summed or unioned across
#: workspaces; an org-wide count is the MAX over (workspace, day) buckets, a lower bound of the real distinct count.
DAY_SQL = "(to_char(rw.attributed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') || '|' || rw.workspace_id)"
#: SQL: a root run's principal row (join after `cc_runs r`); only rows that name a principal count as a person.
RW_JOIN = "JOIN cc_run_workspaces rw ON rw.run_id = COALESCE(r.parent_run_id, r.run_id)"
HAS_PERSON = "COALESCE(rw.principal_id, '') <> ''"
_SUPPRESSED = {"rows": [], "suppressed_all": True, "hidden_keys": [], "folded_into": {}}


def safe_key(key: Any) -> str:
    """A group key as the reducer sees it: a real group named like the remainder row would be taken for it (and its
    people lost), so it is called "(hidden) (group)", a key that cannot be mistaken for the remainder."""
    k = "" if key is None else str(key)
    return k + " (group)" if k == HIDDEN else k


def aggregate_floor(conn: Any, workspace: str, org: bool = False) -> Optional[int]:
    """The minimum group size to apply to a read, or None when it is not in an `aggregate_only` workspace (every other
    mode: the route is unchanged). For an org-wide read (`org`) it is the largest minimum of the install's
    `aggregate_only` workspaces, or None when there is none. A mode that cannot be read is what `privacy_stage.of`
    says (the last good value, else Standard), as the aggregate-only gate decides."""
    if not org:
        p = privacy_stage.of(conn, workspace)
        return int(p.min_group_size) if p.mode == "aggregate_only" else None
    found = privacy_stage.any_aggregate_only_workspaces(conn)
    if not privacy_stage.any_aggregate_only_known():  # cold start or only errors: not known, so no group is shown
        return 1_000_000
    sizes = [int(privacy_stage.of(conn, ws).min_group_size) for ws in found]
    return max(sizes) if sizes else None


def population(triples: Iterable[tuple]) -> int:
    """The people behind a whole read: the largest distinct count in any (workspace, day) bucket (a lower bound)."""
    by: dict = defaultdict(set)
    for _k, day, pid in triples:
        if pid:
            by[day].add(pid)
    return max((len(v) for v in by.values()), default=0)


def floor_groups(rows: Iterable[dict], triples: Iterable[tuple], min_size: int) -> dict:
    """`privacy_stage.floor_rows` result for `rows` (`{"key", "values": {name: number}}`, pre-aggregated here by key)
    with `people` from `triples` `(key, day, principal)` and an exact `remainder_people`. Fails closed."""
    try:
        merged: dict = {}
        for r in rows:
            vals = merged.setdefault(safe_key(r["key"]), {})
            for k, v in (r.get("values") or {}).items():
                vals[k] = vals.get(k, 0.0) + float(v or 0)
        seen: dict = defaultdict(lambda: defaultdict(set))
        for key, day, pid in triples:
            k = safe_key(key)
            if pid and k in merged:
                seen[k][day].add(pid)
        payload = [{"key": k, "people": max((len(s) for s in seen[k].values()), default=0), "values": v,
                    "parent": None} for k, v in merged.items()]
        first = privacy_stage.floor_rows(payload, min_size)
        if first["suppressed_all"] or not first["hidden_keys"]:
            return first
        by_day: dict = defaultdict(set)
        for k in first["hidden_keys"]:
            for day, s in seen[k].items():
                by_day[day] |= s
        n = max((len(s) for s in by_day.values()), default=0)
        return privacy_stage.floor_rows(payload, min_size, remainder_people=n)
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    except BaseException as e:  # noqa: BLE001 - never show raw rows
        logger.warning("group floor failed (%s)", type(e).__name__)
        return dict(_SUPPRESSED)


def collect(conn: Any, sql: str, params: Optional[dict] = None) -> list:
    """The `(key, day, principal)` triples of a people query (one statement)."""
    return [tuple(r) for r in conn.execute(sql, params or {}).fetchall()]


def hidden_row(template: dict, values: dict, people: int, key_field: str) -> dict:
    """A remainder row in the shape of `template` (a visible row): every figure the floor does not carry is None."""
    row = {k: (None if not isinstance(v, (list, dict)) else type(v)()) for k, v in template.items()}
    row.update(values)
    row[key_field] = HIDDEN
    return row


def apply_to_rows(rows: list, key_field: str, value_fields: tuple, triples: Iterable[tuple], min_size: int,
                  build_hidden: Optional[Callable[[dict, dict, int], dict]] = None) -> tuple:
    """(shown rows, floor result) for a breakdown `rows` of dicts keyed by `key_field`, with the figures in
    `value_fields` summed into the remainder. A suppressed floor shows no rows."""
    keyed = [{"key": safe_key(r.get(key_field) or ""), "values": {f: r.get(f) or 0 for f in value_fields}} for r in rows]
    res = floor_groups(keyed, triples, min_size)
    if res["suppressed_all"]:
        return [], res
    by_key = {safe_key(r.get(key_field) or ""): r for r in rows}
    ints = {f for f in value_fields if all(isinstance(r.get(f), int) or r.get(f) is None for r in rows)}

    def num(f: str, v: float) -> Any:
        return int(round(v)) if f in ints else v
    out: list = []
    for fr in res["rows"]:
        if fr["key"] == HIDDEN:
            tmpl = rows[0] if rows else {}
            vals = {f: num(f, fr["values"].get(f, 0.0)) for f in value_fields}
            out.append((build_hidden or (lambda t, v, n: hidden_row(t, v, n, key_field)))(tmpl, vals, fr["people"]))
        else:
            row = dict(by_key[fr["key"]])
            row[key_field] = fr["key"]
            for f in value_fields:  # a hidden group folded into this one (remainder below the floor) adds its amounts
                if f in fr["values"] and row.get(f) is not None:
                    row[f] = num(f, fr["values"][f])
            out.append(row)
    return out, res


def interval_starts(conn: Any) -> dict:
    """`{workspace: start of its CURRENT pseudonymous interval}` for every workspace that is pseudonymous now and has
    audit history (`privacy_migrate.resolve_history`). Fail closed: when that history cannot be trusted, or the
    profile is degraded (malformed, even with no audit row), the start is NOW, so no stored row counts as a person and
    the floor hides everything. A workspace with a valid profile and no audit row has been pseudonymous since before
    any was written (every mode switch writes an audit row): no entry, no restriction. Rows stored before the start
    may hold the RAW principal beside the pseudonym of the same person, so they are never counted as people."""
    import datetime as dt
    from context_compiler import privacy_migrate as pm, telemetry_rules
    now = dt.datetime.now(dt.timezone.utc)
    out: dict = {}
    audited = {r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM cc_privacy_audit WHERE kind = %s",
                                          (telemetry_rules.AUDIT_KIND,)).fetchall()}
    profiled = {r[0] for r in conn.execute("SELECT workspace_id FROM cc_workspace_settings WHERE settings ? %s",
                                           (telemetry_rules.SETTINGS_KEY,)).fetchall()}
    for ws in sorted(audited | profiled):
        priv = privacy_stage.of(conn, ws)
        if priv.mode not in privacy_stage.PSEUDONYMOUS_MODES:
            continue
        if priv.degraded:
            out[ws] = now
        elif ws in audited:
            intervals, _src, _why = pm.resolve_history(conn, ws)
            out[ws] = intervals[-1][0] if intervals and intervals[-1][1] is None else now
    return out


def person_cond(conn: Any) -> tuple:
    """`(sql, params)`: the condition a people query adds (after `RW_JOIN`): the row names a principal AND, in a
    pseudonymous workspace, was attributed at or after the start of its current pseudonymous interval. `params` are
    merged into the query's own."""
    parts, params = [HAS_PERSON], {}
    for i, (ws, start) in enumerate(sorted(interval_starts(conn).items())):
        parts.append(f"NOT (rw.workspace_id = %(gfw_w{i})s AND rw.attributed_at < %(gfw_s{i})s)")
        params[f"gfw_w{i}"], params[f"gfw_s{i}"] = ws, start
    return " AND ".join(parts), params
