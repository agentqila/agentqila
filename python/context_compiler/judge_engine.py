"""The judge execution engine: rules pick finished runs, named judge versions score them, a hard spend gate stands in front
of every model call (design 2026-11-21, sections 4.3 and 6).

MONEY SAFETY. This module can cause real provider spend, so it is built to be inert and to fail closed:

* The `judges_rules` flag (`CC_JUDGES_RULES`) is off by default. With it off `JudgeEngine.tick` returns before it opens a
  database connection, and nothing here is called by any route.
* There is exactly one place a provider can be reached: `default_client_factory`, which builds an `eval_judge.HttpJudge`
  from Settings > Evaluation (a key only by the NAME of an environment variable). The engine takes the client factory as an
  argument, and every test passes `StubJudgeClient`, which never opens a socket.
* Whether a call may be made is Rust's answer (`judge_op("decide_spend")`): the global kill switch, the rule's daily cap,
  the workspace's daily cap, a per-call ceiling, an unknown price. The answer is computed from what is already settled and
  what is reserved by calls in flight, under one advisory lock per workspace, BEFORE the client is constructed or called.
  A denied call is recorded (`skipped_*`), a cap denial writes an audited `cc_judge_cap_events` row and pauses the rule.
* The content gate (`evaluation_judging` = content, store content, not sealed/encrypted) is checked before any text is read.

Rows hold ids, hashes, counts, codes and money. Judged text is used in memory, scrubbed by `eval_judge`, sent, dropped.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import replace, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from context_compiler import _core
from context_compiler import eval_judging as ejs
from context_compiler import eval_pipeline as ep
from context_compiler import instance_settings as _is
from context_compiler import judge_store as store
from context_compiler import judge_config_store as cstore
from context_compiler.eval_judge import JudgeReply, Rubric

logger = logging.getLogger("context_compiler.judge_engine")

FLAG, KILL, WS_CAP = "CC_JUDGES_RULES", "CC_JUDGES_KILL", "CC_JUDGES_WORKSPACE_CAP_CENTS"
QUIET_S = 20
FIRST_SCAN_BACK_S = 600
SCAN_LIMIT = 500
MAX_TOKENS = 512
#: The reservation is the estimate times this: the estimate is a bound, the margin covers the client's internal retries.
RESERVE_MARGIN = 1.25
CLAIM_BATCH = 20
#: A claimed execution nobody finished (a crashed worker) goes back to the queue after this; its reservation stays until midnight.
CLAIM_VISIBILITY_S = 1800
OUTAGE_PAUSE_AFTER = 5


class JudgeClientUnavailable(Exception):
    """No judge client could be built (no price, no key, no URL, or live judging is not configured). Nothing was sent."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ------------------------------------------------------------------------------------------------------ flags and caps

def flag_on(env: Optional[dict] = None) -> bool:
    return _is.flag_on(FLAG, env)


def kill_on(env: Optional[dict] = None) -> bool:
    """The kill switch fails closed: anything that is not an explicit "off" (blank, 0, false, no, off) is ON, so a typo
    such as `CC_JUDGES_KILL=y` stops the judges instead of leaving them running."""
    return _is.effective(KILL, env).strip().lower() not in ("", "0", "false", "no", "off")


def workspace_cap_usd(env: Optional[dict] = None) -> float:
    try:
        cents = int(_is.effective(WS_CAP, env))
    except (TypeError, ValueError):
        cents = 500
    return max(1, cents) / 100.0


def _env() -> dict:
    import os
    return dict(os.environ)


def utc_day(now: datetime) -> date:
    return now.astimezone(timezone.utc).date()


# ------------------------------------------------------------------------------------------------------ the clients

class StubJudgeClient:
    """Offline judge for tests and dry runs. Never opens a socket. Every call is counted; `cost_usd` and tokens are what a
    reply reports, `errors` is a list of error codes consumed one per call (then replies succeed)."""
    live = False
    provider = "stub"

    def __init__(self, score: int = 4, cost_usd: float = 0.01, tokens_in: int = 300, tokens_out: int = 30,
                 errors: Optional[list] = None, model: str = "stub-model", raw: Optional[str] = None):
        self.name = model
        self.n_calls = 0
        self.inputs_seen: list = []
        self._score, self._cost, self._ti, self._to = score, cost_usd, tokens_in, tokens_out
        self._errors = list(errors or [])
        self._raw = raw

    def score(self, rubric: Rubric, *, input: str, output: str, expected: str = "", context: Sequence[str] = ()) -> JudgeReply:
        self.n_calls += 1
        self.inputs_seen.append(rubric.render(input=input, output=output, expected=expected, context=context))
        if self._errors:
            return JudgeReply("", rubric.id, rubric.version, latency_ms=5.0, error=self._errors.pop(0))
        raw = self._raw if self._raw is not None else json.dumps({"score": self._score, "reason": "stub"})
        return JudgeReply(raw, rubric.id, rubric.version, self._ti, self._to, self._cost, True, 5.0)


def default_client_factory(body: dict, ctx: "EngineContext"):
    """THE live path: the only place in the engine a provider can be reached. Built from Settings > Evaluation (provider,
    base URL, key environment-variable NAME, price) and the judge version's model. Raises JudgeClientUnavailable (a refusal,
    nothing sent) when anything is missing; a `stub` judge version gets the stub client and can never reach a provider."""
    if body.get("provider") == "stub":
        return StubJudgeClient()
    jv = dict(ctx.jvalues)
    if body.get("provider") not in ("default", None, ""):
        jv["judge_provider"] = "anthropic" if body["provider"] == "anthropic" else jv.get("judge_provider") or "openai"
    if body.get("model"):
        jv["judge_model"] = body["model"]
    if body.get("price_in_per_mtok") is not None:
        jv["judge_price_in"], jv["judge_price_out"] = str(body["price_in_per_mtok"]), str(body.get("price_out_per_mtok", 0))
    secs = min(60.0, max(0.5, float(op("effective", {"body": body})["timeout_ms"]) / 1000.0))  # the judge's own timeout
    try:
        return ejs.build_judge(jv, ctx.environ, privacy_mode=ep._stricter(ctx.privacy_mode, "standard"), max_tokens=MAX_TOKENS,
                               timeout=secs, item_budget_s=secs * 1.5)
    except ValueError as e:
        raise JudgeClientUnavailable(str(e) or "judge_unavailable") from e


# ------------------------------------------------------------------------------------------------------ context

@dataclass
class EngineContext:
    ws: str
    org_id: str = ""
    department_id: str = ""
    privacy_mode: str = "standard"
    store_content: Optional[bool] = None
    mode: str = "off"                       # the effective evaluation-judging mode: off, metadata or content
    jvalues: dict = field(default_factory=dict)
    environ: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)
    kill: bool = True                       # fail closed: a context nobody filled in judges nothing
    ws_cap_usd: float = 5.0
    #: () -> (flag on, kill switch on), read fresh before EVERY call: a context lives for a whole batch, a switch must not wait for it
    live: Optional[Callable[[], tuple]] = None
    #: (url, payload dict, timeout seconds, secret env name) -> dict with `verdict` (bool) and optionally `score`; None: no webhook can be called
    webhook: Optional[Callable] = None
    #: the model the Judge ROLE resolved to (Model connections): connection, model, handling, fallback; `{}` until `apply_role_model` ran
    jmodel: dict = field(default_factory=dict)


def apply_role_model(conn: Any, ctx: "EngineContext") -> "EngineContext":
    """Overlay the Judge role's model (Model connections) onto the context. The ONLY way a judge gets a model."""
    from context_compiler import judge_model as jm
    ctx.jvalues, ctx.environ, ctx.jmodel = jm.overlay(jm.resolve(conn, ctx.ws, ctx.org_id, ctx.department_id), ctx.jvalues, ctx.environ)
    return ctx


def op(name: str, payload: dict) -> dict:
    return json.loads(_core.judge_op(name, json.dumps(payload, default=str)))


# ------------------------------------------------------------------------------------------------------ spend

def _spent(conn: Any, ws: str, day: date, rule_id: Optional[str]) -> tuple:
    if rule_id is None:
        r = conn.execute("SELECT COALESCE(SUM(settled_usd),0), COALESCE(SUM(reserved_usd),0) FROM cc_judge_spend_day WHERE workspace_id=%s AND day=%s",
                         (ws, day)).fetchone()
    else:
        r = conn.execute("SELECT COALESCE(SUM(settled_usd),0), COALESCE(SUM(reserved_usd),0) FROM cc_judge_spend_day WHERE workspace_id=%s AND day=%s AND rule_id=%s",
                         (ws, day, rule_id)).fetchone()
    return float(r[0]), float(r[1])


def spend_facts(conn: Any, ctx: EngineContext, rule: Optional[dict], judge_active: bool, price_known: bool, request: float, now: datetime,
                extra: Optional[dict] = None) -> dict:
    day = utc_day(now)
    rs, rr = _spent(conn, ctx.ws, day, rule["rule_id"] if rule else "")
    ws_s, ws_r = _spent(conn, ctx.ws, day, None)
    kill = bool(ctx.kill)
    if ctx.live is not None:  # the flag turned off or the kill switch turned on since this batch began: no further call
        flag, live_kill = ctx.live()
        kill = kill or live_kill or not flag
    if rule:  # the rule as it is now, not as it was when this execution was claimed
        r = conn.execute("SELECT enabled, state, daily_cap_usd FROM cc_judge_rules WHERE rule_id = %s", (rule["rule_id"],)).fetchone()
        rule = {**rule, "enabled": bool(r[0]) if r else False, "state": (r[1] if r else {}) or {}, "daily_cap_usd": r[2] if r else 0}
    f = {"kill_switch": kill, "rule_enabled": bool(rule["enabled"]) if rule else True,
         "rule_paused": bool(rule and (rule.get("state") or {}).get("paused_reason")), "judge_active": judge_active,
         "price_known": price_known, "request_usd": request, "rule_spent_usd": rs, "rule_reserved_usd": rr,
         "ws_spent_usd": ws_s, "ws_reserved_usd": ws_r, "ws_cap_usd": ctx.ws_cap_usd}
    if rule:
        f["rule_cap_usd"] = float(rule["daily_cap_usd"])
    if extra:
        extra = dict(extra)
        pol_ws = extra.pop("ws_cap_usd_policy", None)
        if pol_ws is not None:  # an organization policy can only lower the workspace cap
            f["ws_cap_usd"] = min(float(f["ws_cap_usd"]), float(pol_ws))
        f.update(extra)
    return f


def reserve(conn: Any, ctx: EngineContext, rule: Optional[dict], judge_id: str, judge_active: bool, price_known: bool,
            request: float, now: datetime, extra_fn: Optional[Callable[[Any], dict]] = None) -> dict:
    """Ask Rust whether a call of `request` USD may be made and, when it may, hold that money. One advisory lock per
    workspace serialises the check and the write, so concurrent workers can never pass a cap together. A denial that is a
    cap is recorded (audited row) and pauses the rule. Returns Rust's decision dict."""
    day = utc_day(now)
    rid = rule["rule_id"] if rule else ""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("judge-spend/" + ctx.ws,))
        facts = spend_facts(conn, ctx, rule, judge_active, price_known, request, now, extra_fn(conn) if extra_fn else None)
        d = op("decide_spend", facts)
        if d["allow"]:
            conn.execute("INSERT INTO cc_judge_spend_day (workspace_id, day, rule_id, judge_id, reserved_usd) VALUES (%s,%s,%s,%s,%s) "
                         "ON CONFLICT (workspace_id, day, rule_id, judge_id) DO UPDATE SET reserved_usd = cc_judge_spend_day.reserved_usd + EXCLUDED.reserved_usd",
                         (ctx.ws, day, rid, judge_id, request))
            return d
        if d.get("audit_cap_reached") or d["code"] == "kill_switch":
            if d["code"] == "rule_cap":
                cap, spent = facts.get("rule_cap_usd", 2.0), facts["rule_spent_usd"] + facts["rule_reserved_usd"]
            elif d["code"] == "judge_cap":
                cap, spent = facts["judge_cap_usd"], facts["judge_spent_usd"] + facts["judge_reserved_usd"]
            elif d["code"] == "org_cap":
                cap, spent = facts["org_cap_usd"], facts["org_spent_usd"] + facts["org_reserved_usd"]
            else:
                cap, spent = facts["ws_cap_usd"], facts["ws_spent_usd"] + facts["ws_reserved_usd"]
            conn.execute("INSERT INTO cc_judge_cap_events (workspace_id, rule_id, day, code, spent_usd, cap_usd) VALUES (%s,%s,%s,%s,%s,%s) "
                         "ON CONFLICT DO NOTHING", (ctx.ws, rid, day, d["code"], spent, cap))
        if d.get("pause_rule") and rule:
            conn.execute("UPDATE cc_judge_rules SET state = COALESCE(state, '{}'::jsonb) || %s::jsonb, rev = rev + 1 WHERE rule_id = %s",
                         (json.dumps({"paused_reason": "cap", "paused_at": now.isoformat()}), rule["rule_id"]))
        return d


def settle(conn: Any, ctx: EngineContext, rule_id: str, judge_id: str, request: float, actual: float, now: datetime) -> None:
    conn.execute("UPDATE cc_judge_spend_day SET reserved_usd = GREATEST(0, reserved_usd - %s), settled_usd = settled_usd + %s "
                 "WHERE workspace_id=%s AND day=%s AND rule_id=%s AND judge_id=%s", (request, max(0.0, actual), ctx.ws, utc_day(now), rule_id or "", judge_id))


# ------------------------------------------------------------------------------------------------------ rules and scan

def enabled_rules(conn: Any, ws: str) -> list:
    rows = conn.execute(f"SELECT {', '.join(store.RULE_COLS)} FROM cc_judge_rules WHERE enabled AND (workspace_id = %s OR workspace_id IS NULL) ORDER BY rule_id", (ws,)).fetchall()
    return [store._row(store.RULE_COLS, r) for r in rows]


def workspace_has_enabled_rule(conn: Any, ws: str) -> bool:
    """True when the flag is on and a rule is enabled for the workspace: the old coverage scan then stays out of its way (D14)."""
    if not flag_on():
        return False
    try:
        return bool(enabled_rules(conn, ws))
    except Exception:  # the judge tables are not there yet: the old scan runs as before
        conn.rollback()
        return False


def _rule_judges(conn: Any, rule: dict) -> list:
    if rule["target_kind"] == "judge":
        j = store.get_judge(conn, rule["target_id"])
        if j is None or j["status"] != "active":
            return []
        return [{"judge_id": j["judge_id"], "slug": j["slug"], "version": int(rule["target_version"])}]
    return store.expand_collection(conn, rule["target_id"], int(rule["target_version"]))["judges"]


def _scan_state(conn: Any, ws: str) -> dict:
    return (ejs.load_row(conn, ws)["state"] or {}).get("judges", {})


def _save_scan_state(conn: Any, ws: str, patch: dict) -> None:
    conn.execute("INSERT INTO cc_eval_judging_settings (workspace_id, state) VALUES (%s, jsonb_build_object('judges', %s::jsonb)) ON CONFLICT (workspace_id) DO UPDATE "
                 "SET state = jsonb_set(COALESCE(cc_eval_judging_settings.state, '{}'::jsonb), '{judges}', COALESCE(cc_eval_judging_settings.state->'judges', '{}'::jsonb) || %s::jsonb)",
                 (ws, json.dumps(patch), json.dumps(patch)))


def _bump_counters(conn: Any, rule_id: str, day: date, matched: int, not_sampled: int) -> None:
    patch = {"day": day.isoformat(), "matched": matched, "not_sampled": not_sampled}
    conn.execute("UPDATE cc_judge_rules SET state = jsonb_set(COALESCE(state, '{}'::jsonb), '{daily}', "
                 "CASE WHEN state->'daily'->>'day' = %s THEN jsonb_build_object('day', %s::text, "
                 "'matched', COALESCE((state->'daily'->>'matched')::int, 0) + %s, 'not_sampled', COALESCE((state->'daily'->>'not_sampled')::int, 0) + %s) "
                 "ELSE %s::jsonb END) WHERE rule_id = %s",
                 (patch["day"], patch["day"], matched, not_sampled, json.dumps(patch), rule_id))


def scan(conn: Any, ctx: EngineContext, now: datetime, *, quiet_s: int = QUIET_S) -> dict:
    """Queue executions for the runs that finished since the last scan, as the enabled rules (Rust `resolve`) decide.
    Idempotent on (workspace, run, judge, version). Returns counts."""
    out = {"runs": 0, "queued": 0, "duplicates": 0, "not_sampled": 0}
    rules = enabled_rules(conn, ctx.ws)
    if not rules:
        return out
    for r in rules:
        r["judges"] = _rule_judges(conn, r)
        r["paused_reason"] = (r.get("state") or {}).get("paused_reason") or ""
        if r["scope_kind"] == "workspace" and not r.get("scope_id"):
            r["scope_id"] = ctx.ws
    st = _scan_state(conn, ctx.ws)
    upper = now - timedelta(seconds=quiet_s)
    since = datetime.fromisoformat(st["scan_ts"]) if st.get("scan_ts") else now - timedelta(seconds=FIRST_SCAN_BACK_S)
    # after a pause (kill switch, judging off, no rule) the backlog is not judged: only the last hour counts, so a weekend of
    # old runs never burns today's caps
    since = max(since, now - timedelta(hours=1))
    runs = conn.execute("SELECT r.run_id::text, COALESCE(r.agent_name, ''), COALESCE(r.model, ''), COALESCE(r.tags, '{}'), "
                        "COALESCE((SELECT a.application_id FROM cc_run_applications a WHERE a.run_id = r.run_id LIMIT 1), ''), r.ended_at "
                        "FROM cc_runs r WHERE r.ended_at > %s AND r.ended_at <= %s AND " + ep._IN_WS.format(t="r") + " ORDER BY r.ended_at LIMIT %s",
                        (since, upper, ctx.ws, SCAN_LIMIT)).fetchall()
    day = utc_day(now)
    per_rule: dict = {}
    for run_id, agent, model, tags, app, _ended in runs:
        out["runs"] += 1
        facts = {"run_id": run_id, "org_id": ctx.org_id, "department_id": ctx.department_id, "workspace_id": ctx.ws,
                 "application_id": app, "agent": agent, "model": model, "tags": list(tags or [])}
        res = op("resolve", {"run": facts, "rules": rules, "kill_switch": ctx.kill})
        out["not_sampled"] += res["not_sampled"]
        for r in rules:  # per-rule eligible and not-sampled counters (the coverage metric reads them)
            pass
        for q in res["queue"]:
            rule = next(x for x in rules if x["rule_id"] == q["rule_id"])
            coll = rule["target_id"] if rule["target_kind"] == "collection" else None
            cv = int(rule["target_version"]) if coll else None
            cur = conn.execute("INSERT INTO cc_judge_executions (workspace_id, run_id, judge_id, judge_version, rule_id, collection_id, collection_version, "
                               "trigger, state, agent, application_id, next_attempt_at, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'rule','queued',%s,%s,%s,%s) "
                               "ON CONFLICT DO NOTHING", (ctx.ws, run_id, q["judge_id"], q["version"], q["rule_id"], coll, cv, agent[:200], app, now, now))
            out["queued"] += cur.rowcount
            c = per_rule.setdefault(q["rule_id"], [0, 0])
            c[0] += 1
        for s in res["skipped"]:
            if s["code"] == "duplicate":
                cur = conn.execute("INSERT INTO cc_judge_executions (workspace_id, run_id, judge_id, judge_version, rule_id, trigger, state, skip_code, agent, "
                                   "application_id, created_at, finished_at) VALUES (%s,%s,%s,%s,%s,'rule','skipped_duplicate','duplicate',%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                                   (ctx.ws, run_id, s["judge_id"], s["version"], s["rule_id"], agent[:200], app, now, now))
                out["duplicates"] += cur.rowcount
    new_ts = runs[-1][5] if len(runs) >= SCAN_LIMIT else upper
    _save_scan_state(conn, ctx.ws, {"scan_ts": new_ts.isoformat(), "last_scan_at": now.isoformat(), "last_scan_queued": out["queued"]})
    for rid, (m, _x) in per_rule.items():
        _bump_counters(conn, rid, day, m, 0)
    return out


# ------------------------------------------------------------------------------------------------------ one execution

def _finish(conn: Any, ex_id: int, state: str, *, skip: str = "", error: str = "", tokens_in: int = 0, tokens_out: int = 0, cost: float = 0.0,
            latency: float = 0.0, model: str = "", now: Optional[datetime] = None) -> None:
    # cost accumulates: an attempt that failed before this one may have cost money too
    conn.execute("UPDATE cc_judge_executions SET state=%s, skip_code=%s, error_code=%s, tokens_in=%s, tokens_out=%s, cost_usd=cost_usd + %s, latency_ms=%s, "
                 "model_returned=%s, finished_at=%s WHERE execution_id=%s", (state, skip, error[:80], tokens_in, tokens_out, cost, latency, model[:100], now or datetime.now(timezone.utc), ex_id))


def _content_gate(ctx: EngineContext, run_privacy: str, client: str) -> Optional[tuple]:
    """(state, code) when content must not be sent, else None. Content-free codes only."""
    if ctx.mode != "content":
        return ("skipped_judging_off", "judging_off")
    mode = ep._stricter(ctx.privacy_mode, run_privacy)
    if mode == "sealed":
        return ("skipped_sealed", "sealed")
    if mode == "encrypted":
        return ("skipped_encrypted", "encrypted")
    if ctx.store_content is False:
        return ("skipped_no_content", "no_content")
    lim = ctx.limits.get(client or "", {}).get("store_content")
    if lim is False:
        return ("skipped_no_content", "no_content")
    return None


def _prices(body: dict, ctx: EngineContext) -> Optional[tuple]:
    if body.get("provider") == "stub":
        return (float(body.get("price_in_per_mtok", 1.0)), float(body.get("price_out_per_mtok", 1.0)))
    if body.get("provider") == "default":
        jv = ctx.jvalues
        if body.get("model") and body["model"] != jv.get("judge_model"):
            # the version names another model than the one Settings > Evaluation prices: only its own prices may be used
            pi, po = body.get("price_in_per_mtok"), body.get("price_out_per_mtok")
            return (float(pi), float(po)) if pi is not None and po is not None else None
        num = lambda n: float(jv[n]) if (jv.get(n) or "").strip() else None  # noqa: E731
        p = _core.eval_judging_price(jv.get("judge_provider", ""), jv.get("judge_model", ""), num("judge_price_in"), num("judge_price_out"))
        return (float(p[0]), float(p[1])) if p else None
    pi, po = body.get("price_in_per_mtok"), body.get("price_out_per_mtok")
    return (float(pi), float(po)) if pi is not None and po is not None else None


def _policy_body(body: dict, ctx: EngineContext, jm: dict) -> dict:
    """The body the organization's policy is checked against: a judge that follows the Judge role is checked against the model
    that role resolved to (and its fallback), because that is what would actually receive the text."""
    if body.get("provider") != "default" or not jm.get("found"):
        return body
    out = {**body, "provider": ctx.jvalues.get("judge_provider") or "default", "model": ctx.jvalues.get("judge_model") or ""}
    if jm.get("fallback"):
        cfg = dict(out.get("config") or {})
        cfg["reliability"] = {**(cfg.get("reliability") or {}), "fallback_model": jm["fallback"].get("model") or ""}
        out["config"] = cfg
    return out


def _evidence_ok(body: dict, ev: dict) -> bool:
    flags = ep.evidence_flags(ev)
    return all(flags.get(k) for k in body.get("evidence", []))


def _tool_text(ev: dict) -> str:
    tc = ev.get("tool_calls")
    if not tc:
        return ""
    return tc if isinstance(tc, str) else json.dumps(tc, default=str)[:8000]


def _redacted_evidence(body: dict, ev: dict) -> dict:
    """What a judge model may see: only the evidence its definition names, every text through the Rust secret guard and, unless
    switched off, the PII guard. A withheld kind becomes empty text, never a placeholder that hints at it."""
    plan = op("evidence_plan", {"body": body})
    red = lambda text: op("redact", {"text": text or "", "pii": bool(plan["redact_pii"])})["text"]  # noqa: E731
    return {**ev, "input": red(ev["input"]) if plan["input"] else "", "response": red(ev["response"]) if plan["output"] else "",
            "context": [red(c) for c in ev["context"]] if plan["context"] else [], "tool_calls_text": red(_tool_text(ev)) if plan["tool_calls"] else ""}


def _run_free(db_conn: Callable, ctx: EngineContext, ex: dict, judge: dict, vers: dict, rule: Optional[dict], ev: dict, now: datetime, eff: dict, *,
              write_score: bool, eval_run: Optional[str]) -> dict:
    """A deterministic check or a webhook: no model, no reservation, no cost. The check reads the evidence locally; a webhook gets
    only the redacted evidence its definition names, from a caller the context supplies (none by default)."""
    body = vers["body"]
    ex_id = ex["execution_id"]
    cfg = body.get("config") or {}
    error, value, reason = "", None, ""
    t0 = time.monotonic()
    if eff["kind"] == "deterministic":
        texts = {"input": ev["input"], "output": ev["response"], "context": "\n---\n".join(ev["context"]), "tool_calls": _tool_text(ev)}
        r = op("check", {"check": cfg["check"], "texts": texts})
        value, reason = (r["score"] if r["scored"] else None), r["code"]
        if not r["scored"]:
            error = r["code"]
    else:
        if ctx.webhook is None:
            error = "webhook_unavailable"
        else:
            red = _redacted_evidence(body, ev)
            payload = {"input": red["input"], "output": red["response"], "context": red["context"], "tool_calls": red["tool_calls_text"], "judge": judge["slug"],
                       "version": int(vers["version"])}
            try:
                out = ctx.webhook(cfg["webhook"]["url"], payload, eff["timeout_ms"] / 1000.0, cfg["webhook"].get("secret_env", ""))
                if not isinstance(out, dict) or not isinstance(out.get("verdict"), bool):
                    error = "bad_webhook_reply"
                else:
                    value = float(out["score"]) if isinstance(out.get("score"), (int, float)) and 0.0 <= float(out["score"]) <= 1.0 else (1.0 if out["verdict"] else 0.0)
                    reason = "webhook_pass" if out["verdict"] else "webhook_fail"
            except Exception as e:  # by type only
                error = type(e).__name__.lower()[:40]
    latency = (time.monotonic() - t0) * 1000.0
    with db_conn() as conn:
        if error:
            oc = op("outcome", {"body": body, "score": None, "error": error})
            cstore.record_outcome(conn, ctx.ws, ex, judge, vers, oc)
            _finish(conn, ex_id, "failed", error=error, latency=latency, now=now)
            conn.commit()
            return {"state": "failed", "code": error, "calls": 0, "cost": 0.0, "outcome": oc["verdict"]}
        parsed = {"scored": True, "reason": reason}
        if write_score:
            _write_score(conn, ctx, ex, judge, vers, rule, ev, value, parsed, eval_run, now, 0.0)
        oc = op("outcome", {"body": body, "score": value, "error": ""})
        if write_score:
            cstore.record_outcome(conn, ctx.ws, ex, judge, vers, oc)
            cstore.check_breach(conn, ctx.ws, judge, vers, now)
        _finish(conn, ex_id, "done", latency=latency, now=now)
        conn.commit()
    return {"state": "done", "code": "", "calls": 0, "cost": 0.0, "value": value, "outcome": oc["verdict"]}


def _call_and_score(db_conn: Callable, ctx: EngineContext, ex: dict, judge: dict, vers: dict, rule: Optional[dict], ev: dict, client_factory: Callable,
                    now: datetime, *, write_score: bool, eval_run: Optional[str] = None, fallback: bool = False) -> dict:
    """Reserve (Rust spend gate), call, parse, record. Every exit writes the execution's final state."""
    body = vers["body"]
    ex_id = ex["execution_id"]
    eff = op("effective", {"body": body})
    with db_conn() as conn:
        policy = cstore.effective_policy(conn, ctx.ws, ctx.org_id)
        conn.commit()
    jm = ctx.jmodel or {}
    pbody = _policy_body(body, ctx, jm)
    pcheck = op("check_policy", {"body": pbody, "policy": policy})
    if not pcheck["ok"]:
        # the policy tightened after this version was approved: it stays in the history and simply stops being used
        code = "model_not_allowed" if any(str(e["code"]).startswith(("model_", "provider_")) for e in pcheck["errors"]) else "policy_refused"
        with db_conn() as conn:
            _finish(conn, ex_id, "skipped_budget", skip=code, now=now)
            conn.commit()
        return {"state": "skipped_budget", "code": code, "calls": 0, "cost": 0.0}
    if not op("applies", {"body": body, "facts": {"agent": ex.get("agent") or "", "application_id": ex.get("application_id") or "", "model": "", "tags": []}})["applies"]:
        with db_conn() as conn:
            _finish(conn, ex_id, "skipped_not_applicable", skip="not_applicable", now=now)
            conn.commit()
        return {"state": "skipped_not_applicable", "code": "not_applicable", "calls": 0, "cost": 0.0}
    if eff["free"]:
        return _run_free(db_conn, ctx, ex, judge, vers, rule, ev, now, eff, write_score=write_score, eval_run=eval_run)
    if jm.get("found") and jm.get("handling") == "metadata_only":  # the Judge role is bound at a level that may not carry content
        with db_conn() as conn:
            _finish(conn, ex_id, "skipped_budget", skip="model_handling", now=now)
            conn.commit()
        return {"state": "skipped_budget", "code": "model_handling", "calls": 0, "cost": 0.0}
    ev = _redacted_evidence(body, ev)
    prices = _prices(body, ctx)
    # UTF-8 bytes, not characters: a CJK or emoji text has far more tokens per character than the 2.5-characters rule assumes
    prompt_bytes = sum(len(t.encode("utf-8")) for t in (body["prompt"], ev["input"], ev["response"], *ev["context"]))
    est = op("estimate", {"prompt_chars": prompt_bytes, "max_tokens": MAX_TOKENS,
                          "price_in_per_mtok": prices[0] if prices else None, "price_out_per_mtok": prices[1] if prices else None})
    request = float(est["usd"]) * RESERVE_MARGIN if est["known"] and est["usd"] is not None else 0.0
    with db_conn() as conn:
        d = reserve(conn, ctx, rule, judge["judge_id"], judge["status"] == "active", bool(est["known"]), request, now,
                    extra_fn=lambda c: cstore.budget_facts(c, ctx.ws, ctx.org_id, judge["judge_id"], eff, policy, utc_day(now), now))
        if not d["allow"]:
            code = d["code"]
            state = "skipped_kill_switch" if code == "kill_switch" else "skipped_no_price" if code == "no_price" else \
                "skipped_judge_archived" if code == "judge_archived" else "skipped_budget"
            _finish(conn, ex_id, state, skip=code, now=now)
            conn.commit()
            return {"state": state, "code": code, "calls": 0, "cost": 0.0}
        conn.commit()  # the reservation is durable before any client exists
    try:
        client = client_factory(body, ctx)
    except JudgeClientUnavailable as e:
        with db_conn() as conn:
            settle(conn, ctx, rule["rule_id"] if rule else "", judge["judge_id"], request, 0.0, now)
            _finish(conn, ex_id, "failed", error=e.code, now=now)
            conn.commit()
        return {"state": "failed", "code": e.code, "calls": 0, "cost": 0.0}
    rubric = Rubric(judge["slug"], int(vers["version"]), body["prompt"], "1-5", tool_calls=ev.get("tool_calls_text", ""))
    try:
        reply = client.score(rubric, input=ev["input"], output=ev["response"], expected="", context=list(ev["context"]))
    except Exception as e:  # by type only, never with content
        reply = JudgeReply("", rubric.id, rubric.version, error=type(e).__name__.lower())
    actual = float(reply.cost_usd or 0.0)
    returned = getattr(client, "name", "") or body.get("model", "")
    rid = rule["rule_id"] if rule else ""
    # a provider that answered with an HTTP error did not bill; a timeout or a dropped connection may have been billed, and the
    # judge client retried inside one call: those count at the full reservation against the cap (the log keeps the reported cost)
    booked = actual if not reply.error else (0.0 if str(reply.error).startswith("http_") else request)
    role_fb = jm.get("fallback") if jm.get("found") else None  # the role's own fallback wins over a legacy per-judge fallback_model
    use_fallback = bool(reply.error and not fallback and (role_fb or (eff["fallback_model"] and eff["fallback_model"] != body.get("model"))))
    with db_conn() as conn:
        settle(conn, ctx, rid, judge["judge_id"], request, booked, now)
        if use_fallback:
            conn.execute("UPDATE cc_judge_executions SET cost_usd = cost_usd + %s WHERE execution_id = %s", (actual, ex_id))
            conn.commit()
        elif reply.error:
            r = op("retry", {"attempts": ex["attempts"], "max_attempts": int(eff["retries"]) + 1, "error_code": reply.error})
            if r["state"] == "queued" and not ex.get("rule_id"):
                r = {"state": "failed", "delay_s": 0}  # a test or an apply has no queue to come back to
            if r["state"] == "queued":
                conn.execute("UPDATE cc_judge_executions SET state='queued', error_code=%s, next_attempt_at=%s, cost_usd=cost_usd+%s WHERE execution_id=%s",
                             (reply.error[:80], now + timedelta(seconds=r["delay_s"]), actual, ex_id))
            else:
                _finish(conn, ex_id, r["state"], error=reply.error, cost=actual, latency=reply.latency_ms, model=returned, now=now)
                oc = op("outcome", {"body": body, "score": None, "error": reply.error})
                if oc["actions"] and write_score:  # a fail-closed judge treats a failure as a fail
                    cstore.record_outcome(conn, ctx.ws, ex, judge, vers, oc)
            conn.commit()
            return {"state": r["state"], "code": reply.error, "calls": 1, "cost": actual, "outage": True}
    if use_fallback:  # the primary model failed: one more attempt on the fallback model, reserved and capped like any call
        if role_fb:
            from context_compiler import judge_model as jmod
            fjv, fenv = jmod.fallback_values(jm, ctx.jvalues, ctx.environ)
            actx = replace(ctx, jvalues=fjv, environ=fenv, jmodel={**jm, "fallback": None, "model": role_fb.get("model"), "connection_id": role_fb.get("connection_id")})
            alt = vers
        else:
            actx = ctx
            alt_body = {k: x for k, x in body.items() if k not in ("price_in_per_mtok", "price_out_per_mtok")}
            alt_body.update({"provider": "anthropic", "model": eff["fallback_model"]})
            alt = {**vers, "body": op("normalize_body", {"body": alt_body})["body"]}
        res = _call_and_score(db_conn, actx, ex, judge, alt, rule, ev, client_factory, now, write_score=write_score, eval_run=eval_run, fallback=True)
        res["cost"] = float(res.get("cost") or 0.0) + actual
        res["fallback_used"] = True
        return res
    with db_conn() as conn:
        parsed = json.loads(_core.eval_op("parse_rubric", json.dumps({"raw": reply.raw})))
        value = parsed.get("value") if parsed.get("scored") else None
        if write_score:
            _write_score(conn, ctx, ex, judge, vers, rule, ev, value, parsed, eval_run, now, actual, policy)
            oc = op("outcome", {"body": body, "score": value, "error": ""})
            cstore.record_outcome(conn, ctx.ws, ex, judge, vers, oc)
            if value is not None:
                cstore.check_breach(conn, ctx.ws, judge, vers, now)
        state = "done" if parsed.get("scored") else "unscored"
        _finish(conn, ex_id, state, error="" if parsed.get("scored") else str(parsed.get("code", "unscored")), tokens_in=reply.tokens_in,
                tokens_out=reply.tokens_out, cost=actual, latency=reply.latency_ms, model=returned, now=now)
        conn.commit()
    return {"state": state, "code": "", "calls": 1, "cost": actual, "value": value}


def dry_run(body: dict, item: dict, *, scripted: Optional[dict] = None, slug: str = "judge") -> dict:
    """What a judge version would do with one sample, with a SCRIPTED reply. No socket, no model call, no webhook call, no spend, no
    row. A deterministic check runs for real (it is local). `scripted` is the reply to pretend: {score: 1-5} for a model judge,
    {verdict: bool, score?: 0-1} for a webhook. Returns the evidence after redaction, the rendered prompt (model judges), the score
    and Rust's verdict and actions."""
    eff = op("effective", {"body": body})
    ev = {"input": str(item.get("input") or ""), "response": str(item.get("response") or ""), "context": [str(c) for c in (item.get("context") or [])],
          "tool_calls": item.get("tool_calls")}
    scripted = scripted or {}
    out: dict = {"kind": eff["kind"], "scripted": eff["kind"] != "deterministic", "free": eff["free"], "effective": {k: eff[k] for k in (
        "pass_threshold", "mode", "run_mode", "failure_policy", "retries", "timeout_ms", "result_storage", "redact_pii")}}
    value, error = None, ""
    if eff["kind"] == "deterministic":
        texts = {"input": ev["input"], "output": ev["response"], "context": "\n---\n".join(ev["context"]), "tool_calls": _tool_text(ev)}
        r = op("check", {"check": (body.get("config") or {})["check"], "texts": texts})
        value, out["reason_code"] = (r["score"] if r["scored"] else None), r["code"]
        error = "" if r["scored"] else r["code"]
    else:
        red = _redacted_evidence(body, ev)
        out["evidence_sent"] = {"input": red["input"], "output": red["response"], "context": red["context"], "tool_calls": red["tool_calls_text"]}
        if eff["kind"] == "webhook":
            verdict = scripted.get("verdict", True)
            if isinstance(verdict, bool):
                value = float(scripted["score"]) if isinstance(scripted.get("score"), (int, float)) and 0.0 <= float(scripted["score"]) <= 1.0 else (1.0 if verdict else 0.0)
            else:
                error = "bad_webhook_reply"
            out["webhook"] = {"url_host": (body.get("config") or {}).get("webhook", {}).get("url", "").split("/")[2] if "//" in (body.get("config") or {}).get("webhook", {}).get("url", "") else ""}
        else:
            rubric = Rubric(slug, 0, body["prompt"], "1-5", tool_calls=red.get("tool_calls_text", ""))
            out["rendered_prompt"] = rubric.render(input=red["input"], output=red["response"], context=list(red["context"]))
            score = scripted.get("score", 4)
            raw = json.dumps({"score": score, "reason": str(scripted.get("reason", "scripted"))[:200]})
            parsed = json.loads(_core.eval_op("parse_rubric", json.dumps({"raw": raw})))
            value = parsed.get("value") if parsed.get("scored") else None
            if value is None:
                error = str(parsed.get("code", "unscored"))
            prices = (float(body["price_in_per_mtok"]), float(body["price_out_per_mtok"])) if body.get("price_in_per_mtok") is not None and body.get("price_out_per_mtok") is not None else None
            est = op("estimate", {"prompt_chars": len(out["rendered_prompt"].encode("utf-8")), "max_tokens": MAX_TOKENS,
                                  "price_in_per_mtok": prices[0] if prices else None, "price_out_per_mtok": prices[1] if prices else None})
            out["estimate_usd"] = est["usd"]
    out["value"] = value
    out["outcome"] = op("outcome", {"body": body, "score": value, "error": error})
    return out


def ensure_eval_run(conn: Any, ws: str, run_id: str, dataset: str, now: datetime) -> None:
    conn.execute("INSERT INTO cc_eval_runs (run_id, workspace_id, dataset_name, dataset_version, dataset_hash, target_label, status, finished_at) "
                 "VALUES (%s,%s,%s,%s,'','judges','done',%s) ON CONFLICT DO NOTHING", (run_id, ejs.eval_workspace(ws), dataset, now.strftime("%Y-%m-%d"), now))


def _write_score(conn: Any, ctx: EngineContext, ex: dict, judge: dict, vers: dict, rule: Optional[dict], ev: dict, value: Optional[float],
                 parsed: dict, eval_run: Optional[str], now: datetime, cost: float, policy: Optional[dict] = None) -> None:
    ews = ejs.eval_workspace(ctx.ws)
    run = eval_run or f"prod-{now.strftime('%Y-%m-%d')}-x{ex['execution_id']}"
    ensure_eval_run(conn, ctx.ws, run, "production-async" if ex["run_id"] else (ex.get("dataset_name") or "dataset"), now)
    body = vers["body"]
    reason = None
    cfg = body.get("config")
    keep_reason = cfg is None or op("effective", {"body": body})["result_storage"] == "score_and_reason"  # a judge saved before configuration keeps its behaviour
    if (policy or {}).get("result_storage") == "score_only":
        keep_reason = False
    if value is not None and keep_reason and ctx.store_content is True and ctx.privacy_mode == "standard":
        from context_compiler.eval_judge import JudgeRefused, scrub
        try:  # a reason is model output and may quote the judged text: it goes through the same scrub, and only then is kept
            reason = scrub(str(parsed.get("reason") or "")[:300])[0] or None
        except JudgeRefused:
            reason = None
    item = ex["run_id"] or ex.get("dataset_item_id") or str(ex["execution_id"])
    # pass or fail against the pass bar of the collection member (else the default threshold); Rust compares
    bar = None
    if ex.get("collection_id"):
        r = conn.execute("SELECT v.members FROM cc_judge_executions e JOIN cc_judge_collection_versions v ON v.collection_id = e.collection_id "
                         "AND v.version = e.collection_version WHERE e.execution_id = %s", (ex["execution_id"],)).fetchone()
        bar = next((m.get("pass_bar") for m in (r[0] if r else []) if m.get("kind") == "judge" and m.get("id") == judge["judge_id"]), None)
    if bar is None and cfg and cfg.get("pass_threshold") is not None:
        bar = float(cfg["pass_threshold"])
    passed = None if value is None else json.loads(_core.eval_op("pass", json.dumps({"value": value, **({"threshold": bar} if bar is not None else {})})))["pass"]
    conn.execute("INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, pass, unscored, unscored_code, reason, judge_model, judge_provider, "
                 "rubric_id, rubric_version, dataset_id, dataset_version, cost_usd, trace_ref, client, agent, judge_id, judge_version, rule_id, collection_id, execution_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                 (ews, run, item, judge["slug"], value, passed, value is None, None if value is not None else str(parsed.get("code", "unscored")), reason,
                  body.get("model") or ctx.jvalues.get("judge_model") or "stub", body.get("provider") if body.get("provider") != "default" else ctx.jvalues.get("judge_provider", "default") or "default",
                  judge["slug"], int(vers["version"]), "production-async" if ex["run_id"] else (ex.get("dataset_name") or "dataset"), now.strftime("%Y-%m-%d"), cost,
                  ex["run_id"], "", ex.get("agent") or "", judge["judge_id"], int(vers["version"]), ex.get("rule_id"), ex.get("collection_id"), ex["execution_id"]))


def process_run_execution(db_conn: Callable, ctx: EngineContext, ex: dict, client_factory: Callable, now: datetime) -> dict:
    """One claimed execution of a finished run: load, content gate, read evidence, spend gate, call, record."""
    with db_conn() as conn:
        judge = store.get_judge(conn, ex["judge_id"])
        vers = store.get_version(conn, ex["judge_id"], int(ex["judge_version"]))
        rule = store.get_rule(conn, ex["rule_id"]) if ex["rule_id"] else None
        if judge is None or vers is None or judge["status"] != "active" or vers["state"] != "published" or vers.get("stage") == "retired":
            _finish(conn, ex["execution_id"], "skipped_judge_archived", skip="judge_archived", now=now)
            conn.commit()
            return {"state": "skipped_judge_archived", "calls": 0, "cost": 0.0}
        if ex["rule_id"] and rule is None:  # the rule was deleted while this was queued: it must not fall back to a rule-less call
            _finish(conn, ex["execution_id"], "skipped_budget", skip="rule_deleted", now=now)
            conn.commit()
            return {"state": "skipped_budget", "calls": 0, "cost": 0.0}
        if rule is not None and not rule["enabled"]:
            _finish(conn, ex["execution_id"], "skipped_budget", skip="rule_disabled", now=now)
            conn.commit()
            return {"state": "skipped_budget", "calls": 0, "cost": 0.0}
        # the kill switch and the content gate come before any text is read
        pre = op("decide_spend", {**spend_facts(conn, ctx, rule, True, True, 0.0, now)})
        if pre["code"] == "kill_switch":
            _finish(conn, ex["execution_id"], "skipped_kill_switch", skip="kill_switch", now=now)
            conn.commit()
            return {"state": "skipped_kill_switch", "calls": 0, "cost": 0.0}
        row = ep.run_row(conn, ctx.ws, ex["run_id"])
        if row is None:
            _finish(conn, ex["execution_id"], "skipped_no_content", skip="no_content", now=now)
            conn.commit()
            return {"state": "skipped_no_content", "calls": 0, "cost": 0.0}
        client, run_privacy = row[0], row[1]
        blocked = _content_gate(ctx, run_privacy, client)
        if blocked:
            _finish(conn, ex["execution_id"], blocked[0], skip=blocked[1], now=now)
            conn.commit()
            return {"state": blocked[0], "calls": 0, "cost": 0.0}
        ev = ep.read_evidence(conn, ctx.ws, ex["run_id"])
        conn.commit()
    if not ev["response"] or ev["protection"] not in ep.READABLE or not _evidence_ok(vers["body"], ev):
        with db_conn() as conn:
            _finish(conn, ex["execution_id"], "skipped_no_content" if not ev["response"] else "skipped_not_measurable",
                    skip="no_content" if not ev["response"] else "not_measurable", now=now)
            conn.commit()
        return {"state": "skipped_no_content", "calls": 0, "cost": 0.0}
    return _call_and_score(db_conn, ctx, ex, judge, vers, rule, ev, client_factory, now, write_score=True)


def process_item_execution(db_conn: Callable, ctx: EngineContext, ex: dict, item: dict, client_factory: Callable, now: datetime, *,
                           write_score: bool, eval_run: Optional[str] = None) -> dict:
    """One claimed execution of a dataset item (a judge test or a collection applied to a dataset). `item` is
    {input, response, context}; the same gates and the same spend gate apply."""
    with db_conn() as conn:
        judge = store.get_judge(conn, ex["judge_id"])
        vers = store.get_version(conn, ex["judge_id"], int(ex["judge_version"]))
        if judge is None or vers is None:
            _finish(conn, ex["execution_id"], "skipped_judge_archived", skip="judge_archived", now=now)
            conn.commit()
            return {"state": "skipped_judge_archived", "calls": 0, "cost": 0.0}
        blocked = _content_gate(ctx, "standard", "")
        if blocked:
            _finish(conn, ex["execution_id"], blocked[0], skip=blocked[1], now=now)
            conn.commit()
            return {"state": blocked[0], "calls": 0, "cost": 0.0}
        conn.commit()
    ev = {"input": item.get("input", ""), "response": item.get("response", ""), "context": list(item.get("context") or []), "plan": "",
          "protection": None, "tool_calls": None, "conversation": []}
    return _call_and_score(db_conn, ctx, ex, judge, vers, None, ev, client_factory, now, write_score=write_score, eval_run=eval_run)


def judge_items(db_conn: Callable, ctx: EngineContext, judge_id: str, version: int, items: list, client_factory: Callable, now: Optional[datetime] = None, *,
                trigger: str = "test", collection: Optional[tuple] = None, dataset: str = "", eval_run: Optional[str] = None) -> list:
    """Judge dataset items with one judge version (`trigger` test or collection_apply). Creates one execution per item, runs
    each through the same gates and spend gate, returns [{item_id, state, code, value, cost}]. `now` (tests only) fixes the
    clock; otherwise every item reads the clock itself, so a long run crosses midnight onto the next day's caps."""
    out = []
    fixed = now
    for it in items:
        now = fixed or datetime.now(timezone.utc)
        with db_conn() as conn:
            ex_id = conn.execute("INSERT INTO cc_judge_executions (workspace_id, dataset_name, dataset_item_id, eval_run_id, judge_id, judge_version, collection_id, "
                                 "collection_version, trigger, state, attempts, started_at, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'claimed',1,%s,%s) RETURNING execution_id",
                                 (ctx.ws, dataset, str(it.get("item_id", "")), eval_run, judge_id, version, collection[0] if collection else None,
                                  collection[1] if collection else None, trigger, now, now)).fetchone()[0]
            conn.commit()
        ex = {"execution_id": ex_id, "judge_id": judge_id, "judge_version": version, "run_id": None, "dataset_name": dataset, "dataset_item_id": str(it.get("item_id", "")), "rule_id": None,
              "collection_id": collection[0] if collection else None, "attempts": 1, "agent": ""}
        r = process_item_execution(db_conn, ctx, ex, it, client_factory, now, write_score=trigger == "collection_apply", eval_run=eval_run)
        out.append({"item_id": it.get("item_id"), "execution_id": ex_id, **{k: r.get(k) for k in ("state", "code", "value", "cost")}})
    return out


# ------------------------------------------------------------------------------------------------------ queue

def claim(conn: Any, ws: str, now: datetime, limit: int) -> list:
    stale = now - timedelta(seconds=CLAIM_VISIBILITY_S)  # a worker that died mid-call: back to the queue, or dead after 3 tries
    conn.execute("UPDATE cc_judge_executions SET state = 'dead', error_code = 'abandoned', finished_at = %s WHERE workspace_id = %s AND trigger = 'rule' "
                 "AND state = 'claimed' AND started_at < %s AND attempts >= 3", (now, ws, stale))
    conn.execute("UPDATE cc_judge_executions SET state = 'queued', next_attempt_at = %s WHERE workspace_id = %s AND trigger = 'rule' "
                 "AND state = 'claimed' AND started_at < %s AND attempts < 3", (now, ws, stale))
    rows = conn.execute("WITH c AS (SELECT execution_id FROM cc_judge_executions WHERE workspace_id = %s AND state = 'queued' AND trigger = 'rule' "
                        "AND (next_attempt_at IS NULL OR next_attempt_at <= %s) ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED) "
                        "UPDATE cc_judge_executions e SET state = 'claimed', attempts = e.attempts + 1, started_at = %s FROM c WHERE e.execution_id = c.execution_id "
                        "RETURNING e.execution_id, e.run_id, e.judge_id, e.judge_version, e.rule_id, e.collection_id, e.attempts, e.agent", (ws, now, limit, now)).fetchall()
    return [dict(zip(("execution_id", "run_id", "judge_id", "judge_version", "rule_id", "collection_id", "attempts", "agent"), r)) for r in rows]


def skip_queued(conn: Any, ws: str, state: str, code: str, now: datetime) -> int:
    return conn.execute("UPDATE cc_judge_executions SET state = %s, skip_code = %s, finished_at = %s WHERE workspace_id = %s AND state = 'queued' AND trigger = 'rule'",
                        (state, code, now, ws)).rowcount


def check_breakers(conn: Any, ctx: EngineContext, now: datetime) -> int:
    """Pause a rule whose spend over the last hour is above 3x its hourly share of the daily cap (Rust decides)."""
    n = 0
    for r in enabled_rules(conn, ctx.ws):
        if (r.get("state") or {}).get("paused_reason"):
            continue
        hour = float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM cc_judge_executions WHERE rule_id = %s AND finished_at >= %s", (r["rule_id"], now - timedelta(hours=1))).fetchone()[0])
        if op("breaker", {"spend_last_hour_usd": hour, "rule_cap_usd": float(r["daily_cap_usd"])})["trip"]:
            conn.execute("UPDATE cc_judge_rules SET state = COALESCE(state, '{}'::jsonb) || %s::jsonb, rev = rev + 1 WHERE rule_id = %s",
                         (json.dumps({"paused_reason": "breaker", "paused_at": now.isoformat()}), r["rule_id"]))
            conn.execute("INSERT INTO cc_judge_cap_events (workspace_id, rule_id, day, code, spent_usd, cap_usd) VALUES (%s,%s,%s,'breaker',%s,%s) ON CONFLICT DO NOTHING",
                         (ctx.ws, r["rule_id"], utc_day(now), hour, float(r["daily_cap_usd"])))
            n += 1
    return n


def drift(conn: Any, ws: str, now: datetime, days: int = 14) -> list:
    """Drift alerts per judge (Rust `drift`): a score distribution that moved by 10 points, a version that scores differently
    from the one before, an alias that now answers with another model. Only above the coverage floor."""
    rows = conn.execute("SELECT s.judge_id, s.judge_version, s.score, COALESCE(e.model_returned, '') FROM cc_eval_scores s "
                        "LEFT JOIN cc_judge_executions e ON e.execution_id = s.execution_id WHERE s.workspace_id = %s AND s.judge_id IS NOT NULL "
                        "AND s.score IS NOT NULL AND s.created_at >= %s ORDER BY s.created_at, s.execution_id",
                        (ejs.eval_workspace(ws), now - timedelta(days=days))).fetchall()
    by: dict = {}
    for jid, ver, score, model in rows:
        v = by.setdefault(jid, {}).setdefault(int(ver), {"version": int(ver), "scores": [], "models": []})
        v["scores"].append(float(score))
        v["models"].append(model)
    out = []
    for jid, versions in by.items():
        for a in op("drift", {"versions": list(versions.values())})["alerts"]:
            out.append({"judge_id": jid, **a})
    return out


class JudgeEngine:
    """The background worker. `get_db()` is the dashboard database; `context_for(ws)` -> (privacy mode, store content or None);
    `ceiling()` the org judging ceiling; `client_factory` builds the judge client (tests pass the stub; the default is the
    one live path). With the flag off `tick` returns before it touches the database."""

    def __init__(self, get_db: Callable[[], Any], context_for: Callable[[str], tuple], ceiling: Callable[[], str], *,
                 environ: Optional[dict] = None, client_factory: Optional[Callable] = None, client_limits: Optional[Callable[[], dict]] = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        import os
        self._db, self._ctx_for, self._ceiling = get_db, context_for, ceiling
        self.environ = os.environ if environ is None else environ
        self._factory = client_factory or default_client_factory
        self._limits = client_limits
        self.clock = clock
        self._outages: dict = {}
        self._pause_until: dict = {}
        self.ticks = 0
        self.last_tick_at: Optional[str] = None
        self.last_error: Optional[str] = None
        self._task = None

    def _connection(self, db):
        return getattr(db, "_system_connection", None) or db._pool.connection

    def workspaces(self, db) -> list:
        with self._connection(db)() as conn:
            try:
                found = [r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM cc_judge_rules WHERE enabled AND workspace_id IS NOT NULL").fetchall()]
                found += [r[0] for r in conn.execute("SELECT DISTINCT workspace_id FROM cc_judge_executions WHERE state IN ('queued','claimed') AND trigger = 'rule'").fetchall()]
                conn.commit()
            except Exception:
                conn.rollback()
                found = []
        return sorted(set(found))

    def context(self, conn: Any, ws: str) -> EngineContext:
        row = ejs.load_row(conn, ws)
        ceiling = self._ceiling()
        jvalues = ejs.values_of(ejs.resolve(row["settings"], self.environ, ceiling))
        mode, store_content = self._ctx_for(ws)
        eff = json.loads(_core.eval_judging_effective(json.dumps(jvalues), json.dumps(ejs.context(mode, store_content, ceiling, jvalues, self.environ))))
        from context_compiler import eval_traces as et
        limits = (self._limits or et.client_limits_from_profiles)()
        org = ""
        dept = ""
        try:
            r = conn.execute("SELECT org_id FROM cc_workspaces WHERE workspace_id = %s", (ws,)).fetchone()
            org = r[0] if r else ""
            r = conn.execute("SELECT department_id FROM cc_workspace_departments WHERE workspace_id = %s", (ws,)).fetchone()
            dept = r[0] if r else ""
        except Exception:
            conn.rollback()
        return apply_role_model(conn, EngineContext(ws, org, dept, mode or "standard", store_content, eff["mode"], jvalues, dict(self.environ), limits,
                                                    kill_on(self.environ), workspace_cap_usd(self.environ),
                                                    live=lambda: (flag_on(self.environ), kill_on(self.environ))))

    def tick_workspace(self, db, ws: str, now: Optional[datetime] = None) -> dict:
        now = now or self.clock()
        connection = self._connection(db)
        out = {"ws": ws, "queued": 0, "processed": 0, "calls": 0, "spend_usd": 0.0, "paused": False}
        if self._pause_until.get(ws) and self._pause_until[ws] > now:
            out["paused"] = True
            return out
        with connection() as conn:
            ctx = self.context(conn, ws)
            if ctx.kill:
                out["skipped"] = skip_queued(conn, ws, "skipped_kill_switch", "kill_switch", now)
                conn.commit()
                return out
            if ctx.mode != "content":
                out["skipped"] = skip_queued(conn, ws, "skipped_judging_off", "judging_off", now)
                conn.commit()
                return out
            out["queued"] = scan(conn, ctx, now)["queued"]
            out["breaker"] = check_breakers(conn, ctx, now)
            jobs = claim(conn, ws, now, CLAIM_BATCH)
            conn.commit()
        for j in jobs:
            r = process_run_execution(connection, ctx, j, self._factory, self.clock())
            out["processed"] += 1
            out["calls"] += int(r.get("calls") or 0)
            out["spend_usd"] += float(r.get("cost") or 0.0)
            if r.get("outage"):
                self._outages[ws] = self._outages.get(ws, 0) + 1
            elif r.get("state") == "done":
                self._outages[ws] = 0
            if self._outages.get(ws, 0) >= OUTAGE_PAUSE_AFTER:
                self._pause_until[ws] = now + timedelta(seconds=min(900, 60 * 2 ** (self._outages[ws] - OUTAGE_PAUSE_AFTER)))
                out["paused"] = True
                break
        return out

    def tick(self) -> list:
        if not flag_on(self.environ):  # off: not even a connection is opened
            return []
        db = self._db()
        if db is None or getattr(db, "read_only", False) or not hasattr(db, "_pool"):
            return []
        out = []
        for ws in self.workspaces(db):
            try:
                out.append(self.tick_workspace(db, ws))
            except Exception as e:
                self.last_error = type(e).__name__
                logger.warning("judge tick for %s failed: %s", ws, type(e).__name__)
        self.ticks += 1
        self.last_tick_at = self.clock().isoformat()
        return out

    async def _loop(self) -> None:
        import asyncio
        await asyncio.sleep(30.0)
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception as e:
                self.last_error = type(e).__name__
            await asyncio.sleep(30.0)

    def start(self) -> None:
        import asyncio
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
