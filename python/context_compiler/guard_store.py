"""Runaway guard storage: settings and stop requests (dashboard writes, proxy reads every 5 s), the spend recorded
before the proxy started, and the shared settings validator. The proxy never touches the database on the request
path: GuardLoader runs on its own thread and hands RunawayGuard a snapshot."""
from __future__ import annotations

import json
import logging
import threading
import time
import unicodedata
from typing import Any, Callable, Optional

from context_compiler import _core
from context_compiler import scale as _scale
from context_compiler.guard import (DEFAULT_SETTINGS, LIMITS, LOOP_WINDOW, Limit, RunawayGuard, _limits_of,
                                     _settings_json)
from context_compiler.llm_usage import cost_of

logger = logging.getLogger("context_compiler.guard_store")

SETTINGS_SQL = "SELECT scope, warn, block, enabled FROM cc_guard_settings"
SETTING_UPSERT_SQL = """INSERT INTO cc_guard_settings (scope, warn, block, enabled, updated_at)
VALUES (%s, %s, %s, %s, NOW())
ON CONFLICT (scope) DO UPDATE SET warn = EXCLUDED.warn, block = EXCLUDED.block, enabled = EXCLUDED.enabled,
    updated_at = NOW()"""
SETTING_RESET_SQL = "DELETE FROM cc_guard_settings WHERE scope = %s"
STOPS_SQL = "SELECT run_id FROM cc_guard_stops"
STOPS_LIST_SQL = "SELECT run_id, stopped_at, note FROM cc_guard_stops ORDER BY stopped_at DESC LIMIT 200"
STOP_UPSERT_SQL = """INSERT INTO cc_guard_stops (run_id, note) VALUES (%s, %s)
ON CONFLICT (run_id) DO UPDATE SET note = EXCLUDED.note"""
STOP_DELETE_SQL = "DELETE FROM cc_guard_stops WHERE run_id = %s"
EVENTS_SQL = """SELECT created_at, run_id, root_run_id, request_id, kind, action, message, usd FROM cc_guard_events
WHERE (%(run)s::uuid IS NULL OR run_id = %(run)s::uuid OR root_run_id = %(run)s::uuid)
ORDER BY created_at DESC LIMIT %(limit)s"""
EVENTS_SUMMARY_SQL = """SELECT COUNT(*) FILTER (WHERE action = 'warn'), COUNT(*) FILTER (WHERE action = 'block')
FROM cc_guard_events WHERE created_at >= %(since)s"""
EVENT_COUNTS_SQL = """SELECT root_run_id, COUNT(*) FILTER (WHERE action = 'warn'), COUNT(*) FILTER (WHERE action = 'block')
FROM cc_guard_events WHERE root_run_id = ANY(%(ids)s::uuid[]) GROUP BY root_run_id"""
#: Children of the roots (their spend is session spend).
FAMILY_SQL = "SELECT run_id, parent_run_id FROM cc_runs WHERE parent_run_id = ANY(%(roots)s::uuid[])"
#: Spend recorded before this proxy process started, per run and model (cost is priced in Python: cost_of).
BASE_SQL = """SELECT run_id, model, SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens),
       SUM(cache_write_tokens), SUM(cache_write_1h_tokens)
FROM cc_llm_usage WHERE run_id = ANY(%(ids)s::uuid[]) AND created_at < to_timestamp(%(boot)s)
GROUP BY run_id, model"""
#: The roots' turn base: the highest turn number stored before this proxy process started (MAX(turn_seq) over the
#: root's pre-boot cc_llm_usage rows, as runs.TURN_BASE_SQL but restricted to pre-boot rows; every request writes a
#: usage row, so cc_trace_steps adds nothing here and a database without it still loads).
#: Turn numbers are absolute: the live tracker continues a session's numbering from the stored maximum (its turn
#: seed, read before this process wrote anything), so the guard's session turns are max(base, live turn), never a
#: sum. cc_runs.turns is not used: it is a cumulative counter that, read here, already holds this process's turns
#: (and the live number already continues from it, through the seed); the base is only a floor for a root whose
#: live turn is still below the stored maximum.
TURNS_SQL = """SELECT r.run_id, COALESCE((SELECT MAX(u.turn_seq) FROM cc_llm_usage u
        WHERE u.run_id = r.run_id AND u.created_at < to_timestamp(%(boot)s)), 0)
FROM cc_runs r WHERE r.run_id = ANY(%(roots)s::uuid[])"""
DAY_SQL = """SELECT model, SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens), SUM(cache_write_tokens),
       SUM(cache_write_1h_tokens)
FROM cc_llm_usage WHERE created_at >= to_timestamp(%(start)s) AND created_at < to_timestamp(%(boot)s)
GROUP BY model"""

RULES_SQL = "SELECT id, rule FROM cc_rules ORDER BY id"
#: Anything in cc_rules that says settings were migrated (or that the user already edits built-ins).
MIGRATED_SQL = "SELECT 1 FROM cc_rules WHERE updated_by = 'migration' OR builtin LIMIT 1"
RULE_INSERT_SQL = """INSERT INTO cc_rules (id, rule, version, builtin, updated_at, updated_by)
VALUES (%s, %s::jsonb, 1, TRUE, NOW(), 'migration') ON CONFLICT (id) DO NOTHING"""
_ERROR_MAX = 500
META_GET_SQL = "SELECT value FROM cc_rule_meta WHERE key = 'migration'"
META_SET_SQL = """INSERT INTO cc_rule_meta (key, value, updated_at) VALUES ('migration', %s::jsonb, NOW())
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"""

_BOUNDS = {"usd": (0.01, 100000.0), "turns": (1.0, 100000.0), "repeats": (2.0, float(LOOP_WINDOW)),
           "errors": (2.0, 1000.0)}


def validate_setting(scope: str, body: Any):
    """A Limit from {warn, block, enabled} (null = that level off), or a fixed error message."""
    if scope not in LIMITS:
        return "unknown guard setting"
    if not isinstance(body, dict) or set(body) - {"warn", "block", "enabled"}:
        return "body must be {warn, block, enabled}"
    lo, hi = _BOUNDS[LIMITS[scope][1]]
    vals = {}
    for k in ("warn", "block"):
        v = body.get(k)
        if v is None:
            vals[k] = None
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
            return f"{k} must be a number from {lo:g} to {hi:g}, or null"
        vals[k] = float(v)
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        return "enabled must be true or false"
    if vals["warn"] is not None and vals["block"] is not None and vals["block"] < vals["warn"]:
        return "block must be at least warn"
    return Limit(vals["warn"], vals["block"], enabled)


def parse_settings(rows: Any) -> dict:
    """scope -> Limit for valid stored rows (unknown scopes and invalid values are ignored: defaults apply)."""
    out = {}
    for scope, warn, block, enabled in rows or ():
        v = validate_setting(scope, {"warn": warn, "block": block, "enabled": bool(enabled)})
        if isinstance(v, Limit):
            out[scope] = v
    return out


def settings_rows(rows: Any) -> list:
    """The dashboard's view: every limit, current value (stored or default), its default and whether a row exists."""
    cur = {**DEFAULT_SETTINGS, **parse_settings(rows)}
    custom = {r[0] for r in rows or () if r[0] in LIMITS}
    return [{"scope": s, "label": LIMITS[s][0], "unit": LIMITS[s][1], "warn": cur[s].warn, "block": cur[s].block,
             "enabled": cur[s].enabled, "custom": s in custom,
             "default": {"warn": d.warn, "block": d.block, "enabled": d.enabled}}
            for s, d in DEFAULT_SETTINGS.items()]


def _cost(model, inp, out, cr, cw, cw1h) -> float:
    return cost_of(model or "", int(inp or 0), int(out or 0), int(cr or 0), int(cw or 0), int(cw1h or 0))["cost"]


def bases_from(roots: list, family_rows: Any, usage_rows: Any, turn_rows: Any = ()) -> dict:
    """{root: {"family_cost", "turns", "runs": {run_id: cost}}} from FAMILY_SQL, BASE_SQL and TURNS_SQL rows. turns:
    the highest turn number stored before this process (TURNS_SQL); the guard compares max(turns, live turn)."""
    root_of = {str(rid): str(parent) for rid, parent in family_rows or ()}
    out = {r: {"family_cost": 0.0, "turns": 0, "runs": {}} for r in roots}
    for run_id, model, inp, out_t, cr, cw, cw1h in usage_rows or ():
        rid = str(run_id)
        root = rid if rid in out else root_of.get(rid)
        if root not in out:
            continue
        c = _cost(model, inp, out_t, cr, cw, cw1h)
        b = out[root]
        b["family_cost"] += c
        b["runs"][rid] = b["runs"].get(rid, 0.0) + c
    for run_id, base in turn_rows or ():
        rid = str(run_id)
        if rid in out:
            out[rid]["turns"] = max(int(base or 0), 0)
    return out


def _soft(conn: Any, sql: str, params: Any = None) -> list:
    """Rows, or [] when the guard table does not exist yet (the transaction is rolled back so later reads work)."""
    try:
        return conn.execute(sql, params).fetchall()
    except Exception as e:
        if type(e).__name__ != "UndefinedTable":
            raise
        conn.rollback()
        conn.execute(STATEMENT_TIMEOUT_SQL)  # the rollback ended the step's transaction: bound the rest of it too
        return []


#: Every loader step runs under this (SET LOCAL: it ends with the step's transaction, never leaks into the pool).
STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '3s'"


def _step(conn: Any, fn: Callable) -> Any:
    """Run one read-only step in its own transaction bounded by STATEMENT_TIMEOUT_SQL; always rolled back (a
    failed step leaves the connection usable for the next one)."""
    try:
        conn.execute(STATEMENT_TIMEOUT_SQL)
        return fn()
    finally:
        try:
            conn.rollback()  # read-only work; never leave a transaction open on a pooled connection
        except Exception:
            pass


def load_controls(conn: Any) -> dict:
    """Settings and stop requests (missing tables read as none)."""
    return _step(conn, lambda: {"settings": parse_settings(_soft(conn, SETTINGS_SQL)),
                                "stops": {str(r[0]) for r in _soft(conn, STOPS_SQL)}})


_builtin_ids: Optional[frozenset] = None


def default_builtin_rules(settings_json: str = "{}") -> list:
    """The built-in rules at their defaults: the guard limits (from guard settings JSON), then the content
    moderation rules (`builtin.moderation.<category>`)."""
    return json.loads(_core.rules_from_settings(settings_json)) + json.loads(_core.moderation_default_rules())


def builtin_ids() -> frozenset:
    """The ids of the engine's built-in rules (guard limits and content moderation)."""
    global _builtin_ids
    if _builtin_ids is None:
        _builtin_ids = frozenset(r["id"] for r in default_builtin_rules())
    return _builtin_ids


def sanitize_rules(rules: Any, source: str, problems: list) -> list:
    """The rule dicts of `rules` that can be loaded; a non-dict, a rule without an id or a `builtin.*` id that is not
    one of the engine's built-ins is skipped, with a short note appended to `problems`."""
    out = []
    if not isinstance(rules, (list, tuple)):
        if rules is not None:
            problems.append(f"{source}: rules must be a list")
        return out
    ok_builtin = builtin_ids()
    for r in rules:
        rid = r.get("id") if isinstance(r, dict) else None
        if not isinstance(rid, str) or not rid:
            problems.append(f"{source}: a rule without an id was skipped")
        elif rid.startswith("builtin.") and rid not in ok_builtin:
            problems.append(f"{source}: {rid[:60]}: not a built-in rule id, skipped")
        else:
            out.append(r)
    return out


def load_rules(conn: Any, problems: Optional[list] = None) -> list:
    """The stored rules as rule dicts (the `rule` column only: the row's own columns never enter the rule). Rows
    whose rule is unreadable, whose id differs from the row's, or whose id claims `builtin.` without being a
    built-in are skipped and described in `problems`. A missing table reads as none."""
    problems = problems if problems is not None else []
    rules = []
    for rid, rule in _soft(conn, RULES_SQL):
        if isinstance(rule, (str, bytes)):
            try:
                rule = json.loads(rule)
            except ValueError:
                rule = None
        if not isinstance(rule, dict) or rule.get("id") != rid:
            problems.append(f"database: {str(rid)[:60]}: unreadable rule, skipped")
            continue
        rules.append(rule)
    return sanitize_rules(rules, "database", problems)


def merge_rules(*sources: list) -> list:
    """Rules in order of the sources; the same id in a later source replaces the earlier one."""
    merged: dict = {}
    for src in sources:
        for r in src:
            merged[r["id"]] = r
    return list(merged.values())


#: migrate_settings result when cc_rules or cc_guard_settings do not exist yet: nothing was decided, retry later.
TABLES_MISSING = -1


def migrate_settings(conn: Any, skipped: Optional[dict] = None) -> int:
    """Once: the user's cc_guard_settings rows become built-in rule overrides in cc_rules (updated_by='migration').
    Does nothing when cc_rules already holds a migration row or any built-in row (`skipped` then gets the reasons
    recorded by the migration that ran, from cc_rule_meta). A scope the engine rejects keeps its defaults and is
    recorded in `skipped` ({scope: reason}) and in cc_rule_meta. cc_guard_settings is left as it is. Returns the
    number of rules inserted, or TABLES_MISSING when a table does not exist yet (nothing is recorded: retry)."""
    skipped = skipped if skipped is not None else {}
    try:
        conn.execute("SET LOCAL lock_timeout = '5s'")
        conn.execute(STATEMENT_TIMEOUT_SQL)
        if conn.execute(MIGRATED_SQL).fetchall():
            try:
                row = conn.execute(META_GET_SQL).fetchone()
                if row and isinstance(row[0], dict):
                    skipped.update(row[0].get("skipped") or {})
            except Exception as e:
                if type(e).__name__ != "UndefinedTable":
                    raise
            conn.rollback()
            return 0
        rows = conn.execute(SETTINGS_SQL).fetchall()
        valid = parse_settings(rows)
        inserts = []
        for scope, _warn, _block, _enabled in rows:
            if scope not in LIMITS:
                continue
            if scope not in valid:
                skipped[scope] = "stored value is not valid, defaults kept"
                continue
            try:
                converted = json.loads(_core.rules_from_settings(_settings_json({scope: valid[scope]})))
                mine = [r for r in converted if r["id"] in (f"builtin.{scope}", f"builtin.{scope}.block")]
                check = _core.rules_validate(json.dumps(mine))
                if not mine or not check["ok"]:
                    errs = check["errors"][0] if check["errors"] else {}
                    raise ValueError(str(errs.get("message") or "rejected"))
            except ValueError as e:
                skipped[scope] = str(e)[:120]
                continue
            inserts.extend(mine)
        for r in inserts:
            conn.execute(RULE_INSERT_SQL, (r["id"], json.dumps(r)))
        conn.execute(META_SET_SQL, (json.dumps({"done_at": time.time(), "skipped": skipped}),))
        if inserts:
            _withdraw(conn)
        conn.commit()
        return len(inserts)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        if type(e).__name__ == "UndefinedTable":
            return TABLES_MISSING
        raise


def _drop_text(rule: Any, errors: Any) -> str:
    rid = rule.get("id") if isinstance(rule, dict) else "?"
    first = errors[0] if isinstance(errors, (list, tuple)) and errors and isinstance(errors[0], dict) else {}
    return f"{str(rid)[:60]}.{first.get('field') or '?'}: {first.get('message') or 'invalid'}, dropped"


def apply_rules(guard: RunawayGuard, settings: Optional[dict], rules: list, problems: list,
                stops: Any = None) -> Optional[str]:
    """Load `rules` (built-ins come from `settings`, {} = the defaults) into `guard`. A rule that fails
    validation is dropped on its own (a built-in override falls back to its default) so one bad rule never blocks
    the others; every drop is described. Returns a short secret-free text of everything that was skipped or
    dropped (None when nothing was), or "rules not applied: ..." when even the remaining set was rejected (the
    guard keeps the previous set)."""
    notes = list(problems)

    def apply(rs: list) -> None:
        guard.apply_snapshot(settings=settings, stops=stops, rules=rs)

    def finish() -> Optional[str]:
        return " | ".join(notes)[:_ERROR_MAX] or None

    try:
        apply(rules)
        return finish()
    except ValueError as e:
        if not (e.args and isinstance(e.args[0], list)):
            raise
    kept = []
    for r in rules:
        res = _core.rules_validate(json.dumps([r]))
        if res["ok"]:
            kept.append(r)
        else:
            notes.append(_drop_text(r, res["errors"]))
    try:
        apply(kept)
        return finish()
    except ValueError as e:
        if not (e.args and isinstance(e.args[0], list)):
            raise
        bad = {str(x.get("rule_id")) for x in e.args[0] if isinstance(x, dict)}
    # a cross-rule error (e.g. a built-in's block below its warn): drop the named rules and the built-in's sibling
    bases = {i[:-6] if i.endswith(".block") else i for i in bad if i.startswith("builtin.")}
    left = []
    for r in kept:
        rid = r["id"]
        base = rid[:-6] if rid.endswith(".block") else rid
        if rid in bad or (rid.startswith("builtin.") and base in bases):
            notes.append(f"{rid[:60]}: rejected with the rest of the set, dropped")
        else:
            left.append(r)
    try:
        apply(left)
    except ValueError as e:
        if not (e.args and isinstance(e.args[0], list)):
            raise
        notes.append("rules not applied: " + rules_error_text(e.args[0]))
    return finish()


def apply_config_rules(guard: RunawayGuard, config_rules: Any) -> Optional[str]:
    """A proxy without a loader (no database): the sanitized config rules, once at startup. Returns the problems
    text (None when none); the guard keeps its defaults for anything rejected."""
    problems: list = []
    rules = sanitize_rules(config_rules, "config", problems)
    if not rules:
        return " | ".join(problems)[:_ERROR_MAX] or None
    return apply_rules(guard, {}, rules, problems)


def rules_error_text(errors: Any) -> str:
    """A short, secret-free description of an engine error list ({rule_id, field, message} items)."""
    if isinstance(errors, (list, tuple)):
        parts = [f"{e.get('rule_id') or '?'}.{e.get('field') or '?'}: {e.get('message') or 'invalid'}"
                 if isinstance(e, dict) else "invalid" for e in errors[:5]]
        more = f" (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        return ("; ".join(parts) + more)[:_ERROR_MAX]
    return "invalid rules"


def load_spend(conn: Any, roots: list, day: Optional[tuple], boot: float) -> dict:
    """Pre-boot bases for `roots` and the pre-boot spend of `day` (key, start ts)."""
    def run() -> dict:
        out: dict = {}
        if roots:
            fam = conn.execute(FAMILY_SQL, {"roots": list(roots)}).fetchall()
            ids = sorted({str(r[0]) for r in fam} | set(roots))
            usage = conn.execute(BASE_SQL, {"ids": ids, "boot": boot}).fetchall()
            turns = conn.execute(TURNS_SQL, {"roots": list(roots), "boot": boot}).fetchall()
            out["bases"] = bases_from(list(roots), fam, usage, turns)
        if day:
            rows = conn.execute(DAY_SQL, {"start": day[1], "boot": boot}).fetchall()
            out["day"] = (day[0], sum(_cost(*r) for r in rows))
        return out
    return _step(conn, run) if roots or day else {}


#: C3 R3 SO14: bases of the roots active on this replica are re-read this often (multi-replica only).
BASES_S = 1.0
#: A root counts as active here while its latest request is at most this old.
ACTIVE_ROOT_S = 60.0
#: At most this many active roots per refresh (most recent first).
ACTIVE_ROOT_LIMIT = 200


def load_live_bases(conn: Any, roots: list) -> dict:
    """{root: {"family_cost", "turns", "runs"}} over everything every replica recorded for `roots` (load_spend's
    queries without the boot cut-off): the input of RunawayGuard.refresh_bases."""
    if not roots:
        return {}
    return load_spend(conn, list(roots), None, time.time() + 86400.0).get("bases") or {}


def load_snapshot(conn: Any, roots: list, day: Optional[tuple], boot: float) -> dict:
    """Settings, stop requests, pre-boot bases for `roots` and the pre-boot spend of `day` (key, start ts)."""
    return {**load_controls(conn), **load_spend(conn, roots, day, boot)}


def _config_channels(value: Any) -> dict:
    from context_compiler.rule_actions import config_channels
    return config_channels(value)


class GuardLoader:
    """Reloads the guard's settings, stop requests and pre-boot spend every `interval` seconds on a daemon thread.
    `connect` returns a context-managed connection (PostgresSink._pool.connection). A failure keeps the last
    snapshot and is logged by exception type only.

    C3 R3 (SO11, SO14): with the replica's `scale.SnapshotHub` (`hub`) a `rules` snapshot move (rules, channels,
    settings, stops: push or the 1 s pull) wakes the loader at once; the `interval` reload stays as the safety net.
    `status()["stale"]` is `cc_scale`'s fail-open freshness answer: the guard keeps its last snapshot either way.

    With `bases_when` (a callable: True while more than one proxy replica is live) a second thread re-reads, every
    `bases_s` (1 s), the spend and turns every replica recorded for the roots active here (`load_live_bases` ->
    `RunawayGuard.refresh_bases`), so per-run limits hold across replicas (SO14). A failure keeps the last bases
    (spend limits use them: open, as today). Without it (one replica, local mode) nothing more is read."""

    def __init__(self, guard: RunawayGuard, connect: Callable, boot: float, interval: float = 5.0,
                 config_rules: Optional[list] = None, config_channels: Any = None, hub: Any = None,
                 bases_when: Optional[Callable[[], bool]] = None, bases_s: float = BASES_S):
        self.guard, self._connect, self.boot, self.interval = guard, connect, float(boot), float(interval)
        self._hub = hub
        self._bases_when, self.bases_s = bases_when, float(bases_s)
        self.bases_refreshes = self.bases_errors = 0
        self.bases_at: Optional[float] = None  # wall time of the latest successful refresh
        self._wake = threading.Event()
        self.wakes = 0
        problems: list = []
        #: Rules from cc.config.json ("rules"): below the database's rules in merge order.
        self.config_rules = sanitize_rules(config_rules, "config", problems)
        self._config_problems = problems
        #: Notification channels from cc.config.json ("rule_channels"); the database's win on the same id.
        self._config_channels = _config_channels(config_channels)
        #: id -> channel (kind, config) in use: config merged with cc_rule_channels (reloaded every `interval`).
        self._channels: dict = dict(self._config_channels)
        #: Why the latest rule set was not (fully) used; None when it was.
        self.rules_error: Optional[str] = " | ".join(problems)[:_ERROR_MAX] or None
        self._logged_rules_error: Optional[str] = None
        self.rule_history_status = "key_unconfigured" if guard._revision_key is None else "pending"
        self.migration: Optional[dict] = None  # {"migrated": n, "skipped": {scope: reason}, "error": type or None}
        self._migrated = False
        self._logged_migration_error: Optional[str] = None
        self.failures = 0  # loads with any failed step
        self.last_error: Optional[str] = None  # exception type of the latest load's failure; None after a clean load
        self.loaded_at: Optional[float] = None  # wall time settings and stops were last reloaded
        self.spend_loaded_at: Optional[float] = None  # wall time the pre-boot spend step last succeeded
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="cc-guard-loader", daemon=True)
        if hub is not None:
            hub.register("rules", self.invalidate)

    def start(self) -> "GuardLoader":
        self._thread.start()
        if self._bases_when is not None:
            threading.Thread(target=self._bases_loop, name="cc-guard-bases", daemon=True).start()
        return self

    def _bases_loop(self) -> None:
        while not self._stop.wait(self.bases_s):
            self.refresh_bases_once()

    def refresh_bases_once(self) -> bool:
        """One refresh of the active roots' bases (skipped while `bases_when` says one replica). True when it ran
        and succeeded."""
        try:
            if self._bases_when is None or not self._bases_when():
                return False
            roots = self.guard.active_roots(ACTIVE_ROOT_S, ACTIVE_ROOT_LIMIT)
            if not roots:
                return False
            with self._connect() as conn:
                bases = load_live_bases(conn, roots)
            self.guard.refresh_bases(bases)
            self.bases_refreshes += 1
            self.bases_at = time.time()
            return True
        except Exception as e:  # noqa: BLE001 - the last bases stay; type only
            self.bases_errors += 1
            logger.warning("guard bases not refreshed (non-fatal): %s", type(e).__name__)
            return False

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def invalidate(self) -> None:
        """A `rules` snapshot moved (or the hub reset): reload now."""
        self.wakes += 1
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()  # before the load: a move during it wakes the next one
            self.load_once()
            self._wake.wait(self.interval)

    def load_once(self) -> bool:
        """Settings and stops first, then pre-boot spend, each applied as soon as it loads: a failing spend query
        never keeps settings and stop requests from reloading. True when every step succeeded."""
        error = None
        try:
            with self._connect() as conn:
                if not self._migrated:
                    self._migrate(conn)
                try:
                    self._load_controls_and_rules(conn)
                    self.loaded_at = time.time()
                except Exception as e:
                    error = error or type(e).__name__
                    logger.warning("guard settings not reloaded (non-fatal): %s", type(e).__name__)
                try:
                    self._load_channels(conn)
                except Exception as e:
                    logger.warning("rule channels not reloaded (non-fatal): %s", type(e).__name__)
                try:
                    self.guard.apply_snapshot(**load_spend(conn, self.guard.roots_needing_base(),
                                                           self.guard.day_needs_base(), self.boot))
                    self.spend_loaded_at = time.time()
                except Exception as e:
                    error = error or type(e).__name__
                    logger.warning("guard pre-boot spend not reloaded (non-fatal): %s", type(e).__name__)
        except Exception as e:
            error = error or type(e).__name__
            logger.warning("guard loader could not connect (non-fatal): %s", type(e).__name__)
        self.last_error = error
        if error:
            self.failures += 1
        return error is None

    def _migrate(self, conn: Any) -> None:
        skipped: dict = {}
        error = None
        try:
            n = migrate_settings(conn, skipped)
            if n == TABLES_MISSING:
                error = "tables missing"  # decided nothing: retry on the next load
            else:
                self._migrated = True
                self.migration = {"migrated": n, "skipped": skipped, "error": None}
                if skipped and n >= 0:
                    logger.warning("guard settings not migrated for: %s", ", ".join(sorted(skipped)))
        except Exception as e:
            error = type(e).__name__
        if error:
            self.migration = {"migrated": 0, "skipped": skipped, "error": error}
            if error != self._logged_migration_error:
                logger.warning("guard settings migration pending (will retry): %s", error)
            self._logged_migration_error = error
        else:
            self._logged_migration_error = None

    def channels(self) -> dict:
        """The notification channels in use, id -> {"id", "kind", "config"}. Read by the rule action runner."""
        return self._channels

    def _load_channels(self, conn: Any) -> None:
        from context_compiler.rule_actions import CHANNEL_SCOPES_SQL, CHANNELS_SQL, channels_from_rows
        rows = _step(conn, lambda: _soft(conn, CHANNELS_SQL))

        def scopes() -> list:
            try:
                return _soft(conn, CHANNEL_SCOPES_SQL)
            except Exception:  # a database that predates the scope columns: every channel is an org channel
                conn.rollback()
                return []
        self._channels = {**self._config_channels, **channels_from_rows(rows, _step(conn, scopes))}

    def _load_controls_and_rules(self, conn: Any) -> None:
        """Stops (always first), settings and rules in one snapshot. Rules exist -> they carry the built-ins and
        settings are not used; none -> the settings alone (as before rules existed). A rule that fails validation is
        dropped on its own and reported in `rules_error` (once in the log per distinct text)."""
        controls = load_controls(conn)
        self.guard.apply_snapshot(stops=controls["stops"])  # a failing rules read never loses a stop request
        problems = list(self._config_problems)
        db_rules = _step(conn, lambda: load_rules(conn, problems))
        rules = merge_rules(self.config_rules, db_rules)
        text = apply_rules(self.guard, {} if rules else controls["settings"], rules, problems)
        from context_compiler import rule_history
        try:
            rule_history.record(conn, self.guard.rules(), self.guard._revision_key)
            state = rule_history.capture_status(self.guard._revision_key)
            self.rule_history_status = "recorded" if state == "enabled" else state
        except Exception:
            self.rule_history_status = "unavailable"
            raise
        self.rules_error = text
        if text and text != self._logged_rules_error:
            logger.warning("guard rules problem: %s", text)
        self._logged_rules_error = text

    def stale(self) -> bool:
        """`cc_scale`'s fail-open freshness gate over the settings, rules and stops: True when the guard decides on a
        snapshot not confirmed fresh (a reload is pending after a move, or the last one failed past the grace)."""
        loaded = self.loaded_at
        age = None if loaded is None else max(0.0, time.time() - loaded)
        hub = self._hub
        healthy = bool(hub.healthy()) if hub is not None else False
        pending = self._wake.is_set()
        check = "failed" if self.last_error else ("none" if pending else "match")
        action, stale = _scale.freshness(built=loaded is not None, listener_healthy=healthy,
                                         invalidated=pending, confirm_age_s=age,
                                         check=check, fail_open=True)
        return bool(stale) or action != "use"

    def status(self) -> dict:
        """For /__cc_status: failed loads, the latest failure's exception type, and when each step last loaded."""
        out = {"failures": self.failures, "last_error": self.last_error, "loaded_at": self.loaded_at,
                "spend_loaded_at": self.spend_loaded_at, "rules_error": self.rules_error,
                "migration": self.migration, "rule_history": self.rule_history_status}
        if self._hub is not None:  # C3 R3: only with the replica's snapshot hub (shared mode)
            out["stale"], out["wakes"] = self.stale(), self.wakes
        if self._bases_when is not None:  # C3 R3 SO14: only when bases are refreshed across replicas
            out["bases"] = {"refreshes": self.bases_refreshes, "errors": self.bases_errors, "at": self.bases_at}
        return out


# ── Dashboard side: the effective rule set, rule and setting writes, events over cc_rule_firings ──
# The dashboard reads and writes the tables the loader reads; it shows the rule set as the loader builds it
# (sanitize_rules / merge_rules / the settings fallback of GuardLoader._load_controls_and_rules) and decides nothing
# about a rule itself: validation, the built-in shapes and the settings <-> rules mapping are the engine's.

RULE_ROWS_SQL = "SELECT id, rule, version, builtin, updated_at, updated_by FROM cc_rules ORDER BY id"
#: Every dashboard write to cc_rules / cc_guard_settings / cc_rule_channels holds this lock (versions never collide).
WRITE_LOCK_SQL = "SELECT pg_advisory_xact_lock(4207131)"
RULE_VERSION_SQL = "SELECT version FROM cc_rules WHERE id = %s"
RULE_UPSERT_SQL = """INSERT INTO cc_rules (id, rule, version, builtin, updated_at, updated_by)
VALUES (%s, %s::jsonb, %s, %s, NOW(), %s)
ON CONFLICT (id) DO UPDATE SET rule = EXCLUDED.rule, version = EXCLUDED.version, builtin = EXCLUDED.builtin,
    updated_at = NOW(), updated_by = EXCLUDED.updated_by"""
RULE_DELETE_SQL = "DELETE FROM cc_rules WHERE id = ANY(%s)"
#: Fields the dashboard adds to a rule (or the row carries); stripped from an incoming rule before validation.
NON_RULE_FIELDS = ("version", "builtin", "updated_at", "updated_by", "source", "description", "errors", "active",
                   "level_set", "fired_7d", "would_fire_7d", "last_fired_at")
BUILTIN_PREFIX = "builtin."


class RuleWriteError(ValueError):
    """A refused dashboard rule or channel write: a fixed message, the engine's error list, an HTTP status."""

    def __init__(self, message: str, errors: Optional[list] = None, status: int = 400):
        super().__init__(message)
        self.message, self.errors, self.status = message, list(errors or []), status


def builtin_scope(rule_id: str) -> Optional[str]:
    """`session_usd` for builtin.session_usd and builtin.session_usd.block; None otherwise (also builtin.stopped)."""
    if not rule_id.startswith(BUILTIN_PREFIX):
        return None
    s = rule_id[len(BUILTIN_PREFIX):]
    s = s[:-6] if s.endswith(".block") else s
    return s if s in LIMITS else None


def strip_rule(body: Any) -> Any:
    """An incoming rule without the fields the dashboard adds (the engine's Rule rejects unknown fields)."""
    if not isinstance(body, dict):
        return body
    return {k: v for k, v in body.items() if k not in NON_RULE_FIELDS}


def rule_errors(rule: Any) -> list:
    """The engine's errors for one rule ({rule_id, field, message}); [] when it loads (built-ins: canonical)."""
    res = _core.rules_validate(json.dumps([rule]))
    return [] if res["ok"] else list(res["errors"])


def _leaf(rule: dict) -> dict:
    when = rule.get("when") or {}
    return when["all"][0] if isinstance(when.get("all"), list) and when["all"] else when


def _set_level(rule: dict, value: Optional[float]) -> None:
    _leaf(rule)["value"] = value


def level_set(rule: dict) -> Optional[bool]:
    """A built-in limit rule: whether its level is set (a null level never fires). None for other rules."""
    if builtin_scope(str(rule.get("id") or "")) is None:
        return None
    return _leaf(rule).get("value") is not None


def stored_rows(conn: Any) -> list:
    """cc_rules rows as dicts {id, rule, version, builtin, updated_at, updated_by}; a missing table reads as none."""
    out = []
    for rid, rule, version, builtin, at, by in _soft(conn, RULE_ROWS_SQL):
        if isinstance(rule, (str, bytes)):
            try:
                rule = json.loads(rule)
            except ValueError:
                rule = None
        out.append({"id": rid, "rule": rule, "version": int(version or 1), "builtin": bool(builtin),
                    "updated_at": at, "updated_by": by or ""})
    return out


def effective_rules(settings_rows: Any, config_rules: Any, rows: list) -> list:
    """The rule set as the loader builds it, one entry per rule: {"rule", "source": default|config|db, "row" (its
    cc_rules row or None), "errors", "active"}. Built-ins first (an override that does not load shows its errors over
    the default it falls back to), then user rules in merge order (one that does not load is listed inactive, with
    its errors). Built-ins come from cc_guard_settings only while no rule is stored or configured (as the loader)."""
    problems: list = []
    config = sanitize_rules(config_rules, "config", problems)
    readable = [r["rule"] for r in rows if isinstance(r["rule"], dict) and r["rule"].get("id") == r["id"]]
    db = sanitize_rules(readable, "database", problems)
    merged = merge_rules(config, db)
    settings = {} if merged else parse_settings(settings_rows)
    row_of = {r["id"]: r for r in rows}
    db_ids = {r["id"] for r in db}
    out = [{"rule": b, "source": "db" if builtin_scope(b["id"]) in settings else "default", "row": None,
            "errors": [], "active": True}
           for b in default_builtin_rules(_settings_json(settings))]
    by_id = {e["rule"]["id"]: e for e in out}
    for r in merged:
        rid = r["id"]
        src = "db" if rid in db_ids else "config"
        errs = rule_errors(r)
        row = row_of.get(rid) if src == "db" else None
        if rid in by_id:  # a built-in override: its default stays when it does not load
            by_id[rid].update(source=src, row=row, errors=errs)
            if not errs:
                by_id[rid]["rule"] = r
        else:
            out.append({"rule": r, "source": src, "row": row, "errors": errs, "active": not errs})
    return out


def migrate_before_write(conn: Any) -> None:
    """A dashboard rule write migrates cc_guard_settings first (as the proxy would on its next start): a built-in
    row written before the migration would make it skip the user's other settings."""
    if migrate_settings(conn) == TABLES_MISSING:
        raise RuleWriteError("the rule tables do not exist yet: start the proxy once", status=503)


def _withdraw(conn: Any) -> None:
    """A rule or setting write changes the guard rules embedded bundles carry: bump the auth epoch in the same
    transaction (workspace_store.withdraw_if_ready; a database without the workspace tables is left alone)."""
    from context_compiler.workspace_store import withdraw_if_ready
    withdraw_if_ready(conn)


def _preserve_rule_rows(conn: Any, ids: list) -> None:
    from context_compiler import rule_history
    key = rule_history.configured_key()
    if key is not None:
        rows = conn.execute("SELECT rule FROM cc_rules WHERE id=ANY(%s)", (ids,)).fetchall()
        rule_history.record(conn, [json.loads(r[0]) if isinstance(r[0], str) else r[0] for r in rows], key)


def _write(conn: Any, rule: dict, by: str) -> int:
    rule = _nfc(rule)
    _preserve_rule_rows(conn, [rule["id"]])
    row = conn.execute(RULE_VERSION_SQL, (rule["id"],)).fetchone()
    version = (int(row[0]) if row else 0) + 1
    from context_compiler import rule_history
    rule_history.record(conn, [{**rule, "version": version}], rule_history.configured_key())
    conn.execute(RULE_UPSERT_SQL, (rule["id"], json.dumps({**rule, "version": version}), version,
                                   rule["id"].startswith(BUILTIN_PREFIX), str(by or "dashboard")[:200]))
    return version


def _nfc(v: Any) -> Any:
    """`v` with every string and key in Unicode NFC: embedded bundles carry rule text and are signed only in NFC, so
    a rule is stored that way (one rule with decomposed text would otherwise stop every bundle from being signed)."""
    if isinstance(v, str):
        return unicodedata.normalize("NFC", v)
    if isinstance(v, list):
        return [_nfc(x) for x in v]
    if isinstance(v, dict):
        return {_nfc(k): _nfc(x) for k, x in v.items()}
    return v


def save_rule(conn: Any, rule: Any, by: str, config_rules: Any = None) -> dict:
    """Create or replace one rule (a built-in id edits that built-in, in its canonical shape). Validated alone and
    with the rest of the active set (duplicate ids, the rule cap); RuleWriteError with the engine's errors
    otherwise. The stored rule carries its new version. Returns {id, version}."""
    rule = _nfc(strip_rule(rule))
    if not isinstance(rule, dict):
        raise RuleWriteError("a rule must be a JSON object")
    rid = rule.get("id")
    if not isinstance(rid, str) or not rid.strip():
        raise RuleWriteError("invalid rule", [{"rule_id": "", "field": "id", "message": "missing rule id"}])
    if rid.startswith(BUILTIN_PREFIX) and rid not in builtin_ids():
        raise RuleWriteError("invalid rule", [{"rule_id": rid[:128], "field": "id", "message":
                                               "ids starting with 'builtin.' are reserved for the built-in rules"}])
    errs = rule_errors(rule)
    if errs:
        raise RuleWriteError("invalid rule", errs)
    migrate_before_write(conn)
    with conn.transaction():
        conn.execute(WRITE_LOCK_SQL)
        entries = effective_rules(_soft(conn, SETTINGS_SQL), config_rules, stored_rows(conn))
        others = [e["rule"] for e in entries if e["active"] and e["rule"]["id"] != rid]  # built-ins: what loads
        check = _core.rules_validate(json.dumps(others + [rule]))
        mine = [e for e in check["errors"] if e.get("rule_id") in (rid, "", None)]
        if not check["ok"] and mine:
            raise RuleWriteError("invalid rule", mine)
        version = _write(conn, rule, by)
        _withdraw(conn)
    return {"id": rid, "version": version}


def delete_rule(conn: Any, rule_id: str) -> None:
    """Delete a stored user rule. Built-ins are reset, never deleted."""
    if rule_id.startswith(BUILTIN_PREFIX):
        raise RuleWriteError("built-in rules cannot be deleted: disable or reset them")
    with conn.transaction():
        conn.execute(WRITE_LOCK_SQL)
        _preserve_rule_rows(conn, [rule_id])
        if conn.execute(RULE_DELETE_SQL, ([rule_id],)).rowcount == 0:
            raise RuleWriteError("rule not found (a rule from cc.config.json is removed there)", status=404)
        _withdraw(conn)


def _reset_builtins(conn: Any, ids: list) -> None:
    """Delete built-in overrides. A scope left without a stored rule loses its cc_guard_settings row too: with no
    rule stored at all the loader reads that table again, and a migrated value must not come back."""
    _preserve_rule_rows(conn, ids)
    conn.execute(RULE_DELETE_SQL, (ids,))
    left = {r["id"] for r in stored_rows(conn)}
    for scope in {builtin_scope(i) for i in ids} - {None}:
        if not {f"builtin.{scope}", f"builtin.{scope}.block"} & left:
            conn.execute(SETTING_RESET_SQL, (scope,))
    _withdraw(conn)


def reset_rule(conn: Any, rule_id: str) -> None:
    """A built-in back to its default (its stored override is deleted)."""
    if rule_id not in builtin_ids():
        raise RuleWriteError("only built-in rules can be reset")
    migrate_before_write(conn)
    with conn.transaction():
        conn.execute(WRITE_LOCK_SQL)
        _reset_builtins(conn, [rule_id])


def builtin_limits(entries: list) -> dict:
    """scope -> Limit of the effective built-ins (the engine's rules -> settings mapping)."""
    rules = [e["rule"] for e in entries if str(e["rule"]["id"]).startswith(BUILTIN_PREFIX)]
    return _limits_of(_core.rules_to_settings(json.dumps(rules)))


def settings_view(entries: list) -> list:
    """The old /api/guard/settings rows (settings_rows' shape) from the effective built-ins; custom = the scope has a
    stored or configured override."""
    cur = builtin_limits(entries)
    custom = {builtin_scope(e["rule"]["id"]) for e in entries if e["source"] != "default"} - {None}
    return [{"scope": s, "label": LIMITS[s][0], "unit": LIMITS[s][1], "warn": cur[s].warn, "block": cur[s].block,
             "enabled": cur[s].enabled, "custom": s in custom,
             "default": {"warn": d.warn, "block": d.block, "enabled": d.enabled}}
            for s, d in DEFAULT_SETTINGS.items()]


def set_setting(conn: Any, scope: str, limit: Limit, by: str, config_rules: Any = None) -> None:
    """The old settings write, merged into the stored built-ins: the scope's warn and block rules keep everything but
    their level and `enabled` (a rule disabled on its own, sent with no level while the scope stays on, is left as
    it is). cc_guard_settings gets the value too, as before."""
    migrate_before_write(conn)
    with conn.transaction():
        conn.execute(WRITE_LOCK_SQL)
        entries = {e["rule"]["id"]: e for e in effective_rules(_soft(conn, SETTINGS_SQL), config_rules,
                                                                 stored_rows(conn))}
        out = []
        for rid, value in ((f"builtin.{scope}", limit.warn), (f"builtin.{scope}.block", limit.block)):
            r = strip_rule(json.loads(json.dumps(entries[rid]["rule"])))
            if not (r.get("enabled", True) is False and value is None and limit.enabled):
                _set_level(r, value)
                r["enabled"] = limit.enabled
            out.append(r)
        check = _core.rules_validate(json.dumps(out))
        if not check["ok"]:
            raise RuleWriteError(rules_error_text(check["errors"]), check["errors"])
        for r in out:
            _write(conn, r, by)
        conn.execute(SETTING_UPSERT_SQL, (scope, limit.warn, limit.block, limit.enabled))
        _withdraw(conn)


def reset_setting(conn: Any, scope: str) -> None:
    """The old settings reset: both of the scope's built-in rules back to their defaults."""
    migrate_before_write(conn)
    with conn.transaction():
        conn.execute(WRITE_LOCK_SQL)
        _reset_builtins(conn, [f"builtin.{scope}", f"builtin.{scope}.block"])
        conn.execute(SETTING_RESET_SQL, (scope,))
        _withdraw(conn)


# Old guard events over cc_rule_firings: one event per acted-on warn / block / stop_session action (and per throttle
# over: warn|block) of an enforced firing; cc_guard_events rows older than the first firing keep the history, and
# budget events (kind `budget`, written by the proxy's budget step, never a firing) are always read from there.
# `%(firings_since)s` is the install's first firing (FIRST_FIRING_SQL, read on a connection outside the tenant role:
# under cc_tenant a scoped session sees only its own runs' firings, and the cutoff is install-wide; None = no firing).
_FIRING_EVENTS = """SELECT f.created_at, f.run_id, f.root_run_id, NULLIF(f.request_id, '') AS request_id,
       f.rule_id AS kind,
       CASE WHEN a->>'action' IN ('block', 'stop_session') OR a->>'outcome' = 'over: block' THEN 'block'
            ELSE 'warn' END AS action,
       COALESCE(a->>'text', a->>'message', '') AS message,
       CASE WHEN jsonb_typeof(a->'usd') = 'number' THEN (a->>'usd')::float8 ELSE 0 END AS usd,
       f.rule_version AS rule_version
FROM cc_rule_firings f
CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(f.actions) = 'array' THEN f.actions
                                             ELSE '[]'::jsonb END) a
WHERE f.mode = 'enforce' AND ((a->>'action' IN ('warn', 'block', 'stop_session') AND a->>'outcome' = 'done')
                              OR a->>'outcome' IN ('over: warn', 'over: block'))"""
_OLD_EVENTS = """SELECT created_at, run_id, root_run_id, request_id::text AS request_id, kind, action, message, usd,
       0 AS rule_version
FROM cc_guard_events
WHERE kind = 'budget' OR created_at < COALESCE(%(firings_since)s::timestamptz, 'infinity'::timestamptz)"""
FIRST_FIRING_SQL = "SELECT MIN(created_at) FROM cc_rule_firings"


def _alias(where: str, tail: str = "") -> str:
    """Both sources, `where` (on created_at / run_id / root_run_id) and `tail` applied to each."""
    return (f"(SELECT * FROM ({_FIRING_EVENTS}) x WHERE {where} {tail}) UNION ALL "
            f"(SELECT * FROM ({_OLD_EVENTS}) y WHERE {where} {tail})")


_RUN_WHERE = "(%(run)s::uuid IS NULL OR run_id = %(run)s::uuid OR root_run_id = %(run)s::uuid)"
ALIAS_EVENTS_SQL = (f"SELECT * FROM ({_alias(_RUN_WHERE, 'ORDER BY created_at DESC LIMIT %(limit)s')}) e "
                    "ORDER BY created_at DESC LIMIT %(limit)s")
ALIAS_SUMMARY_SQL = ("SELECT COUNT(*) FILTER (WHERE action = 'warn'), COUNT(*) FILTER (WHERE action = 'block') "
                     f"FROM ({_alias('created_at >= %(since)s')}) e")


def scoped_events_sql(where: str) -> tuple:
    """(ALIAS_EVENTS_SQL, EVENTS_SQL) keeping only the rows that also pass `where` (on created_at / run_id /
    root_run_id): a workspace's events (dashboard, shared mode)."""
    both = f"{_RUN_WHERE} AND {where}"
    return (f"SELECT * FROM ({_alias(both, 'ORDER BY created_at DESC LIMIT %(limit)s')}) e "
            "ORDER BY created_at DESC LIMIT %(limit)s",
            "SELECT created_at, run_id, root_run_id, request_id, kind, action, message, usd FROM cc_guard_events\n"
            f"WHERE {both}\nORDER BY created_at DESC LIMIT %(limit)s")


def scoped_summary_sql(where: str) -> tuple:
    """(ALIAS_SUMMARY_SQL, EVENTS_SUMMARY_SQL) keeping only the rows that also pass `where`."""
    both = f"created_at >= %(since)s AND {where}"
    counts = "SELECT COUNT(*) FILTER (WHERE action = 'warn'), COUNT(*) FILTER (WHERE action = 'block') "
    return counts + f"FROM ({_alias(both)}) e", counts + f"FROM cc_guard_events WHERE {both}"


#: One run's acted-on warn / block events, newest first: the very rows ALIAS_COUNTS_SQL counts (same view), plus
#: the rule's version, for the Warnings & guard drill-down.
ALIAS_RUN_ROOT_EVENTS_SQL = (f"SELECT * FROM ({_alias('root_run_id = %(root)s::uuid', 'ORDER BY created_at DESC LIMIT %(limit)s')}) e "
                             "ORDER BY created_at DESC LIMIT %(limit)s")
#: A predicted cache loss whose response still read the cache (the engine's cache_resolution, kept in the request's
#: usage_record step detail): its predicted dollars were never spent, so the group totals leave them out.
_RESOLVED_CACHE_HIT = (
    "e.kind IN ('builtin.cache_loss_usd', 'cache_loss_usd') AND EXISTS (SELECT 1 FROM cc_trace_steps s "
    "WHERE s.request_id = CASE WHEN e.request_id ~* '^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$' "
    "THEN e.request_id::uuid END AND s.component = 'usage_record' "
    "AND s.detail->'cache_resolution'->>'resolution' = 'cache_hit')")
#: The same rows grouped by rule, version and action with full counts and the dollars recorded (a predicted cache
#: loss that the response showed did not happen counts, but adds no dollars).
#: Rules whose usd is the running total at the moment they fired (session and day spend): the group's figure is the
#: highest value reached, because adding the same growing total up once per firing counts the same dollars again.
LEVEL_KINDS = ("session_usd", "builtin.session_usd", "day_usd", "builtin.day_usd")
_LEVEL_IN = "(" + ", ".join(f"'{k}'" for k in LEVEL_KINDS) + ")"
ALIAS_RUN_ROOT_GROUPS_SQL = ("SELECT kind, rule_version, action, COUNT(*), "
                             f"COALESCE(CASE WHEN kind IN {_LEVEL_IN} THEN MAX(usd) "
                             f"ELSE SUM(usd) FILTER (WHERE NOT ({_RESOLVED_CACHE_HIT})) END, 0) "
                             f"FROM ({_alias('root_run_id = %(root)s::uuid')}) e GROUP BY kind, rule_version, action")
ALIAS_COUNTS_SQL = ("SELECT root_run_id, COUNT(*) FILTER (WHERE action = 'warn'), "
                    "COUNT(*) FILTER (WHERE action = 'block') "
                    f"FROM ({_alias('root_run_id = ANY(%(ids)s::uuid[])')}) e GROUP BY root_run_id")
#: One run's acted-on warn / block events grouped by (run, request, action): the very rows ALIAS_COUNTS_SQL counts, so the
#: counts add up to its headline. Used by the run timeline signals to place the firings on turns.
ALIAS_RUN_ROOT_BY_REQUEST_SQL = ("SELECT run_id, request_id, action, COUNT(*) "
                                 f"FROM ({_alias('root_run_id = %(root)s::uuid')}) e GROUP BY run_id, request_id, action "
                                 "LIMIT %(cap)s")
#: The same without cc_rule_firings (a database from before the rule engine): the old events alone.
EVENTS_RUN_ROOT_BY_REQUEST_SQL = ("SELECT run_id, request_id::text, action, COUNT(*) FROM cc_guard_events "
                                  "WHERE root_run_id = %(root)s::uuid GROUP BY run_id, request_id, action LIMIT %(cap)s")


def event_kind(rule_id: str) -> str:
    """An old event's kind from a firing's rule id: the built-in's kind (stopped for builtin.stopped), else the id."""
    if rule_id == "builtin.stopped":
        return "stopped"
    return builtin_scope(rule_id) or rule_id
