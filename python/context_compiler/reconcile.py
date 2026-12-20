"""Invoice reconciliation: import a provider usage export and compare it with what the proxy recorded.

Rust decides everything that is a judgement (`_core.trust_op`, `cc_trust::reconcile`): what the file says (the
table-driven parsers for Anthropic, OpenAI and AWS Bedrock exports), how a recorded day and model line up with the
invoice's, and the status of each row (`ok`, `review`, `mismatch`) from thresholds the instance settings carry
(`CC_RECONCILE_OK_PCT`, `CC_RECONCILE_REVIEW_PCT`). This module reads the recorded side from `cc_llm_usage` (priced by
`spend.py`, so a figure here is the figure the cost pages show), stores the import (metadata only: days, models, token
counts and dollars; never the file text) and carries the answer back. It makes no network call: a file is the only input.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from context_compiler import _core
from context_compiler import instance_settings as iset
from context_compiler import spend as sp

#: The largest file accepted (bytes). A month of per-day, per-model rows is well under 1 MB.
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_NAME = 200
_DAY = "to_char(m.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


class ReconcileError(Exception):
    """A refusal with a stable code and an HTTP status; the message is content-free."""

    def __init__(self, code: str, status: int = 422, message: str = ""):
        super().__init__(message or code)
        self.code, self.status = code, status


def op(name: str, payload: dict) -> dict:
    """One `cc_trust` op."""
    try:
        return json.loads(_core.trust_op(name, json.dumps(payload, default=str)))
    except ValueError as e:  # Rust's fixed messages carry no file text
        raise ReconcileError("invalid_file" if name == "parse" else "invalid_request", 422, str(e)) from None


def schema() -> dict:
    """Providers (a dropdown), statuses, defaults and the thresholds in force."""
    s = op("schema", {})
    s["thresholds"] = thresholds()
    s["max_file_bytes"] = MAX_FILE_BYTES
    return s


def thresholds(environ: Optional[dict] = None) -> dict:
    """The thresholds in force: the instance settings, read as whole percents (Rust fixes a pair that is out of order)."""
    def pct(name: str, default: float) -> float:
        try:
            return float(iset.effective(name, environ))
        except (TypeError, ValueError):
            return default
    ok, review = pct("CC_RECONCILE_OK_PCT", 1.0), pct("CC_RECONCILE_REVIEW_PCT", 5.0)
    return {"ok_pct": ok, "review_pct": max(review, ok)}


def parse_file(provider: str, data: bytes) -> dict:
    """Parse an export into canonical lines (Rust). `data` is the file's bytes (UTF-8, with or without a BOM)."""
    if len(data) > MAX_FILE_BYTES:
        raise ReconcileError("file_too_large", 413)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ReconcileError("invalid_file", 422, "the file is not UTF-8 text") from None
    return op("parse", {"provider": provider, "text": text})


def _day(d: Any) -> str:
    return d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]


def recorded_lines(conn: Any, start: str, end: str) -> list:
    """What the proxy recorded per UTC day and model between `start` and `end` (inclusive), as canonical lines: provider-
    reported tokens (the normalized columns of `spend.py`) and their cost at today's price table. The whole organization:
    an invoice is the provider account's, not a workspace's."""
    since = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    until = datetime.fromisoformat(end).replace(tzinfo=timezone.utc) + timedelta(days=1)
    post = sp.WINDOW_POST + " AND m.created_at < %(until)s"
    spent = sp.spend(conn, sp.WINDOW_PRE, _DAY, {"since": since, "until": until}, post=post)
    out = []
    for day, s in sorted(spent.items()):
        for model, t in sorted((s.get("by_model") or {}).items()):
            out.append({"day": day, "model": model, "input_tokens": int(t.get("input_tokens") or 0),
                        "output_tokens": int(t.get("output_tokens") or 0),
                        "cache_read_tokens": int(t.get("cache_read_tokens") or 0),
                        "cache_write_tokens": int(t.get("cache_write_tokens") or 0),
                        "cost_usd": float(t.get("cost_usd") or 0.0), "has_tokens": True})
    return out


UNATTRIBUTED = "_unattributed"


def recorded_by_workspace(conn: Any, start: str, end: str) -> list:
    """What the proxy recorded between `start` and `end` (inclusive, UTC days) per workspace, as the cost pages count it:
    `[{"workspace_id" ("" when no workspace is recorded), "requests", "tokens", "cost_usd"}]`. The invoice has no workspace;
    this is the recorded side's split, the part of the total each workspace accounts for."""
    from context_compiler import cost_store as cs
    since = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    until = datetime.fromisoformat(end).replace(tzinfo=timezone.utc) + timedelta(days=1)
    spent = sp.spend(conn, sp.WINDOW_PRE, cs.WS_KEY, {"since": since, "until": until},
                     post=sp.WINDOW_POST + " AND m.created_at < %(until)s", join=cs.USAGE_JOIN)
    return [{"workspace_id": ws, "requests": int(s.get("requests") or 0),
             "tokens": int(s.get("input_tokens") or 0) + int(s.get("output_tokens") or 0)
             + int(s.get("cache_read_tokens") or 0) + int(s.get("cache_write_tokens") or 0),
             "cost_usd": float(s.get("cost_usd") or 0.0)} for ws, s in sorted(spent.items())]


def workspace_split(conn: Any, imp: dict, viewer: dict, flt: Optional[dict]) -> dict:
    """The recorded side of an import's period split by workspace and department, for the viewer and filter given. Which
    workspaces and departments a row belongs to, who may see it, the filter and the department roll-up are Rust's answer
    (`view_scopes.row_scopes`); the invoice side has no workspace and is not narrowed."""
    from context_compiler import scoped_rows
    if not imp.get("period_start") or not imp.get("period_end"):
        return {"rows": [], "rollup": None, "options": {"workspaces": [], "departments": []}, "filtered": False}
    rec = recorded_by_workspace(conn, imp["period_start"][:10], imp["period_end"][:10])
    rows = [{"id": r["workspace_id"] or UNATTRIBUTED, "workspaces": [r["workspace_id"]] if r["workspace_id"] else [],
             "sums": {"requests": r["requests"], "tokens": r["tokens"], "cost_usd": r["cost_usd"]}} for r in rec]
    out = scoped_rows.row_scopes(conn, rows, viewer, flt)
    names = {w["id"]: w["name"] for w in scoped_rows.catalog_of(conn)["workspaces"]}
    keep = set(out["rows"]) & (set(out["matches"]) if out["matches"] is not None else set(out["rows"]))
    shown = []
    for r in rec:
        rid = r["workspace_id"] or UNATTRIBUTED
        if rid in keep:
            shown.append({**r, "name": names.get(r["workspace_id"], r["workspace_id"]) if r["workspace_id"] else "Not attributed to a workspace",
                          "scope": out["rows"][rid]})
    return {"rows": shown, "rollup": out["rollup"], "options": out["options"], "filtered": out["matches"] is not None}


def import_file(conn: Any, org: str, provider: str, filename: str, data: bytes, actor: str) -> dict:
    """Parse and store one export. Returns `{import_id, provider, period, rows, ...}`. The file itself is not kept; its
    SHA-256 is, so the same file imported twice is recognised (the second import is refused: `duplicate_import`)."""
    parsed = parse_file(provider, data)
    digest = hashlib.sha256(data).hexdigest()
    if conn.execute("SELECT 1 FROM cc_invoice_imports WHERE org_id = %s AND file_sha256 = %s", (org, digest)).fetchone():
        raise ReconcileError("duplicate_import", 409)
    import_id = "inv_" + uuid.uuid4().hex[:16]
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1][:MAX_NAME]
    conn.execute(
        "INSERT INTO cc_invoice_imports (import_id, org_id, provider, file_name, file_sha256, period_start, period_end, "
        "row_count, rows_skipped, has_tokens, has_cost, imported_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (import_id, org, provider, name, digest, parsed["period_start"], parsed["period_end"], len(parsed["lines"]),
         int(parsed["rows_skipped"]), bool(parsed["has_tokens"]), bool(parsed["has_cost"]), actor[:200]))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO cc_invoice_lines (import_id, org_id, day, model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, cost_usd, has_tokens) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [(import_id, org, l["day"], l["model"], l["input_tokens"], l["output_tokens"], l["cache_read_tokens"],
              l["cache_write_tokens"], l["cost_usd"], l["has_tokens"]) for l in parsed["lines"]])
    return {"import_id": import_id, "provider": provider, "file_name": name, "period_start": parsed["period_start"],
            "period_end": parsed["period_end"], "rows": len(parsed["lines"]), "rows_skipped": parsed["rows_skipped"],
            "has_tokens": parsed["has_tokens"], "has_cost": parsed["has_cost"]}


_IMPORT_COLS = ("import_id", "provider", "file_name", "period_start", "period_end", "row_count", "rows_skipped",
                "has_tokens", "has_cost", "imported_by", "imported_at", "source", "connector_id", "last_pulled_at")


def _import_row(r: Any) -> dict:
    d = dict(zip(_IMPORT_COLS, r))
    for k in ("period_start", "period_end", "imported_at", "last_pulled_at"):
        d[k] = d[k].isoformat() if d[k] is not None else None
    return d


def pulled_import_id(org: str, connector_id: str) -> str:
    """The id of a connector's one standing import (stable, so a pull always lands on the same rows)."""
    return "inv_" + hashlib.sha256(f"{org}|{connector_id}".encode()).hexdigest()[:16]


def upsert_pulled(conn: Any, org: str, provider: str, connector_id: str, lines: list, start: str, end: str, actor: str = "usage-pull") -> dict:
    """Store what a usage pull read: the connector's standing import, keyed (import, day, model). The days of the pulled window
    `[start, end)` are replaced by the lines (a day the provider no longer reports a model for loses that model), so a repeated
    pull of the same window changes nothing. Days outside the window are untouched. Metadata only (days, models, counts, dollars)."""
    import_id = pulled_import_id(org, connector_id)
    name = f"Pulled automatically from {provider}"
    if not lines and not conn.execute("SELECT 1 FROM cc_invoice_imports WHERE import_id = %s", (import_id,)).fetchone():
        return {"import_id": import_id, "rows": 0}  # a quiet window on a connector that never stored anything: no empty import
    conn.execute(
        "INSERT INTO cc_invoice_imports (import_id, org_id, provider, file_name, source, connector_id, imported_by) "
        "VALUES (%s,%s,%s,%s,'pulled',%s,%s) ON CONFLICT (import_id) DO NOTHING", (import_id, org, provider, name, connector_id, actor[:200]))
    conn.execute("DELETE FROM cc_invoice_lines WHERE import_id = %s AND org_id = %s AND day >= %s AND day < %s", (import_id, org, start, end))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO cc_invoice_lines (import_id, org_id, day, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            "cost_usd, has_tokens) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (import_id, day, model) DO UPDATE SET "
            "input_tokens = EXCLUDED.input_tokens, output_tokens = EXCLUDED.output_tokens, cache_read_tokens = EXCLUDED.cache_read_tokens, "
            "cache_write_tokens = EXCLUDED.cache_write_tokens, cost_usd = EXCLUDED.cost_usd, has_tokens = EXCLUDED.has_tokens",
            [(import_id, org, l["day"], l["model"], l["input_tokens"], l["output_tokens"], l["cache_read_tokens"], l["cache_write_tokens"],
              l["cost_usd"], l["has_tokens"]) for l in lines])
    conn.execute(
        "UPDATE cc_invoice_imports i SET period_start = a.d0, period_end = a.d1, row_count = a.n, has_tokens = a.t, has_cost = a.c, "
        "last_pulled_at = NOW() FROM (SELECT MIN(day) d0, MAX(day) d1, COUNT(*) n, COALESCE(BOOL_OR(has_tokens), FALSE) t, "
        "COALESCE(BOOL_OR(cost_usd IS NOT NULL), FALSE) c FROM cc_invoice_lines WHERE import_id = %s) a WHERE i.import_id = %s",
        (import_id, import_id))
    return {"import_id": import_id, "rows": len(lines)}


def list_imports(conn: Any, org: str, limit: int = 50) -> list:
    rows = conn.execute(f"SELECT {', '.join(_IMPORT_COLS)} FROM cc_invoice_imports WHERE org_id = %s "
                        "ORDER BY imported_at DESC LIMIT %s", (org, int(limit))).fetchall()
    return [_import_row(r) for r in rows]


def report(conn: Any, org: str, import_id: str, environ: Optional[dict] = None) -> Optional[dict]:
    """The comparison of one import with what was recorded over its period, decided by Rust; None for an unknown id."""
    r = conn.execute(f"SELECT {', '.join(_IMPORT_COLS)} FROM cc_invoice_imports WHERE org_id = %s AND import_id = %s",
                     (org, import_id)).fetchone()
    if r is None:
        return None
    imp = _import_row(r)
    theirs = [{"day": _day(d), "model": m, "input_tokens": a, "output_tokens": b, "cache_read_tokens": c,
               "cache_write_tokens": e, "cost_usd": cost, "has_tokens": ht}
              for d, m, a, b, c, e, cost, ht in conn.execute(
                  "SELECT day, model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, has_tokens "
                  "FROM cc_invoice_lines WHERE import_id = %s AND org_id = %s ORDER BY day, model", (import_id, org)).fetchall()]
    ours = recorded_lines(conn, imp["period_start"], imp["period_end"]) if theirs else []
    out = op("compare", {"theirs": theirs, "ours": ours, "provider": imp["provider"], **thresholds(environ)})
    out["import"] = imp
    out["price_table"] = "current"  # recorded cost is today's price table applied to recorded tokens (see the method page)
    return out
