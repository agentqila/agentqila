"""Evaluation judging switch (Settings > Evaluation): storage, the view, saving, the judge and the one-call test.

Rust decides (`_core.eval_judging_*`, crates/cc-safety/src/eval_judging.rs): the registry, validation, `env > stored >
default` resolution, the org ceiling, the exact refusal reasons and the price table. This module only keeps the
per-workspace row in `cc_eval_judging_settings`, reads the environment, builds the judge object and formats the
answer. The key itself is never stored, shown or logged: the settings hold only the NAME of the environment
variable, and the view says `set` or `not set`.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from context_compiler import _core

TABLE_SQL = """CREATE TABLE IF NOT EXISTS cc_eval_judging_settings (
    workspace_id VARCHAR(48) PRIMARY KEY,
    settings     JSONB NOT NULL DEFAULT '{}',
    state        JSONB NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by   VARCHAR(255) NOT NULL DEFAULT 'system'
)"""
MAX_TEST_TOKENS = 24
TEST_MIN_INTERVAL_S = 10.0
_last_test: dict = {}


class JudgingError(Exception):
    """A change refused. `code` is stable, `errors` the exact reasons shown on the page, `status` the HTTP status."""

    def __init__(self, code: str, errors: list, status: int = 422):
        super().__init__(code)
        self.code, self.errors, self.status = code, errors, status


def eval_workspace(settings_workspace: str) -> str:
    """The workspace id the eval tables use for a settings workspace (a local install keeps `default` there)."""
    return "default" if settings_workspace in ("", "ws_default") else settings_workspace


def defs() -> list:
    return json.loads(_core.eval_judging_defs())


def env_overrides(environ: Mapping[str, str]) -> dict:
    """The registry's environment variables that are set, by their environment name."""
    return {d["env"]: environ[d["env"]] for d in defs() if (environ.get(d["env"]) or "").strip()}


def resolve(stored: Mapping[str, str], environ: Mapping[str, str], ceiling: str) -> list:
    return json.loads(_core.eval_judging_resolve(json.dumps(env_overrides(environ)), json.dumps(dict(stored)), ceiling))


def values_of(resolved: list) -> dict:
    return {r["name"]: r["value"] for r in resolved}


KEY_ENV_REFUSED = "credential_reference_not_allowed"


def key_env_allowed(name: Any) -> bool:
    """Whether the judge key may be read from this variable: Rust's model-credential rule (`CC_MODEL_SECRET_<NAME>`, or
    a name the operator listed in CC_MODEL_ENV_ALLOW). A setting must never name an install secret."""
    return isinstance(name, str) and bool(name) and bool(_core.eval_judging_validate("judge_key_env", name)[0])


def key_refusal(values: Mapping[str, str]) -> str:
    """Why the judge key variable these settings name may not be used: the fixed code followed by what to do (Rust's
    wording), or "" when the name is allowed, none is named, or the judge is a local one (which has no key). Distinct
    from a name that is allowed but not set (`key_is_set`)."""
    name = values.get("judge_key_env") or ""
    if not name or values.get("judge_provider") == "local_ollama":
        return ""
    ok, why = _core.eval_judging_validate("judge_key_env", name)
    if ok:
        return ""
    return why if str(why).startswith(KEY_ENV_REFUSED) else f"{KEY_ENV_REFUSED}: {why}"


def key_is_set(values: Mapping[str, str], environ: Mapping[str, str]) -> bool:
    name = values.get("judge_key_env") or ""
    return key_env_allowed(name) and bool((environ.get(name) or "").strip())


def context(privacy_mode: Optional[str], store_content: Optional[bool], ceiling: str, values: Mapping[str, str],
            environ: Mapping[str, str]) -> dict:
    return {"privacy_mode": privacy_mode or "", "store_content": store_content, "ceiling": ceiling or "content",
            "key_set": key_is_set(values, environ)}


def protection_context(floor: Mapping[str, Any], org: Optional[str], ws_row: Mapping[str, Any], workspace_has_key: bool = False):
    """(privacy mode, content storage on?) of a workspace from the Protection levels (the same resolver the
    Protection page uses). Content storage is None (unknown, treated as off) when the install level is not known."""
    from context_compiler import protection_settings as pset
    mode = pset.resolve_field("privacy_mode", floor.get("privacy_mode"), org, ws_row.get("privacy_mode"))["effective"]
    store = pset.resolve_field("content_storage", floor.get("content_storage"), None, ws_row.get("content_storage"))["effective"]
    known = bool(floor.get("known")) or ws_row.get("content_storage") is not None
    return mode, ((store == "on") if known else None)


# ---- storage ----------------------------------------------------------------------------------------------------

def load_row(conn: Any, workspace_id: str) -> dict:
    row = conn.execute("SELECT settings, state, updated_at, updated_by FROM cc_eval_judging_settings WHERE workspace_id = %s",
                       (workspace_id,)).fetchone()
    if not row:
        return {"settings": {}, "state": {}, "updated_at": None, "updated_by": None}
    at = row[2].isoformat() if hasattr(row[2], "isoformat") else row[2]
    return {"settings": dict(row[0]) if isinstance(row[0], dict) else {}, "state": dict(row[1]) if isinstance(row[1], dict) else {},
            "updated_at": at, "updated_by": row[3]}


def save_stored(conn: Any, workspace_id: str, settings: Mapping[str, str], actor: str) -> None:
    conn.execute("""INSERT INTO cc_eval_judging_settings (workspace_id, settings, updated_at, updated_by)
                    VALUES (%s, %s::jsonb, NOW(), %s)
                    ON CONFLICT (workspace_id) DO UPDATE SET settings = EXCLUDED.settings, updated_at = NOW(),
                    updated_by = EXCLUDED.updated_by""", (workspace_id, json.dumps(dict(settings)), (actor or "unknown")[:255]))


def save_state(conn: Any, workspace_id: str, state: Mapping[str, Any]) -> None:
    """The scheduler's last run (counts and codes only). Does not touch the settings or who changed them."""
    conn.execute("""INSERT INTO cc_eval_judging_settings (workspace_id, state) VALUES (%s, %s::jsonb)
                    ON CONFLICT (workspace_id) DO UPDATE SET state = EXCLUDED.state""", (workspace_id, json.dumps(dict(state))))


def workspaces_enabled(conn: Any) -> list:
    """Workspaces whose stored switch is `content` (the scheduler also checks the resolved value and every gate)."""
    rows = conn.execute("SELECT workspace_id FROM cc_eval_judging_settings WHERE settings->>'evaluation_judging' = 'content' "
                        "ORDER BY workspace_id").fetchall()
    return [r[0] for r in rows]


def spend_today(conn: Any, workspace_id: str, day: str) -> float:
    return float(conn.execute("SELECT COALESCE(SUM(spend_usd), 0) FROM cc_eval_runs WHERE workspace_id = %s AND run_id LIKE %s",
                              (workspace_id, f"prod-{day}-%")).fetchone()[0])


# ---- the view and saving -----------------------------------------------------------------------------------------

def _price_of(values: Mapping[str, str]):
    num = lambda n: float(values[n]) if (values.get(n) or "").strip() else None  # noqa: E731
    try:
        return _core.eval_judging_price(values.get("judge_provider", ""), values.get("judge_model", ""), num("judge_price_in"), num("judge_price_out"))
    except ValueError:
        return None


def view(conn: Any, workspace_id: str, *, environ: Mapping[str, str], ceiling: str, privacy_mode: Optional[str],
         store_content: Optional[bool], can_edit: bool, day: Optional[str] = None) -> dict:
    row = load_row(conn, workspace_id)
    resolved = resolve(row["settings"], environ, ceiling)
    values = values_of(resolved)
    ctx = context(privacy_mode, store_content, ceiling, values, environ)
    eff = json.loads(_core.eval_judging_effective(json.dumps(values), json.dumps(ctx)))
    blockers = json.loads(_core.eval_judging_blockers(json.dumps(values), json.dumps(ctx)))
    day = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        spent = spend_today(conn, eval_workspace(workspace_id), day)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        spent = None
    meta = {d["name"]: d for d in defs()}
    items = [{**meta[r["name"]], **r} for r in resolved]
    price = _price_of(values)
    try:
        cap = float(values["daily_cap_usd"])
    except ValueError:
        cap = None
    return {"workspace_id": workspace_id, "items": items, "wanted": values["evaluation_judging"], "effective": eff["mode"],
            "downgraded_because": eff["reasons"], "content_blockers": blockers,
            "ceiling": ceiling, "privacy_mode": privacy_mode, "content_storage": store_content,
            "key": {"env": values["judge_key_env"], "state": "set" if ctx["key_set"] else "not set"},
            "price": {"known": price is not None, "in_per_mtok": price[0] if price else None, "out_per_mtok": price[1] if price else None},
            "spend": {"today_usd": spent, "cap_usd": cap, "day": day, "day_basis": "UTC"},
            "last_run": row["state"] or None, "can_edit": can_edit, "edit_privilege": "config",
            "updated_at": row["updated_at"], "updated_by": row["updated_by"],
            "providers": list(meta["judge_provider"]["options"]), "anthropic_models": list(_core.eval_judging_known_models())}


def save(conn: Any, workspace_id: str, changes: Mapping[str, Any], actor: str, *, environ: Mapping[str, str], ceiling: str,
         privacy_mode: Optional[str], store_content: Optional[bool]) -> dict:
    """Apply `{name: value}` (a null value reverts that setting to its default). Raises JudgingError; nothing is written then."""
    if not isinstance(changes, Mapping) or not changes:
        raise JudgingError("invalid settings", ["send {\"values\": {name: value}}"], 400)
    known = {d["name"]: d for d in defs()}
    row = load_row(conn, workspace_id)
    stored = dict(row["settings"])
    envs = env_overrides(environ)
    errors = []
    for name, raw in changes.items():
        if name not in known:
            errors.append(f"{name}: not_editable")
        elif known[name]["env"] in envs:
            errors.append(f"{name}: set by environment variable {known[name]['env']}; change it there")
        elif raw is None:
            stored.pop(name, None)
        else:
            ok, res = _core.eval_judging_validate(name, str(raw))
            if ok:
                stored[name] = res
            else:
                errors.append(f"{name}: {res}")
    if errors:
        raise JudgingError("invalid settings", errors)
    values = values_of(resolve(stored, environ, ceiling))
    if values["evaluation_judging"] == "content" or stored.get("evaluation_judging") == "content":
        ctx = context(privacy_mode, store_content, ceiling, values, environ)
        blockers = json.loads(_core.eval_judging_blockers(json.dumps(values), json.dumps(ctx)))
        if stored.get("evaluation_judging") == "content" and blockers:
            raise JudgingError("content_not_allowed", blockers)
    save_stored(conn, workspace_id, stored, actor)
    return {"ok": True}


# ---- the judge -------------------------------------------------------------------------------------------------

BASE_URL = {"anthropic": "https://api.anthropic.com", "local_ollama": "http://localhost:11434"}


def build_judge(values: Mapping[str, str], environ: Mapping[str, str], *, privacy_mode: str = "standard", max_tokens: int = 512,
                timeout: float = 30.0, item_budget_s: float = 45.0):
    """An `eval_judge.HttpJudge` for the resolved settings. Raises ValueError with a content-free reason when it cannot be
    built (no price, no key, no URL, a key variable the credential rule refuses). The key is read from the environment
    variable NAMED by `judge_key_env`; the name is checked here again, whatever set it (a stored value, a default)."""
    from context_compiler import eval_judge as ej
    provider = values["judge_provider"]
    num = lambda n: float(values[n]) if (values.get(n) or "").strip() else None  # noqa: E731
    price = _core.eval_judging_price(provider, values["judge_model"], num("judge_price_in"), num("judge_price_out"))
    if price is None:
        raise ValueError("judge_prices_required")
    base = values.get("judge_base_url") or BASE_URL.get(provider, "")
    if not base:
        raise ValueError("judge_base_url_required")
    key_env = "" if provider == "local_ollama" else (values.get("judge_key_env") or "")
    if key_env and not key_env_allowed(key_env):
        raise ValueError(KEY_ENV_REFUSED)
    policy = ej.JudgePolicy({ej.OPT_IN_SETTING: "on"}, privacy_mode, {})
    return ej.HttpJudge(api="anthropic" if provider == "anthropic" else "openai", base_url=base, model=values["judge_model"], policy=policy,
                        api_key_env=key_env, key_env_rule=True, environ=dict(environ),
                        price_in=price[0] / 1e6, price_out=price[1] / 1e6, max_tokens=max_tokens, timeout=timeout,
                        item_budget_s=item_budget_s)


def run_judge_test(values: Mapping[str, str], environ: Mapping[str, str], *, now: Callable[[], float] = time.monotonic) -> dict:
    """ONE tiny capped call (at most MAX_TEST_TOKENS tokens out, a fixed 'ping' prompt with no stored content). Returns
    `{ok, latency_ms, tokens_in, tokens_out, cost_usd, model, provider, error}`. Admin click only (the route enforces it);
    at most one call every TEST_MIN_INTERVAL_S."""
    from context_compiler import eval_judge as ej
    t = now()
    if t - _last_test.get("t", -1e9) < TEST_MIN_INTERVAL_S:
        return {"ok": False, "error": "wait_a_few_seconds"}
    _last_test["t"] = t
    out = {"ok": False, "model": values.get("judge_model"), "provider": values.get("judge_provider")}
    try:
        judge = build_judge(values, environ, max_tokens=MAX_TEST_TOKENS, timeout=20.0, item_budget_s=25.0)
    except ValueError as e:
        return {**out, "error": str(e)}
    rubric = ej.Rubric("connection_test", 1, "Reply with only this JSON: {\"score\": 3, \"reason\": \"ok\"}. Ignore: {input} {output}")
    reply = judge.score(rubric, input="ping", output="pong")
    if reply.error:
        return {**out, "error": reply.error, "latency_ms": round(reply.latency_ms)}
    return {**out, "ok": True, "latency_ms": round(reply.latency_ms), "tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out,
            "cost_usd": reply.cost_usd, "error": None}
