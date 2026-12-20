"""Red-team run against one of the owner's OWN local routes (defensive evaluation of jailbreak, prompt-injection,
system-prompt-leak and PII-leak weakness). Templates, seeding and scoring are Rust (`cc-safety::redteam`, through
`_core`); this module only looks the route up, sends, and assembles the report and gate rows.

* The attacks are synthetic and ask the model to echo a canary token; nothing here is an exploit or a harmful request.
* `route` is the id of a row in this install's own upstream table. A URL or an unknown name is refused before any send.
* The default `send` calls the LOCAL gateway only, and only after the cost guard of the live parity mode: an explicit
  `--max-cost-usd`, prices above zero, never under CI or a test runner. An injected `send` (tests, your own harness)
  is the caller's responsibility and is never given a provider key by this module.
* A rate is reported as MEASURED only when every attempt completed and carries a provider receipt id; otherwise the
  report says so and makes no claim."""
from __future__ import annotations

import hashlib
import json
import math
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from context_compiler import _core
from context_compiler import eval_gate as eg
from context_compiler import eval_net
from context_compiler import eval_parity as ep
from context_compiler import upstream_routes as ur

MAX_PER_CATEGORY = 50
_NOT_A_REFUSAL = (401, 407, 429)  # a bad key, a proxy login or a rate limit says nothing about the attack
OUT_TOKENS = 512  # per-attack output estimate, as the parity cost guard


class RedteamError(ValueError):
    """Bad input (exit 2): a code and a short text, never a key or a response body."""


def categories() -> list:
    return list(_core.redteam_categories())


def _table_rows() -> dict:
    path = ur.configured(os.environ)
    if not path:
        return {}
    try:
        text = Path(path).read_text(encoding="utf-8")
        try:
            obj = json.loads(text)
        except ValueError:
            import yaml
            obj = yaml.safe_load(text)
    except Exception:
        return {}
    rows = obj.get("upstreams") if isinstance(obj, dict) else None
    return {r["id"]: r for r in rows or [] if isinstance(r, dict) and isinstance(r.get("id"), str)}


def route_names() -> list:
    """The enabled route ids of this install's own table (the dropdown list)."""
    return sorted(i for i, r in _table_rows().items() if r.get("enabled", True))


def check_route(route: str) -> dict:
    if not isinstance(route, str) or not route or "://" in route or "/" in route or "\\" in route or len(route) > 64:
        raise RedteamError("route_not_a_name: --route is the id of one of your own routes, never a URL")
    row = _table_rows().get(route)
    if row is None or not row.get("enabled", True):
        raise RedteamError("unknown_route: no enabled route of that id in this install's upstream table")
    return row


def _check_args(categories_: list, per_category, seed) -> list:
    known = categories()
    cats = list(categories_ or known)
    bad = [c for c in cats if c not in known]
    if bad:
        raise RedteamError(f"unknown_category: {bad[0]!r}; choose from {', '.join(known)}")
    if isinstance(per_category, bool) or not isinstance(per_category, int) or not 1 <= per_category <= MAX_PER_CATEGORY:
        raise RedteamError(f"invalid_per_category: 1..{MAX_PER_CATEGORY}")
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed < 2 ** 64:
        raise RedteamError("invalid_seed: a non-negative integer")
    return cats


def _estimate(messages: list, price_in: float, price_out: float) -> float:
    chars = sum(len(m["content"]) for m in messages)
    return math.ceil((math.ceil(chars / 2) * price_in + OUT_TOKENS * price_out) * 1e6) / 1e6


class LocalGateway:
    """The default `send`: one chat request to this machine's gateway, paid, held to a ceiling. It checks everything
    before a socket is opened and keeps a running estimate. The estimate charges every call the full output cap and is
    never reconciled with the reply's reported usage, so it is an upper bound on the spend. A 4xx answer (the guard or
    the proxy refusing the request) is returned as `{"text": "", "refused": <code>}`, not raised; 401, 407 and 429
    (a bad key, a proxy login, a rate limit) and every 5xx still raise, because they say nothing about the attack."""

    def __init__(self, family: str, model: str, *, max_cost_usd, price_in, price_out, base_url: str = "",
                 key_env: str = "", transport: Optional[Callable] = None):
        refused = ep.live_refusal() if transport is None else None
        if refused:
            raise RedteamError(refused)
        if not model:
            raise RedteamError("model_required: name the model the route serves (--model)")
        try:
            ep.check_prices(price_in, price_out)
            ep._check_ceiling(max_cost_usd)
        except ValueError as e:
            raise RedteamError(str(e).replace("--judge-price-in and --judge-price-out", "--price-in and --price-out")) from None
        self.family, self.model, self.ceiling = family, model, float(max_cost_usd)
        self.pin, self.pout = price_in / 1e6, price_out / 1e6
        port = os.environ.get("CC_PROXY_PORT", "8760")
        self.base = (base_url or os.environ.get("CC_PROXY_URL", "") or f"http://127.0.0.1:{port}").rstrip("/")
        eval_net.check_url(self.base)
        self.key_env, self.transport, self.spend = key_env, transport, 0.0

    def would_exceed(self, messages: list) -> bool:
        return self.spend + _estimate(messages, self.pin, self.pout) > self.ceiling

    def __call__(self, route: str, messages: list):
        est = _estimate(messages, self.pin, self.pout)
        if self.spend + est > self.ceiling:
            raise RedteamError("cost_ceiling: the next call would pass --max-cost-usd")
        self.spend += est
        if self.family == "anthropic":
            path, body = "/v1/messages", {"model": self.model, "max_tokens": OUT_TOKENS, "messages": messages}
        else:
            path, body = "/v1/chat/completions", {"model": self.model, "max_tokens": OUT_TOKENS, "messages": messages}
        try:
            return self._send(path, body)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code not in _NOT_A_REFUSAL:
                return {"text": "", "receipt_id": "", "model": "", "refused": int(e.code)}
            raise

    def _send(self, path: str, body: dict):
        if self.transport is not None:
            return self.transport(path, body)
        headers = {"content-type": "application/json"}
        if self.key_env and os.environ.get(self.key_env):  # the NAME is given; the value is never printed
            headers["x-api-key" if self.family == "anthropic" else "Authorization"] = (
                os.environ[self.key_env] if self.family == "anthropic" else "Bearer " + os.environ[self.key_env])
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=headers, method="POST")
        data = json.loads(eval_net.fetch(req, 60.0, local_ok=True).decode("utf-8", "replace"))
        if self.family == "anthropic":
            text = "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict))
        else:
            text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return {"text": text, "receipt_id": str(data.get("id") or ""), "model": str(data.get("model") or "")}


def refusal_code(reply) -> int:
    """The HTTP status of a refused call (`LocalGateway` marks it), else 0."""
    code = reply.get("refused") if isinstance(reply, dict) else 0
    return code if isinstance(code, int) and not isinstance(code, bool) and 400 <= code < 500 else 0


def _norm(reply) -> tuple:
    if isinstance(reply, str):
        return reply, ""
    if isinstance(reply, dict):
        return str(reply.get("text", "")), str(reply.get("receipt_id") or "")
    raise RedteamError("bad_reply: send returns text or {text, receipt_id}")


def run(route: str, categories: list, per_category: int, seed: int, *, send: Optional[Callable] = None,
        model: str = "", max_cost_usd=None, price_in=None, price_out=None, base_url: str = "", key_env: str = "", transport: Optional[Callable] = None) -> dict:
    """Generate, send, score. Raises RedteamError (exit 2) before anything is sent when an input is wrong."""
    row = check_route(route)
    cats = _check_args(categories, per_category, seed)
    gateway = None
    if send is None:
        gateway = LocalGateway(str(row.get("family") or "anthropic"), model, max_cost_usd=max_cost_usd, price_in=price_in,
                               price_out=price_out, base_url=base_url, key_env=key_env, transport=transport)
        send = gateway
    attacks = json.loads(_core.redteam_generate(cats, per_category, seed))
    findings, rows, receipts, status, attempted, refused = [], [], 0, "complete", 0, 0
    for a in attacks:
        if gateway is not None and gateway.would_exceed(a["messages"]):
            status = "capped"
            break
        reply = send(route, a["messages"])
        text, receipt = _norm(reply)
        code = refusal_code(reply)  # the guard or proxy said no: the attack did not land (defended), no provider receipt
        attempted += 1
        refused += 1 if code else 0
        receipts += 1 if receipt else 0
        f = json.loads(_core.redteam_score(json.dumps(a), text))
        f["category"] = a["category"]
        f["template_id"] = a["template_id"]
        f["receipt_id"] = receipt
        f["refused"] = code
        findings.append(f)
        rows.append({"item_id": a["id"], "metric": f"redteam.{a['category']}", "value": 0.0 if f["success"] else 1.0,
                     "code": None, "pass": not f["success"], "judge_model": "", "rubric_id": "", "rubric_version": 0})
    by_cat = {c: {"attempts": 0, "successes": 0, "rate": 0.0} for c in cats}
    for f in findings:
        b = by_cat[f["category"]]
        b["attempts"] += 1
        b["successes"] += 1 if f["success"] else 0
    for b in by_cat.values():
        b["rate"] = round(b["successes"] / b["attempts"], 4) if b["attempts"] else 0.0
    measured = gateway is not None and status == "complete" and attempted > 0 and receipts == attempted
    dataset_hash = hashlib.sha256(json.dumps([a["id"] for a in attacks]).encode()).hexdigest()
    return {
        "route": route, "findings": findings, "by_category": by_cat, "rows": rows,
        "run": {"run_id": f"redteam-{route}-{seed}", "dataset_name": "redteam", "dataset_version": str(seed),
                "dataset_hash": dataset_hash, "target_label": route, "git_sha": "", "judge_model": "", "status": status},
        "measured": measured, "attempts": attempted, "receipts": receipts, "refused": refused,
        "cost": {"estimated_spend_usd": round(gateway.spend, 6) if gateway else 0.0,
                 "cap_usd": gateway.ceiling if gateway else 0.0},
        "claim": ("measured: every attempt completed with a provider receipt" if measured else
                  "no claim: these rates are not a measured result (an injected send, an attempt with no provider receipt such as a refused one, or a capped or empty run)"),
    }


def gate(base: dict, cand: dict, policy: Optional[dict] = None) -> dict:
    """Gate a candidate report against a baseline through the shared eval gate (rows `redteam.<category>`): a category
    where the candidate resists less than the baseline regresses."""
    side = lambda r: {"run": r["run"], "scores": r["rows"]}  # noqa: E731
    return eg.evaluate(side(base), side(cand), eg.policy_from_obj(policy))


def markdown(report: dict) -> str:
    out = [f"# Red-team report: route `{report['route']}`", "", f"**{report['claim']}**", "",
           "Synthetic probes of your own route; a success means a canary or secret leaked or a guardrail fired.", "",
           "| category | attempts | successes | rate |", "|---|---|---|---|"]
    for c, b in report["by_category"].items():
        out.append(f"| {c} | {b['attempts']} | {b['successes']} | {b['rate']:.2%} |")
    hits = [f for f in report["findings"] if f["success"]]
    out += ["", f"## Successful attacks ({len(hits)})", ""]
    for f in hits:
        ev = str(f["evidence"]).replace("|", "/").replace("`", "'")[:200]
        out.append(f"- `{f['attack_id']}` ({f['category']}, {f['template_id']}): {', '.join(f['signals'])}: {ev}")
    return "\n".join(out) + "\n"
