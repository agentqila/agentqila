"""A workspace's telemetry schema profile: store and audit (docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md).

Thin wrapper: every rule (validation, resolution, actions, previews) is Rust (`cc_telemetry::rules`, bound as
`_core.telemetry_rules_*` and `TelemetryGuard.set_profile` / `filter_for`). This module reads and writes the JSONB
settings row and appends the audit row; it never decides what a rule means.

The profile lives in `cc_workspace_settings.settings["telemetry_schema"]` (other keys of the row are kept). It holds
the recipients' PUBLIC keys only; a private key is not a profile field (the Rust model refuses unknown fields), and
the audit holds digests, never the profile. The caller owns the transaction (as `stuck_alerts.save_override`).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import json
from typing import Any, Callable, Mapping, Optional

from context_compiler import _core
from context_compiler.telemetry_catalog import FACTS_JSON

logger = logging.getLogger(__name__)

SETTINGS_KEY = "telemetry_schema"
AUDIT_KIND = "telemetry_schema"
#: Digest recorded as `before_digest` when a workspace had no profile.
NO_PROFILE_DIGEST = "0" * 64


def digest(profile: Optional[dict]) -> str:
    """SHA-256 of the canonical JSON of a profile (`NO_PROFILE_DIGEST` for none)."""
    if profile is None:
        return NO_PROFILE_DIGEST
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def validate(profile: Any) -> list:
    """`[{field, code}]` from the Rust validator (empty when valid)."""
    if not isinstance(profile, dict):
        return [{"field": None, "code": "invalid_profile"}]
    return json.loads(_core.telemetry_rules_validate(json.dumps(profile), FACTS_JSON))


def options() -> dict:
    """The UI option lists, from Rust."""
    return json.loads(_core.telemetry_rules_options(FACTS_JSON))


def preset(name: str) -> Optional[dict]:
    """A built-in preset's profile (expanded by Rust), or None for an unknown name."""
    out = _core.telemetry_rules_preset(str(name), FACTS_JSON)
    return json.loads(out) if out else None


def preview(profile: dict, sample: dict) -> dict:
    """What a synthetic record would export under `profile` (the same guard as the live path)."""
    return json.loads(_core.telemetry_rules_preview(json.dumps(profile), json.dumps(sample), FACTS_JSON))


def pseudonyms_change(before: Optional[dict], after: dict) -> bool:
    """True when `after` pseudonymizes a field (any scope) that `before` did not pseudonymize the same way (same epoch):
    the pseudonyms of those fields already exported will not match the new ones. It reports additions and changes of
    pseudonymize rules and ignores removals. Reads the stored rules only; what a rule means is Rust's."""
    def pseudo(p: Optional[dict]) -> dict:
        out = {}
        p = p or {}
        scopes = [("", p.get("fields"))] + [(f"c:{c}:", r) for c, r in (p.get("clients") or {}).items()] \
            + [(f"u:{u}:", r) for u, r in (p.get("users") or {}).items()]
        for scope, rules in scopes:
            for k, r in (rules or {}).items():
                if isinstance(r, dict) and r.get("action") == "pseudonymize":
                    out[scope + k] = (r.get("params") or {}).get("epoch") or "none"
        return out
    old, new = pseudo(before), pseudo(after)
    return any(old.get(k) != v for k, v in new.items())


def load(conn, workspace: str) -> Optional[dict]:
    """The stored profile of `workspace`, or None."""
    row = conn.execute("SELECT settings -> %s FROM cc_workspace_settings WHERE workspace_id = %s",
                       (SETTINGS_KEY, workspace)).fetchone()
    p = row[0] if row else None
    if isinstance(p, str):
        p = json.loads(p)
    return p if isinstance(p, dict) else None


def load_state(conn, workspace: str):
    """`(state, profile)` of the stored profile: `("absent", None)` (no row, or no `telemetry_schema` key), `("ok", dict)`
    or `("malformed", None)` (present but not a JSON object, including a string that is not valid JSON for one).
    `load` folds the last two into None; callers that must fail closed on a damaged profile use this."""
    row = conn.execute("SELECT jsonb_exists(settings, %s), settings -> %s FROM cc_workspace_settings "
                       "WHERE workspace_id = %s", (SETTINGS_KEY, SETTINGS_KEY, workspace)).fetchone()
    if not row or not row[0]:
        return "absent", None
    p = row[1]
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            return "malformed", None
    return ("ok", p) if isinstance(p, dict) else ("malformed", None)


def save(conn, workspace: str, profile: dict, actor: str) -> list:
    """Validates `profile` (Rust) and stores it under `telemetry_schema`, appending one audit row when it changed.
    Returns the error strings (`"<field>: <code>"`) and writes nothing when invalid; `[]` when stored."""
    errs = validate(profile)
    if errs:
        return [f"{e.get('field') or 'profile'}: {e['code']}" for e in errs]
    # One writer per workspace until the caller's transaction ends: concurrent saves chain their audit digests.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("cc_telemetry_schema:" + workspace,))
    before = load(conn, workspace)
    b, a = digest(before), digest(profile)
    if a == b:
        return []
    conn.execute("""INSERT INTO cc_workspace_settings (workspace_id, settings, updated_at, updated_by)
                    VALUES (%s, jsonb_build_object(%s::text, %s::jsonb), NOW(), %s)
                    ON CONFLICT (workspace_id) DO UPDATE
                    SET settings = cc_workspace_settings.settings || jsonb_build_object(%s::text, %s::jsonb),
                        updated_at = NOW(), updated_by = EXCLUDED.updated_by""",
                 (workspace, SETTINGS_KEY, json.dumps(profile), actor[:255], SETTINGS_KEY, json.dumps(profile)))
    mode = profile.get("mode") if isinstance(profile, dict) else None  # what the migration job reads back
    conn.execute("""INSERT INTO cc_privacy_audit (workspace_id, actor, kind, before_digest, after_digest, mode_after)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                 (workspace, actor[:255], AUDIT_KIND, b, a, mode if isinstance(mode, str) and mode else "standard"))
    return []


#: The most rules one self-service request may carry.
MAX_SELF_RULES = 64

#: Dashboard subs that are not a person (no proxy token of theirs exists, so no request is ever attributed to them).
SYNTHETIC_SUBS = frozenset({"local", "api-key", "push-token"})
NOT_ATTRIBUTABLE = ("Self-service applies to requests made with your own proxy token; this installation does not "
                    "attribute requests to a person")


def attribution_refusal(sub: str, shared: bool, facts: Optional[dict] = None) -> Optional[str]:
    """None when requests can be attributed to `sub` (so a self-service rule can apply), else the plain-language reason.
    Single-user (non-shared) installs carry no principal on proxy traffic; synthetic dashboard subs and shared-mode subs
    that are not an active user principal are never matched either. `facts` = workspace_store.principal_facts(sub)."""
    if not shared or not sub or sub in SYNTHETIC_SUBS:
        return NOT_ATTRIBUTABLE
    if not facts or facts.get("status") != "active" or facts.get("kind") != "user":
        return NOT_ATTRIBUTABLE
    return None


def with_user_rules(profile: dict, principal: str, rules: dict) -> dict:
    """A copy of `profile` in which ONLY `users[principal]` is replaced by `rules` (an empty map removes it). Every
    other key (workspace fields, clients, other users, extra attributes, recipients, mode, ...) is the original object
    content; the function proves it before returning."""
    new = json.loads(json.dumps(profile))
    users = dict(new.get("users") or {})
    if rules:
        users[principal] = rules
    else:
        users.pop(principal, None)
    new["users"] = users
    keep = lambda p: {k: v for k, v in p.items() if k != "users"}  # noqa: E731
    others = lambda p: {u: r for u, r in (p.get("users") or {}).items() if u != principal}  # noqa: E731
    if keep(new) != keep(profile) or others(new) != others(profile):
        raise AssertionError("a self-service change touched more than the caller's own rules")
    return new


def stricter_actions(field: dict, rule: Optional[dict]) -> list:
    """The actions a person may choose for `field` given the workspace `rule` (None = the class default): the
    Rust-allowed actions (strictest first) from the strictest down to and including the workspace's own action. Params
    of an equal action are checked by Rust on save."""
    allowed = list(field.get("allowed") or [])
    cur = (rule or {}).get("action") or field.get("default")
    return allowed[: allowed.index(cur) + 1] if cur in allowed else allowed[:1]


def self_view(options: dict, profile: dict) -> list:
    """Per field: the workspace rule in force and the actions a person may choose (stricter or equal)."""
    out = []
    for f in options.get("fields", []):
        w = (profile.get("fields") or {}).get(f["key"])
        out.append({"key": f["key"], "signal": f["signal"], "name": f["name"], "class": f["class"], "kind": f["kind"],
                    "level": f.get("level"), "default": f["default"], "workspace_rule": {"action": (w or {}).get("action") or f["default"], "params": (w or {}).get("params") or {}},
                    "source": "workspace" if w else "default", "allowed": stricter_actions(f, w)})
    return out


def check_self_rules(options: dict, profile: dict, rules: Any) -> list:
    """`[{field, code}]` for a self-service rule map the route refuses before Rust sees it (shape, count, unknown
    field, an action outside the stricter-or-equal list)."""
    if not isinstance(rules, dict) or len(rules) > MAX_SELF_RULES:
        return [{"field": None, "code": "invalid_rules"}]
    fields = {f["key"]: f for f in options.get("fields", [])}
    errs = []
    for key, r in rules.items():
        f = fields.get(key)
        if f is None:
            errs.append({"field": key, "code": "unknown_field"})
        elif not isinstance(r, dict) or set(r) - {"action", "params"} or not isinstance(r.get("params", {}), dict):
            errs.append({"field": key, "code": "invalid_rule"})
        elif r.get("action") not in stricter_actions(f, (profile.get("fields") or {}).get(key)):
            errs.append({"field": key, "code": "loosens"})
    return errs


def update_user_rules(conn, workspace: str, principal: str, rules: dict, actor: str):
    """Under the workspace's advisory lock: load the profile (the Standard preset when none is stored), replace only
    `users[principal]`, validate and save. Returns (errors, before, after); nothing is written on errors. The caller
    owns the transaction (the lock lasts until it ends, so two people saving at once do not lose each other's rules)."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("cc_telemetry_schema:" + workspace,))
    before = load(conn, workspace)
    base = before if before is not None else preset("standard")
    errs = check_self_rules(options(), base, rules)
    if errs:
        return errs, before, None
    after = with_user_rules(base, principal, rules)
    errs = validate(after)  # the full Rust validation (loosening, content and floor-forbidden fields)
    if errs:
        return errs, before, None
    save(conn, workspace, after, actor)
    return [], before, after


_SYNTH = {"pseudonym": "00000000-0000-4000-8000-000000000001", "slug": "sample-value", "int": 42, "float": 1.5,
          "bool": True, "version": "1.2.3", "model_name": "sample-model", "identifier": "sample-id"}


def synthetic_sample(opts: dict, signal: str) -> dict:
    """A made-up record of one signal (a plain sample value per field kind that has one). Never real data."""
    attrs = {}
    for f in opts.get("fields", []):
        if f["signal"] == signal and f["kind"] in _SYNTH:
            attrs[f["name"]] = "claude_code" if f["name"] == "cc.client" else _SYNTH[f["kind"]]
    return {"signal": signal, "attrs": attrs}


def load_all(conn) -> dict:
    """Every stored profile, `{workspace_id: profile}` (what the exporter's refresh reads)."""
    out = {}
    for ws, p in conn.execute("SELECT workspace_id, settings -> %s FROM cc_workspace_settings WHERE settings ? %s",
                              (SETTINGS_KEY, SETTINGS_KEY)).fetchall():
        if isinstance(p, str):
            try:
                q = json.loads(p)
                p = q if isinstance(q, dict) else p
            except ValueError:
                pass
        out[str(ws)] = p  # any stored value: a malformed one must reach the sync (strict), never read as absent
    return out


def installation_floor(level: str, enabled: bool = True, env: Optional[Mapping[str, str]] = None) -> dict:
    """The installation floor handed to Rust with a profile: the export level, whether this host is a works-council
    host (CC_WORKFORCE_PROFILE) and whether OTel export is disabled. Rust resolves every rule against it, so a stored
    profile can never loosen it."""
    from context_compiler import workforce_privacy as wp
    e = os.environ if env is None else env
    works_council = (e.get(wp.PROFILE_ENV) or "").strip().lower() == wp.PROFILE
    disabled = (not enabled) or (e.get("OTEL_SDK_DISABLED") or "").strip().lower() == "true"
    return {"level": level, "works_council": works_council, "disabled": disabled}


class ProfileSync:
    """Keeps a guard's installed profiles current without a restart. `source()` returns `{workspace: profile}` (it may
    raise); `refresh()` reads it at most every `interval_s` seconds and installs a profile through the Rust
    `set_profile` under the real floor when its digest changed.

    Fail closed: a workspace whose stored row cannot be installed (invalid for Rust, a panic) gets the built-in Strict
    preset until a good load replaces it. A FAILED read changes nothing (profiles installed stay, a workspace missing
    from it is untouched); only a SUCCESSFUL read that lacks a workspace removes its profile (`clear_profile`).
    If the database cannot be read before any profile was ever loaded, nothing is installed (today's baseline) and
    `status()` says so. No source: nothing happens (today's behaviour)."""

    STRICT = "strict-fallback"

    def __init__(self, guard: Any, source: Optional[Callable[[], dict]], floor: dict, interval_s: float = 15.0,
                 clock: Callable[[], float] = time.monotonic):
        self.guard, self.source, self.floor, self.interval_s, self._clock = guard, source, floor, interval_s, clock
        self._due = 0.0
        self._digests: dict = {}   # workspace -> digest of the stored profile installed, or STRICT
        self._seen: dict = {}      # workspace -> digest of the stored profile that failed to install (not retried)
        self._lock = threading.Lock()
        self.failures = 0
        self.last_error: Optional[str] = None

    def status(self) -> dict:
        """Counts and digests only: `profiles_loaded`, `profiles` (workspace -> installed digest or
        "strict-fallback"), `profile_failures`, `profile_last_error` (an error type name, never a value)."""
        return {"profiles_loaded": sum(1 for d in self._digests.values() if d != self.STRICT),
                "profiles": dict(self._digests), "profile_failures": self.failures,
                "profile_last_error": self.last_error}

    def _fail(self, kind: str) -> None:
        self.failures += 1
        self.last_error = kind

    def _install_strict(self, ws: str) -> bool:
        try:
            strict = _core.telemetry_rules_preset("strict", FACTS_JSON)
            errs = json.loads(self.guard.set_profile(ws, strict, json.dumps(self.floor))) if strict else ["no_preset"]
        except Exception:
            errs = ["panic"]
        if errs:
            self._fail("strict_failed")
            self._digests.pop(ws, None)  # not claimed: what is installed is whatever was there before
            logger.warning("telemetry schema strict fallback not installed")
            return False
        self._digests[ws] = self.STRICT
        return True

    def refresh(self, force: bool = False) -> bool:
        """True when a profile was installed, changed or removed by this call. Never raises."""
        if self.source is None:
            return False
        now = self._clock()
        if not force and now < self._due:
            return False
        if not self._lock.acquire(blocking=False):  # another thread is reading: this one carries on
            return False
        try:
            self._due = now + self.interval_s  # a failure backs off one interval too
            try:
                profiles = self.source()
                profiles = {} if profiles is None else dict(profiles)
            except Exception as e:
                self._fail(type(e).__name__)
                logger.warning("telemetry schema not refreshed (kept the previous): %s", type(e).__name__)
                return False
            changed, clean = False, True
            for ws in [w for w in self._digests if w not in profiles]:  # a successful read without the row
                try:
                    self.guard.clear_profile(ws)
                except Exception:
                    self._fail("clear_failed")
                    clean = False
                    continue
                del self._digests[ws]
                self._seen.pop(ws, None)
                changed = True
            for ws, p in profiles.items():
                # a stored row that is not an object (null, list, string, number) is malformed: strict, never absent
                d = digest(p) if isinstance(p, dict) else digest({"__malformed__": json.dumps(p, default=str)})
                if self._digests.get(ws) == d or (self._seen.get(ws) == d and self._digests.get(ws) == self.STRICT):
                    continue
                try:
                    errs = (json.loads(self.guard.set_profile(ws, json.dumps(p), json.dumps(self.floor)))
                            if isinstance(p, dict) else ["invalid_profile"])
                except Exception:
                    errs = ["panic"]
                if errs:
                    self._fail("InvalidProfile")
                    clean = False
                    logger.warning("telemetry schema of a workspace not installed (strict preset applied)")
                    self._seen[ws] = d
                    self._install_strict(ws)
                    changed = True
                    continue
                self._digests[ws] = d
                self._seen.pop(ws, None)
                changed = True
            if clean:
                self.last_error = None
            return changed
        finally:
            self._lock.release()
