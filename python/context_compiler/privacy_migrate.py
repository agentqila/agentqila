"""Explicit job that pseudonymises the rows a workspace wrote BEFORE it left Standard (telemetry stage 2, task S6).

Write-time pseudonymisation (S2) only covers new rows. This job converts the identifiers already stored, for one
workspace, at exactly the sites S2 converts at write time (see SITES), and nothing else: audit log, identity and
config tables, run ids, runtime hosts, titles, admin-action columns and the A2A tables stay raw by decision.

No rule logic lives here: every value goes through `privacy_stage.person/session/people` (epoch = the row's own
timestamp, so an old row gets the pseudonym of ITS month) and conversation ids through
`scale.stored_conversation(force=True)`.

* dry run is the default (`plan` writes nothing); `apply` refuses in `standard` / `record_nothing` and, for a
  DEGRADED profile, without `force_degraded`;
* one apply per workspace at a time (session advisory lock); a second one is refused (`MigrationLocked`);
* which rows are raw comes from the audit history (`resolve_history`): rows created inside a pseudonymous interval were
  written pseudonymised and are skipped; rows with no timestamp are `ambiguous` and untouched unless asked;
* idempotent: a person/session value that is 16 lowercase hex is a pseudonym and is skipped. Conversation ids cannot be
  told from their digest (both are 16 hex), so those sites keep, per workspace, the horizon already converted (rows
  older than it are never converted twice), plus a cursor for resuming one history, under
  `cc_workspace_settings.settings["privacy_migration"]`, written in each batch's own transaction;
* each batch is its own transaction; a killed run resumes where the committed batches ended;
* a value the helper cannot pseudonymise ("") leaves its row UNCHANGED and is counted as `failed`, never blanked;
* rows locked by another transaction are skipped and counted (`locked_skipped`); a conversation site is never marked
  complete over them.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Optional

from context_compiler import privacy_stage, scale, telemetry_rules

SETTINGS_KEY = "privacy_migration"
HEX = "'^[0-9a-f]{16}$'"
LEFTOVERS = ("failed", "locked_skipped", "unscoped_remaining", "orphan_run_rows", "ambiguous")


class MigrationRefused(RuntimeError):
    """The workspace is not in a mode whose stored identifiers are pseudonyms, or its history cannot be trusted."""


class MigrationLocked(RuntimeError):
    """Another apply holds this workspace's migration lock."""


@dataclass(frozen=True)
class Site:
    name: str
    table: str
    keys: tuple          # primary-key columns, in order
    key_types: tuple     # their SQL types (cursor casts)
    where_ws: str        # condition (alias t) selecting the rows, with %(ws)s occurrences
    ts: str              # SQL expression (alias t) of the row's own (first-written) timestamp; NULL = ambiguous
    kind: str            # "ids" | "conversation" | "attribution"
    cols: tuple = ()     # ((column, "person"|"session"|"chain"|"credential"|"conversation"), ...)


#: The workspace's runs: its attributed roots (cc_run_workspaces) and their descendants. A child that has an
#: attribution row of ANOTHER workspace is not pulled in (it belongs to that one).
_TREE = ("(WITH RECURSIVE tree(run_id) AS (SELECT run_id FROM cc_run_workspaces WHERE workspace_id = %(ws)s "
         "UNION SELECT r.run_id FROM cc_runs r JOIN tree ON r.parent_run_id = tree.run_id WHERE NOT EXISTS "
         "(SELECT 1 FROM cc_run_workspaces w WHERE w.run_id = r.run_id AND w.workspace_id <> %(ws)s)) "
         "SELECT run_id FROM tree)")
#: Every run any workspace owns (roots and descendants).
_ALL_TREE = ("(WITH RECURSIVE tree(run_id) AS (SELECT run_id FROM cc_run_workspaces UNION "
             "SELECT r.run_id FROM cc_runs r JOIN tree ON r.parent_run_id = tree.run_id) SELECT run_id FROM tree)")
_RUN_OF_WS = f"t.run_id IN {_TREE}"
_TEL_RUN = "COALESCE(t.run_id, (SELECT s.run_id FROM cc_spans s WHERE s.span_id = t.span_id))"
_TEL_TS = "COALESCE(t.created_at, t.timestamp)"
_SPAN_TS = "COALESCE(t.created_at, t.start_time)"
_IDS_TEL = (("user_id", "person"), ("session_id", "session"))
#: cc_prompt_usage.last_used moves on every use (the upsert only rewrites last_used/run_id/turn_seq, never
#: conversation_id), so it is no "written at"; the first-seen time of the row is that of its span.
_PROMPT_TS = "(SELECT s.created_at FROM cc_spans s WHERE s.span_id = t.span_id)"

SITES = (
    Site("run_workspaces", "cc_run_workspaces", ("run_id",), ("uuid",), "t.workspace_id = %(ws)s",
         "t.attributed_at", "ids", (("principal_id", "person"), ("chain", "chain"), ("credential_id", "credential"))),
    Site("runs_session", "cc_runs", ("run_id",), ("uuid",), _RUN_OF_WS, "t.started_at", "ids",
         (("session_id", "session"),)),
    Site("telemetry_ids", "cc_telemetry", ("id",), ("bigint",), f"{_TEL_RUN} IN {_TREE}", _TEL_TS, "ids", _IDS_TEL),
    Site("spans_ids", "cc_spans", ("id",), ("bigint",), _RUN_OF_WS, _SPAN_TS, "ids", _IDS_TEL),
    Site("tool_access_decisions", "cc_tool_access_decisions", ("id",), ("bigint",), "t.workspace_id = %(ws)s",
         "t.created_at", "ids", (("principal_id", "person"), ("chain", "chain"))),
    Site("trace_attribution", "cc_trace_steps", ("id",), ("bigint",),
         "t.component = 'attribution' AND jsonb_typeof(t.detail) = 'object' AND t.detail->>'workspace_id' = %(ws)s",
         "t.created_at", "attribution"),
    Site("conv_trace_steps", "cc_trace_steps", ("id",), ("bigint",), _RUN_OF_WS, "t.created_at", "conversation",
         (("conversation_id", "conversation"),)),
    Site("conv_spans", "cc_spans", ("id",), ("bigint",), _RUN_OF_WS, _SPAN_TS, "conversation",
         (("conversation_id", "conversation"),)),
    Site("conv_prompt_usage", "cc_prompt_usage", ("span_id", "hash"), ("uuid", "text"), _RUN_OF_WS, _PROMPT_TS,
         "conversation", (("conversation_id", "conversation"),)),
    Site("conv_run_projects", "cc_run_projects", ("run_id",), ("uuid",), _RUN_OF_WS, "t.attributed_at",
         "conversation", (("conversation_id", "conversation"),)),
    Site("conv_ask_first", "cc_ask_first_events", ("id",), ("bigint",), _RUN_OF_WS, "t.created_at",
         "conversation", (("conversation_id", "conversation"),)),
)

#: Rows no workspace can be derived for (SDK rows without a run): only touched with `include_unscoped`.
UNSCOPED_SITES = (
    Site("telemetry_ids_unscoped", "cc_telemetry", ("id",), ("bigint",), f"{_TEL_RUN} IS NULL", _TEL_TS, "ids",
         _IDS_TEL),
    Site("spans_ids_unscoped", "cc_spans", ("id",), ("bigint",), "t.run_id IS NULL", _SPAN_TS, "ids", _IDS_TEL),
)
#: Rows whose run_id is set but belongs to no workspace's tree: also only with `include_unscoped`.
ORPHAN_SITES = (
    Site("telemetry_ids_orphan", "cc_telemetry", ("id",), ("bigint",),
         f"{_TEL_RUN} IS NOT NULL AND {_TEL_RUN} NOT IN {_ALL_TREE}", _TEL_TS, "ids", _IDS_TEL),
    Site("spans_ids_orphan", "cc_spans", ("id",), ("bigint",), f"t.run_id IS NOT NULL AND t.run_id NOT IN {_ALL_TREE}",
         _SPAN_TS, "ids", _IDS_TEL),
    Site("runs_session_orphan", "cc_runs", ("run_id",), ("uuid",), f"t.run_id NOT IN {_ALL_TREE}", "t.started_at",
         "ids", (("session_id", "session"),)),
)


def _raw(col: str) -> str:
    return f"(t.{col} IS NOT NULL AND t.{col} <> '' AND t.{col} !~ {HEX})"


def _raw_chain(expr: str) -> str:
    return (f"(CASE WHEN jsonb_typeof({expr}) = 'array' THEN EXISTS (SELECT 1 FROM jsonb_array_elements_text({expr}) "
            f"e WHERE e <> '' AND e !~ {HEX}) ELSE false END)")


def _needs(site: Site) -> str:
    """SQL condition: the row holds an identifier to convert (a conversation id always counts: see the horizon)."""
    if site.kind == "conversation":
        return "(t.conversation_id IS NOT NULL AND t.conversation_id <> '')"
    if site.kind == "attribution":
        chain = _raw_chain("t.detail->'chain'")   # outside the f-string: nested same-type quotes need Python 3.12
        return ("((t.detail->>'principal_id' IS NOT NULL AND t.detail->>'principal_id' <> '' AND "
                f"t.detail->>'principal_id' !~ {HEX}) OR {chain} OR "
                "t.detail->>'credential_id' IN (SELECT k.token_id::text FROM cc_workspace_tokens k "
                "WHERE k.workspace_id = t.detail->>'workspace_id'))")
    # a credential id is 16 hex raw, so its shape cannot tell it from a pseudonym: it is RAW iff it is a token id of
    # this workspace (a pseudonym never is), whatever state the row's principal is in
    parts = [_raw_chain(f"t.{c}") if k == "chain" else
             ("(t.credential_id IN (SELECT k.token_id::text FROM cc_workspace_tokens k "
              "WHERE k.workspace_id = t.workspace_id))" if k == "credential" else _raw(c)) for c, k in site.cols]
    return "(" + " OR ".join(parts) + ")"


def _ts_ms(site: Site) -> str:
    return f"(EXTRACT(EPOCH FROM COALESCE({site.ts}, NOW())) * 1000)::bigint"


# ---- history ---------------------------------------------------------------------------------------------------

NON_STANDARD = privacy_stage.PSEUDONYMOUS_MODES


def resolve_history(conn, ws: str, explicit: Optional[dt.datetime] = None) -> tuple:
    """`(intervals, source, reason)`: the time intervals in which the workspace stored PSEUDONYMS. Rows created
    inside one were written pseudonymised and are skipped at every site; every other row is raw and is migrated.

    `explicit` (a cutoff) is one interval `[cutoff, now)`: everything before it is raw. Otherwise the intervals come
    from `cc_privacy_audit.mode_after` ordered by time: one starts at a row whose mode_after is a pseudonymous mode and
    ends at the next row whose mode_after is not (the open one ends now). The history is refused (`intervals` None,
    `reason` says why) when it cannot be trusted: no audit rows, a row with no mode_after (written before that column
    existed), or a last row that is not pseudonymous although the workspace is."""
    if explicit is not None:
        if explicit.tzinfo is None:
            explicit = explicit.replace(tzinfo=dt.timezone.utc)
        return [(explicit, None)], "explicit", ""
    rows = conn.execute("SELECT ts, mode_after FROM cc_privacy_audit WHERE workspace_id = %s AND kind = %s "
                        "ORDER BY ts, id", (ws, telemetry_rules.AUDIT_KIND)).fetchall()
    if not rows:
        return None, "none", "no audit row records when the workspace left Standard"
    if any(m is None for _, m in rows):
        return None, "none", "an audit row predates mode_after, so its mode is unknown"
    if rows[-1][1] not in NON_STANDARD:
        return None, "none", "the last audit row does not match the workspace's current mode"
    intervals, start = [], None
    for ts, mode in rows:
        if mode in NON_STANDARD:
            start = start or ts
        elif start is not None:
            intervals.append((start, ts))
            start = None
    if start is not None:
        intervals.append((start, None))
    return intervals, "audit", ""


def _iv(intervals) -> list:
    return [{"start": a.isoformat(), "end": b.isoformat() if b else None} for a, b in intervals]


def _signature(intervals) -> str:
    return hashlib.sha256(json.dumps(_iv(intervals)).encode()).hexdigest()[:16]


def _outside(s: Site, intervals) -> tuple:
    """(sql, args) for a timestamped row created OUTSIDE every pseudonymous interval (empty sql: no constraint)."""
    sql, args = [], []
    for start, end in intervals:
        if end is None:
            sql.append(f"{s.ts} < %s")
            args.append(start)
        else:
            sql.append(f"NOT ({s.ts} >= %s AND {s.ts} < %s)")
            args += [start, end]
    return " AND ".join(sql), tuple(args)


def _inside(s: Site, intervals) -> tuple:
    sql, args = [], []
    for start, end in intervals:
        if end is None:
            sql.append(f"{s.ts} >= %s")
            args.append(start)
        else:
            sql.append(f"({s.ts} >= %s AND {s.ts} < %s)")
            args += [start, end]
    return " OR ".join(sql), tuple(args)


def _raw_scope(s: Site, intervals, ambiguous: bool, horizon: Optional[str]) -> tuple:
    """(sql, args): rows to convert. Timestamped rows outside the intervals (and not older than the conversation
    horizon); NULL-timestamp rows only when `ambiguous` is allowed."""
    out, args = _outside(s, intervals)
    clauses, cargs = [f"{s.ts} IS NOT NULL"], []
    if out:
        clauses.append(out)
        cargs += list(args)
    if horizon:
        clauses.append(f"{s.ts} >= %s::timestamptz")
        cargs.append(horizon)
    sql = "(" + " AND ".join(clauses) + ")"
    if ambiguous:
        sql = f"({s.ts} IS NULL OR {sql})"
    return f" AND {sql}", tuple(cargs)


# ---- per-workspace state (conversation sites) ------------------------------------------------------------------

def _state(conn, ws: str) -> dict:
    row = conn.execute("SELECT settings -> %s FROM cc_workspace_settings WHERE workspace_id = %s",
                       (SETTINGS_KEY, ws)).fetchone()
    v = row[0] if row else None
    if isinstance(v, str):
        v = json.loads(v)
    return v if isinstance(v, dict) else {}


def _save_state(conn, ws: str, state: dict) -> None:
    conn.execute("INSERT INTO cc_workspace_settings (workspace_id, settings, updated_by) "
                 "VALUES (%s, jsonb_build_object(%s::text, %s::jsonb), 'privacy_migrate') "
                 "ON CONFLICT (workspace_id) DO UPDATE SET settings = cc_workspace_settings.settings || "
                 "jsonb_build_object(%s::text, %s::jsonb)", (ws, SETTINGS_KEY, json.dumps(state), SETTINGS_KEY,
                                                             json.dumps(state)))


def _cursor_sql(site: Site, cursor: Optional[list]) -> tuple:
    if not cursor:
        return "", ()
    cols = ", ".join(f"t.{k}" for k in site.keys)
    casts = ", ".join("%s::" + ty for ty in site.key_types)
    return f" AND ({cols}) > ({casts})", tuple(str(c) for c in cursor)


def _check_cutoff(state: dict, source: str, cut) -> None:
    """An explicit cutoff LATER than the horizon an earlier run converted up to would re-convert [horizon, cutoff),
    which is already pseudonymous: refused. An earlier cutoff is allowed."""
    if source != "explicit":
        return
    horizons = [dt.datetime.fromisoformat(v["horizon"]) for v in state.values()
                if isinstance(v, dict) and v.get("horizon")]
    if horizons and cut[0][0] > max(horizons):
        raise MigrationRefused(f"--cutoff {cut[0][0].isoformat()} is later than the horizon {max(horizons).isoformat()} "
                               "an earlier run converted up to: rows between them are already pseudonymous and would "
                               "be digested twice; use that horizon or an earlier cutoff")


def _conv_plan(state: dict, s: Site, sig: str) -> tuple:
    """(horizon, cursor) the site resumes from; raises when an interrupted run used another history."""
    st = state.get(s.name) or {}
    if st and not st.get("done"):
        if st.get("sig") != sig:
            raise MigrationRefused(f"{s.name}: an interrupted run used another history. Rerun with the same history "
                                   "(the same --cutoff string, including its timezone, or the same audit), or discard "
                                   "the saved state with --reset-state --apply --i-understand-double-digest (rows "
                                   "that run already converted would then be digested a second time)")
        return st.get("from"), st.get("cursor")
    return (st.get("horizon") if st else None), None


# ---- plan --------------------------------------------------------------------------------------------------------

def _profile(conn, ws: str):
    p = privacy_stage.of(conn, ws)
    return p, privacy_stage.pseudonymous(p)


def _count(conn, s: Site, ws: str, extra: str, args: tuple) -> int:
    where = s.where_ws.replace("%(ws)s", "%s")
    return conn.execute(f"SELECT count(*) FROM {s.table} t WHERE {where}{extra}",
                        (ws,) * s.where_ws.count("%(ws)s") + args).fetchone()[0]


def _tally(conn, ws: str, s: Site, cut, horizon: Optional[str], extra: str = "", eargs: tuple = ()) -> dict:
    """Counts for one site: raw rows to convert, ambiguous (no timestamp), already pseudonymised (inside an interval)."""
    cond = _needs(s)
    sc, sargs = _raw_scope(s, cut, False, horizon)
    raw = _count(conn, s, ws, f" AND {cond}{sc}{extra}", sargs + eargs)
    amb = _count(conn, s, ws, f" AND {cond} AND {s.ts} IS NULL{extra}", eargs)
    ins, iargs = _inside(s, cut)
    inside = _count(conn, s, ws, f" AND ({ins})", iargs) if ins else 0
    return {"raw": int(raw), "ambiguous": int(amb), "already_pseudonymous": int(inside)}


def plan(conn, ws: str, cutoff: Optional[dt.datetime] = None) -> dict:
    """What `apply` would do. No writes. `eligible` says whether `apply` would run. `unscoped_rows` (no run) and
    `orphan_run_rows` (run in no workspace tree) are only touched with `include_unscoped`; `ambiguous` rows (no
    timestamp) only with `include_ambiguous`."""
    p, ok = _profile(conn, ws)
    cut, source, reason = resolve_history(conn, ws, cutoff)
    out = {"workspace": ws, "mode": p.mode, "degraded": p.degraded, "history_source": source,
           "intervals": _iv(cut) if cut else [], "history_refused": reason,
           "eligible": ok and (not p.degraded) and cut is not None, "sites": {}, "total": 0,
           "already_pseudonymous": 0, "ambiguous": 0, "unscoped_rows": {}, "orphan_run_rows": {}}
    if cut is None:
        return out
    state = _state(conn, ws) if ok else {}
    sig = _signature(cut)
    try:
        _check_cutoff(state, source, cut)
    except MigrationRefused as e:
        out.update(history_refused=str(e), eligible=False, intervals=[])
        return out
    for s in SITES + UNSCOPED_SITES + ORPHAN_SITES:
        horizon, extra, eargs = None, "", ()
        if s.kind == "conversation":
            horizon, cursor = _conv_plan(state, s, sig)
            extra, eargs = _cursor_sql(s, cursor)
        t = _tally(conn, ws, s, cut, horizon, extra, eargs)
        out["ambiguous"] += t["ambiguous"]  # (also inside unscoped_rows / orphan_run_rows for those sites)
        if s in UNSCOPED_SITES:
            out["unscoped_rows"][s.table] = t["raw"] + t["ambiguous"]
        elif s in ORPHAN_SITES:
            out["orphan_run_rows"][s.table] = out["orphan_run_rows"].get(s.table, 0) + t["raw"] + t["ambiguous"]
        else:
            out["sites"][s.name] = t["raw"]
            out["already_pseudonymous"] += t["already_pseudonymous"]
    out["total"] = sum(out["sites"].values())
    return out


# ---- apply -------------------------------------------------------------------------------------------------------

def _is_hex(v: Any) -> bool:
    return isinstance(v, str) and len(v) == 16 and all(c in "0123456789abcdef" for c in v)


def _convert(conn, ws: str, kind: str, value: Any, at_ms: int) -> tuple:
    """(new value, ok). Already-pseudonymous or empty values are returned unchanged and ok."""
    if kind == "chain":
        if not isinstance(value, list):
            return value, True
        out, ok = [], True
        for el in value:
            new, good = _convert(conn, ws, "person", el, at_ms)
            out.append(new)
            ok = ok and good
        return out, ok
    if value is None or value == "":
        return value, True
    if kind == "credential":  # the caller decides (the row's principal was raw); a raw token id looks like a pseudonym
        new = privacy_stage.credential(conn, ws, str(value), at_ms)
        return (new, bool(new))
    if kind != "conversation" and _is_hex(value):  # conversation ids ARE 16 hex raw: the horizon guards them
        return value, True
    if kind == "conversation":
        new = scale.stored_conversation(ws, str(value), scale.conversation_key(), force=True)
    elif kind == "session":
        new = privacy_stage.session(conn, ws, str(value), at_ms)
    else:
        new = privacy_stage.person(conn, ws, str(value), at_ms)
    return (new, bool(new))


def apply(conn, ws: str, batch: int = 1000, force_degraded: bool = False, cutoff: Optional[dt.datetime] = None,
          include_unscoped: bool = False, include_ambiguous: bool = False) -> dict:
    """Pseudonymises the workspace's existing rows in batches (one transaction each).

    Raises `MigrationRefused` in `standard`/`record_nothing`, for a degraded profile without `force_degraded` and when
    the history cannot be trusted; `MigrationLocked` while another apply runs for the workspace. The result carries
    the per-reason counts: migrated, already_pseudonymous, failed, locked_skipped, unscoped_remaining,
    orphan_run_rows, ambiguous (everything but the first two means raw identifiers may remain)."""
    p, ok = _profile(conn, ws)
    if not ok:
        raise MigrationRefused(f"workspace {ws!r} is in mode {p.mode!r}: its identifiers are stored as they are, "
                               "there is nothing to pseudonymise (refusing)")
    if p.degraded and not force_degraded:
        raise MigrationRefused(f"workspace {ws!r} has a degraded (malformed or unreadable) profile: its real mode is "
                               "unknown; fix the profile or pass force_degraded")
    cut, source, reason = resolve_history(conn, ws, cutoff)
    if cut is None:
        raise MigrationRefused(f"cannot tell which rows of workspace {ws!r} are already pseudonyms: {reason}; "
                               "pass an explicit cutoff (everything before it raw, everything at or after it "
                               "pseudonymised)")
    got = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", ("cc_privacy_migrate:" + ws,)).fetchone()[0]
    conn.commit()
    if not got:
        raise MigrationLocked(f"another privacy_migrate apply is running for workspace {ws!r}")
    try:
        return _apply_locked(conn, ws, p, max(1, int(batch)), cut, source, include_unscoped, include_ambiguous)
    finally:
        try:
            conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", ("cc_privacy_migrate:" + ws,))
            conn.commit()
        except Exception:  # noqa: BLE001 - the session lock goes with the connection anyway
            pass


def _apply_locked(conn, ws, p, batch, cut, source, include_unscoped, include_ambiguous) -> dict:
    sig = _signature(cut)
    state = _state(conn, ws)
    conn.commit()
    _check_cutoff(state, source, cut)
    plans = {s.name: _conv_plan(state, s, sig) for s in SITES if s.kind == "conversation"}  # refuses before any write
    if include_ambiguous:
        for s in SITES:
            if s.kind == "conversation" and (state.get(s.name) or {}).get("ambiguous_applied") == sig:
                raise MigrationRefused(f"{s.name}: --include-ambiguous already ran for this history, so its "
                                       "no-timestamp rows are already converted; a repeat would digest them twice")
    out = {"workspace": ws, "mode": p.mode, "history_source": source, "intervals": _iv(cut),
           "include_unscoped": bool(include_unscoped), "include_ambiguous": bool(include_ambiguous),
           "unscoped": "touched (single-workspace installs only)" if include_unscoped else "NOT touched (see plan)",
           "sites": {}, "migrated": 0, "already_pseudonymous": 0, "failed": 0, "locked_skipped": 0,
           "unscoped_remaining": 0, "orphan_run_rows": 0, "ambiguous": 0, "batches": 0}
    for s in SITES + ((UNSCOPED_SITES + ORPHAN_SITES) if include_unscoped else ()):
        horizon, cursor = plans.get(s.name, (None, None))
        r = _apply_site(conn, ws, s, batch, cut, sig, horizon, cursor, include_ambiguous)
        out["sites"][s.name] = r
        for k in ("migrated", "failed", "locked_skipped", "batches"):
            out[k] += r[k]
    # what is left, counted from the database (never from the run alone)
    for s in SITES:
        ins, iargs = _inside(s, cut)
        out["already_pseudonymous"] += _count(conn, s, ws, f" AND ({ins})", iargs)
        if not include_ambiguous:
            out["ambiguous"] += _count(conn, s, ws, f" AND {_needs(s)} AND {s.ts} IS NULL", ())
    for s in UNSCOPED_SITES + ORPHAN_SITES:
        t = _tally(conn, ws, s, cut, None)
        if not include_unscoped:
            out["unscoped_remaining" if s in UNSCOPED_SITES else "orphan_run_rows"] += t["raw"] + t["ambiguous"]
        elif not include_ambiguous:
            out["ambiguous"] += t["ambiguous"]
    return out


def _apply_site(conn, ws: str, s: Site, batch: int, cut, sig: str, horizon: Optional[str], cursor: Optional[list],
                include_ambiguous: bool) -> dict:
    res = {"migrated": 0, "failed": 0, "locked_skipped": 0, "batches": 0}
    conv = s.kind == "conversation"
    cond = _needs(s)
    scope, sargs = _raw_scope(s, cut, include_ambiguous, horizon)
    nws = s.where_ws.count("%(ws)s")
    where = s.where_ws.replace("%(ws)s", "%s")
    keys = ", ".join(f"t.{k}" for k in s.keys)
    cols = "t.detail, t.decision" if s.kind == "attribution" else ", ".join(f"t.{c}" for c, _ in s.cols)
    sel = f"{keys}, {_ts_ms(s)}" + (f", {cols}" if cols else "")
    key_where = " AND ".join(f"{k} = %s" for k in s.keys)
    horizon_new = cut[-1][0].isoformat()
    tokens = {str(r[0]).strip() for r in conn.execute("SELECT token_id FROM cc_workspace_tokens WHERE workspace_id = %s",
                                                      (ws,)).fetchall()}
    last: Optional[list] = cursor
    nk = len(s.keys)
    while True:
        with conn.transaction():
            extra, cargs = _cursor_sql(s, last)
            base = f"FROM {s.table} t WHERE {where} AND {cond}{scope}{extra}"
            bargs = (ws,) * nws + sargs + cargs
            rows = conn.execute(f"SELECT {sel} {base} ORDER BY {keys} LIMIT %s FOR UPDATE OF t SKIP LOCKED",
                                bargs + (batch,)).fetchall()
            exhausted = len(rows) < batch
            # rows another transaction holds were skipped by SKIP LOCKED: find them (plain read, no lock) in the key
            # range this batch covers, so they are counted and a conversation site never completes over them
            rng, rargs = "", ()
            if not exhausted:
                rng = f" AND ({keys}) <= ({', '.join(['%s'] * nk)})"
                rargs = tuple(rows[-1][:nk])
            seen = {tuple(r[:nk]) for r in rows}
            every = [tuple(r) for r in conn.execute(f"SELECT {keys} {base}{rng} ORDER BY {keys}", bargs + rargs)]
            skipped = [k for k in every if k not in seen]
            if conv and skipped:  # stop before the first skipped row; the cursor stays there
                first = every.index(skipped[0])
                keep = set(every[:first])
                rows = [r for r in rows if tuple(r[:nk]) in keep]
            res["locked_skipped"] += len(skipped)
            start = last
            stop = bool(conv and skipped)
            for row in rows:
                key, at_ms, vals = list(row[:nk]), int(row[nk]), row[nk + 1:]
                last = key
                if s.kind == "attribution":
                    detail, note = vals
                    if isinstance(detail, str):
                        detail = json.loads(detail)
                    raw = detail.get("principal_id")
                    pid, ok1 = _convert(conn, ws, "person", raw, at_ms)
                    chain, ok2 = _convert(conn, ws, "chain", detail.get("chain"), at_ms)
                    if not (ok1 and ok2):
                        res["failed"] += 1
                        continue
                    d2 = dict(detail)
                    cred_raw = detail.get("credential_id")
                    cred_new = cred_raw
                    if cred_raw and str(cred_raw) in tokens:  # a token id of this workspace is raw (a pseudonym never is)
                        cred_new, ok3 = _convert(conn, ws, "credential", cred_raw, at_ms)
                        if not ok3:
                            res["failed"] += 1
                            continue
                        d2["credential_id"] = cred_new
                    if "principal_id" in d2:
                        d2["principal_id"] = pid
                    if "chain" in d2:
                        d2["chain"] = chain
                    note2 = note
                    if raw and not _is_hex(raw) and isinstance(note, str):
                        # only the "principal <raw>" token (a raw id may also occur inside other words)
                        note2 = re.sub(r"(?<=principal )" + re.escape(str(raw)) + r"(?=$|[\s,;:])", lambda _m: pid, note)
                    if cred_new != cred_raw and isinstance(note2, str):
                        note2 = re.sub(r"(?<=token )" + re.escape(str(cred_raw)) + r"(?=:)", lambda _m: cred_new, note2)
                    conn.execute(f"UPDATE {s.table} SET detail = %s::jsonb, decision = %s WHERE {key_where}",
                                 (json.dumps(d2), note2, *key))
                else:
                    new, good = [], True
                    for (c, kind), v in zip(s.cols, vals):
                        if kind == "credential" and str(v).strip() not in tokens:  # already a pseudonym
                            new.append(v)
                            continue
                        nv, ok_ = _convert(conn, ws, kind, v, at_ms)
                        new.append(nv)
                        good = good and ok_
                    if not good:
                        res["failed"] += 1
                        if conv:  # a conversation site cannot skip a row: it resumes from here next run
                            last = _prev_key(key, rows, nk, start)
                            stop = True
                            break
                        continue
                    if all(n == o for n, o in zip(new, vals)):
                        continue
                    sets = ", ".join(f"{c} = %s" + ("::jsonb" if k == "chain" else "") for c, k in s.cols)
                    args = [json.dumps(v) if k == "chain" else v for (c, k), v in zip(s.cols, new)]
                    conn.execute(f"UPDATE {s.table} SET {sets} WHERE {key_where}", (*args, *key))
                    for (c, kind), o, n in zip(s.cols, vals, new):
                        if kind == "credential" and o and n != o:  # the run's namespace row names the token too
                            conn.execute("UPDATE cc_run_namespaces SET assigned_by = %s WHERE run_id = %s AND "
                                         "assigned_by = %s", (f"token:{n}", key[0], f"token:{o}"))
                res["migrated"] += 1
            finished = stop or exhausted
            if conv:
                _save_state(conn, ws, {**_state(conn, ws), s.name: {
                    "sig": sig, "from": horizon, "horizon": horizon_new,
                    "ambiguous_applied": sig if include_ambiguous else
                    (_state(conn, ws).get(s.name) or {}).get("ambiguous_applied"),
                    "cursor": [str(x) for x in last] if last else None,
                    "done": bool(finished and not stop)}})
        conn.commit()
        if rows:
            res["batches"] += 1
        if finished:
            return res


def _prev_key(key: list, rows: list, nk: int, start: Optional[list]) -> Optional[list]:
    """The key of the row before the failed one in this batch (the cursor stays before the failure)."""
    idx = next(i for i, r in enumerate(rows) if list(r[:nk]) == key)
    return list(rows[idx - 1][:nk]) if idx else start


def reset_state(conn, ws: str, apply: bool = False, confirmed: bool = False,
                cutoff: Optional[dt.datetime] = None) -> dict:
    """Forgets which conversation ids earlier runs converted. Dry run (default): per site, how many rows a rerun
    would touch again. Deleting needs `apply` AND `confirmed` (it can make a rerun digest converted rows twice)."""
    if apply and not confirmed:
        raise MigrationRefused("--reset-state with --apply also needs --i-understand-double-digest")
    cut, _, _ = resolve_history(conn, ws, cutoff)
    state = _state(conn, ws)
    sites = {}
    for s in SITES:
        if s.kind == "conversation" and state.get(s.name):
            sc, sargs = _raw_scope(s, cut, False, None) if cut else ("", ())
            sites[s.name] = int(_count(conn, s, ws, f" AND {_needs(s)}{sc}", sargs))
    if apply:
        got = conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", ("cc_privacy_migrate:" + ws,)).fetchone()[0]
        if not got:
            raise MigrationLocked(f"another privacy_migrate apply is running for workspace {ws!r}")
        try:
            conn.execute("UPDATE cc_workspace_settings SET settings = settings - %s WHERE workspace_id = %s",
                         (SETTINGS_KEY, ws))
            conn.commit()
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", ("cc_privacy_migrate:" + ws,))
            conn.commit()
    return {"workspace": ws, "reset": bool(apply), "rows_a_rerun_would_touch": sites}


# ---- CLI ---------------------------------------------------------------------------------------------------------

EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_LEFTOVERS, EXIT_LOCKED = 0, 2, 3, 4, 5


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m context_compiler.privacy_migrate",
        description="Pseudonymise a workspace's existing rows (dry run unless --apply). Exit codes: 0 nothing raw "
                    "remains; 2 usage; 3 refused (mode, degraded profile or an audit history that cannot be "
                    "trusted: pass --cutoff); 4 raw identifiers may remain (failed, locked_skipped, "
                    "unscoped_remaining, orphan_run_rows or ambiguous is non-zero); 5 another apply holds the "
                    "workspace lock. Known limits: a changed storage_epoch means old rows get pseudonyms under the "
                    "CURRENT epoch rules (linkable to new rows within that epoch only); --cutoff with "
                    "--force-degraded can pseudonymise a workspace whose real mode is standard (operator "
                    "responsibility); a raw person/session id that is itself 16 lowercase hex is taken for an "
                    "already-made pseudonym and left alone.")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    ap.add_argument("--batch", type=int, default=1000)
    ap.add_argument("--force-degraded", action="store_true")
    ap.add_argument("--cutoff", help="ISO 8601 time the workspace left Standard: rows created before it are raw, at "
                    "or after it already pseudonyms. Default: the pseudonymous intervals recorded in the profile "
                    "audit (refuses when the audit cannot tell).")
    ap.add_argument("--include-unscoped", action="store_true",
                    help="also convert cc_telemetry/cc_spans rows no run links to a workspace and rows whose run "
                    "belongs to no workspace. Safe ONLY on a single-workspace install: on a shared install they "
                    "may belong to another workspace.")
    ap.add_argument("--include-ambiguous", action="store_true",
                    help="also convert rows with no timestamp (their age is unknown, so they may already be "
                    "pseudonyms; conversation ids would be digested twice).")
    ap.add_argument("--reset-state", action="store_true",
                    help="forget what earlier runs converted (conversation sites). Without --apply only prints, per "
                    "site, how many rows a rerun would touch again; deleting needs --apply AND "
                    "--i-understand-double-digest.")
    ap.add_argument("--i-understand-double-digest", action="store_true", dest="understood")
    a = ap.parse_args(argv)
    dsn = os.environ.get("CC_METRICS_DSN", "")
    if not dsn:
        print("CC_METRICS_DSN is not set", file=sys.stderr)
        return EXIT_USAGE
    import psycopg
    try:
        cutoff = dt.datetime.fromisoformat(a.cutoff) if a.cutoff else None
    except ValueError:
        print("--cutoff must be ISO 8601", file=sys.stderr)
        return EXIT_USAGE
    with psycopg.connect(dsn) as conn:
        try:
            if a.reset_state:
                result = reset_state(conn, a.workspace, a.apply, a.understood, cutoff)
                print(json.dumps(result, indent=2))
                return EXIT_OK
            if a.apply:
                result = apply(conn, a.workspace, a.batch, a.force_degraded, cutoff, a.include_unscoped,
                               a.include_ambiguous)
            else:
                result = plan(conn, a.workspace, cutoff)
        except MigrationRefused as e:
            print(f"refused: {e}", file=sys.stderr)
            return EXIT_REFUSED
        except MigrationLocked as e:
            print(f"locked: {e}", file=sys.stderr)
            return EXIT_LOCKED
    print(json.dumps(result, indent=2))
    if not a.apply and not result["eligible"]:
        print(f"refused: {result['history_refused'] or 'workspace is not in a pseudonymous mode'}", file=sys.stderr)
        return EXIT_REFUSED
    if a.apply:
        left = {k: result[k] for k in LEFTOVERS if result[k]}
    else:
        left = {k: v for k, v in (("unscoped_remaining", sum(result["unscoped_rows"].values())),
                                  ("orphan_run_rows", sum(result["orphan_run_rows"].values())),
                                  ("ambiguous", result["ambiguous"])) if v}
    if left:
        print(f"raw identifiers may remain: {left}", file=sys.stderr)
        return EXIT_LEFTOVERS
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
