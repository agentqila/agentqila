"""`agentqila models list | test | explain`: the model connections and the role bindings in force, from the terminal.

Read-only except `test`, which makes the one content-free request (a synthetic word) to the connection's own endpoint. The
bindings shown are the ones the existing settings produce (environment variables and defaults seen by this process) plus, when
CC_METRICS_DSN points at a dashboard database, the stored connections. Rust decides everything shown (`cc-models`)."""
from __future__ import annotations

import json
import os
import sys
from typing import Optional

from context_compiler import models_store as ms

ROLES = ("upstream", "judge", "compressor", "classifier", "router", "embedder", "shadow")
SHORT = {"judge": "settings:judge", "classifier": "settings:clarity", "upstream": "settings:upstream"}


def _stored_connections() -> tuple:
    """(rows, note): the stored connections of the dashboard database when one is configured, else ([], why not)."""
    dsn = (os.environ.get("CC_METRICS_DSN") or "").strip()
    if not dsn:
        return [], "no database configured (CC_METRICS_DSN): showing the settings only"
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=3) as c:
            rows = [ms._row(ms.CONN_COLS, r) for r in c.execute(f"SELECT {', '.join(ms.CONN_COLS)} FROM cc_model_connections ORDER BY name").fetchall()]
            c.rollback()
        return rows, ""
    except Exception as e:
        return [], f"the database could not be read ({type(e).__name__}): showing the settings only"


def _policy(content: str) -> dict:
    return {"content_policy": content, "redaction_available": True}


def _row_of(conn: dict) -> dict:
    """A setting-derived connection as a stored-row shape."""
    return {"name": conn["name"], "provider": conn["provider"], "endpoint": conn["endpoint"], "credential_ref": conn["credential"],
            "data_class": conn["data_class"], "content_allowed": conn.get("content_allowed", "none"), "models": conn["models"],
            "cost_table": conn["cost_table"], "settings": {}, "enabled": True}


def models_cli(command: str, name: Optional[str] = None, as_json: bool = False, content: str = "metadata_only", model: str = "", out=None) -> int:
    out = out or sys.stdout
    values, sources = ms.settings_values(os.environ)
    eff = ms.effective(values, sources, _policy(content))
    conns = {c["connection_id"]: c for c in eff["connections"]}
    if command == "list":
        stored, note = _stored_connections()
        rows = []
        for b in eff["bindings"]:
            c = conns[b["connection_id"]]
            rows.append({"role": b["role"], "model": b["model"] or "(per request)", "connection": c["name"], "provider": c["provider"], "data_class": c["data_class"],
                         "handling": b["handling"], "active": b["active"], "from": b["source"]["kind"]})
        for r in eff["unmapped_roles"]:
            rows.append({"role": r, "model": "", "connection": "(not configured)", "provider": "", "data_class": "", "handling": "", "active": False, "from": "none"})
        if as_json:
            print(json.dumps({"roles": rows, "stored_connections": [ms.public(r) for r in stored], "note": note}, indent=2, default=str), file=out)
            return 0
        print("Model roles in force (from existing settings; these still win):", file=out)
        for r in rows:
            print(f"  {r['role']:<11} {r['model'][:44]:<44} {r['connection']:<34} {r['data_class'].replace('_', ' '):<12} {'on' if r['active'] else 'off'}", file=out)
        print("\nStored connections:" if stored else f"\nStored connections: none ({note or 'add one on the Model connections page'})", file=out)
        for r in stored:
            print(f"  {r['name']:<24} {r['provider']:<18} {r['data_class'].replace('_', ' '):<12} {r['endpoint'] or '(default endpoint)'}", file=out)
        return 0
    if command == "explain":
        if name not in ROLES:
            print(f"unknown role '{name}'; one of: {', '.join(ROLES)}", file=sys.stderr)
            return 2
        b = next((x for x in eff["bindings"] if x["role"] == name), {"role": name})
        e = ms.op("explain", {"binding": b, "connection": conns.get(b.get("connection_id", ""), {}), "policy": _policy(content)})
        if as_json:
            print(json.dumps(e, indent=2), file=out)
        else:
            for line in e["lines"]:
                print(line, file=out)
            print(f"(assuming the scope's content policy is '{content.replace('_', ' ')}'; pass --content to change)", file=out)
        return 0
    if command == "test":
        stored, _ = _stored_connections()
        by_name = {r["name"]: r for r in stored}
        by_name.update({r["connection_id"]: r for r in stored})
        key = SHORT.get(name or "", name or "")
        if key in conns:
            row = _row_of(conns[key])
        elif key in by_name:
            row = by_name[key]
        else:
            print(f"no connection '{name}'. Try: {', '.join(sorted(set(SHORT) | {r['name'] for r in stored}))}", file=sys.stderr)
            return 2
        m = model or (row["models"][0] if row["models"] else "")
        if not row["endpoint"] and row["provider"] in ("openai_compatible",):
            print("this connection has no endpoint yet", file=sys.stderr)
            return 2
        res = ms.run_test(row, m)
        if as_json:
            print(json.dumps(res, indent=2), file=out)
        else:
            print(f"{'OK' if res.get('ok') else 'FAILED'}: {res.get('message', '')}  [{res.get('error_class')}, {res.get('latency_bucket') or 'no timing'}]", file=out)
        return 0 if res.get("ok") else 1
    return 2
