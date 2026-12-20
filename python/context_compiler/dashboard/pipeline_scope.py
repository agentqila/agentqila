"""The "Pipeline across runs" graph of the Overview, scoped to a run, a session or one agent.

Nothing here is a second graph: the stage model, counts and colours are `trace.build_graph` over the same statements
(`server.STAGE_*_SQL`) the Overview reads, narrowed by the per-run predicate `server.SCOPE_RUNS_WHERE`
(`Database.query_pipeline_graph` / `query_fired`). The run set is decided by the Rust core (`pipeline_scope` action of
`application_config`: canonical ids, de-duplicated, capped, and the empty state with its reason); this module only
resolves who the runs are (the caller's visible runs for a run / session scope, the workspace's run facts for an agent)
and marshals the answer.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

#: Selectable ranges of a scoped graph: hours back from now, or the whole life of the scope (None).
RANGES = {"24h": 24, "7d": 168, "30d": 720, "all": None}
_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)
FIRED_LIMIT = 200


def since_for(rng: str) -> datetime:
    hours = RANGES[rng]
    return _EPOCH if hours is None else datetime.now(timezone.utc) - timedelta(hours=hours)


def decide(run_ids: list) -> dict:
    """The Rust core's decision for a scope's runs: `{run_ids, total, truncated, state, reason}`."""
    from context_compiler import embedded_core
    out = embedded_core.handle("application_config", action="pipeline_scope", input={"run_ids": [str(r) for r in run_ids]})
    if out.get("ok") is not True:
        raise RuntimeError("pipeline_scope_unavailable")
    return out


def agent_run_ids(conn, workspace: str, agent: str, application: Optional[str] = None) -> list:
    """The runs one agent took part in inside one workspace (cc_run_agents, the registry's run facts), newest first."""
    app = "" if not application else " AND g.application_id = %s"
    args = (workspace, agent) + (() if not application else (application,))
    rows = conn.execute("SELECT g.run_id FROM cc_run_agents g LEFT JOIN cc_runs r ON r.run_id = g.run_id "
                        "WHERE g.workspace_id = %s AND g.agent_name = %s" + app +
                        " ORDER BY r.started_at DESC NULLS LAST, g.run_id LIMIT 100000", args).fetchall()
    return [str(r[0]) for r in rows]


def graph_doc(db, kind: str, run_ids: list, rng: str) -> dict:
    """GET .../pipeline-graph: the graph of the scope's runs in the range, with what the scope is. `graph.requests == 0`
    is the honest empty state (the runs exist, nothing was traced in the range)."""
    d = decide(run_ids)
    since = since_for(rng)
    scope = {"kind": kind, "runs": d["total"], "truncated": d["truncated"], "state": d["state"], "reason": d["reason"]}
    if d["state"] == "empty":
        return {"scope": scope, "range": rng, "since": since.isoformat(), "graph": None}
    return {"scope": scope, "range": rng, "since": since.isoformat(), "graph": db.query_pipeline_graph(d["run_ids"], since)}


def fired_doc(db, run_ids: list, component: str, actions: list, rng: str, limit: int = FIRED_LIMIT) -> dict:
    """GET .../pipeline-fired: where one stage acted inside the scope (the shape of /api/trace/fired)."""
    d = decide(run_ids)
    since = since_for(rng)
    if d["state"] == "empty":
        return {"component": component, "actions": actions, "since": since.isoformat(), "requests": [], "runs": [],
                "unattributed": 0, "truncated": False, "summary": None}
    out = db.query_fired(component, actions, since, limit, run_ids=d["run_ids"])
    return {"component": component, "actions": actions, "since": since.isoformat(), **out}
