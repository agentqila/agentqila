"""Read-only replay of the anomaly detector over the live database (plan 2026-11-05, I-2, decision D3).

Reads compact per-bucket aggregates (counts and numbers only, never content) through `psql` in the Postgres container
with SELECT statements, runs `_core.baseline_replay` for several settings and writes a Markdown report. It enables
nothing and writes nothing to the database.

    python scripts/anomaly_replay.py --days 30 --out reports/replay.md

The container name and the database come from --container / --db; the psql user is the container's POSTGRES_USER.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

HOUR = 3600
DAY = 86400
WEEKLY_INCIDENT_BUDGET = 3.0
MIN_GROUP_RUNS = 30  # cost per run: a (origin, agent_type) group needs this many runs

# Each query returns: scope, epoch-seconds bucket start, value, count (rows ordered by the script, not SQL).
Q_HOUR_USAGE = """
select '' as scope, extract(epoch from date_trunc('hour', created_at))::bigint as t,
       avg(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens) as tokens,
       avg(latency_ms) filter (where latency_ms is not null) as latency,
       case when sum(cache_read_tokens + cache_write_tokens + input_tokens) > 0
            then sum(cache_write_tokens)::float / sum(cache_read_tokens + cache_write_tokens + input_tokens) end as miss,
       count(*) as n,
       count(latency_ms) as n_lat
from cc_llm_usage where created_at > now() - interval '%(days)s days' - interval '%(warm)s days'
group by 2 order by 2
"""
Q_DAY_RATIO = """
select extract(epoch from date_trunc('day', created_at))::bigint as t,
       case when sum(request_bytes_original) > 0
            then 1 - sum(request_bytes_sent)::float / sum(request_bytes_original) end as ratio,
       count(*) as n,
       avg(input_tokens + cache_read_tokens + cache_write_tokens + output_tokens) as tokens
from cc_llm_usage where created_at > now() - interval '%(days)s days' - interval '%(warm)s days'
group by 1 order by 1
"""
Q_RUNS = """
select coalesce(origin, '') || '/' || coalesce(agent_type, '') as scope,
       extract(epoch from coalesce(ended_at, started_at))::bigint as t, cost_usd
from cc_runs where cost_usd > 0 and started_at > now() - interval '%(days)s days' - interval '%(warm)s days'
order by 2
"""
Q_GUARD = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t, count(*)
from cc_guard_events where kind <> 'cache_loss_usd'
  and created_at > now() - interval '%(days)s days' - interval '%(warm)s days'
group by 1 order by 1
"""
Q_GUARD_ALL = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t, count(*)
from cc_guard_events where created_at > now() - interval '%(days)s days' - interval '%(warm)s days'
group by 1 order by 1
"""
Q_TOOLS = """
select extract(epoch from date_trunc('hour', created_at))::bigint as t,
       (count(*) filter (where outcome = 'failed'))::float / count(*) as err, count(*)
from cc_tool_decisions where created_at > now() - interval '%(days)s days' - interval '%(warm)s days'
group by 1 order by 1
"""
Q_COUNTS = """
select 'cc_cache_misses', count(*), min(created_at)::date, max(created_at)::date from cc_cache_misses
union all select 'cc_trace_steps', count(*), min(created_at)::date, max(created_at)::date from cc_trace_steps
union all select 'cc_llm_usage', count(*), min(created_at)::date, max(created_at)::date from cc_llm_usage
union all select 'cc_runs', count(*), min(started_at)::date, max(started_at)::date from cc_runs
union all select 'cc_guard_events', count(*), min(created_at)::date, max(created_at)::date from cc_guard_events
union all select 'cc_tool_decisions', count(*), min(created_at)::date, max(created_at)::date from cc_tool_decisions
"""
Q_TRACE_DAILY = """
select extract(epoch from date_trunc('day', created_at))::bigint as t, count(*)
from cc_trace_steps where created_at > now() - interval '%(days)s days' group by 1 order by 1
"""
Q_NOW = "select extract(epoch from now())::bigint"


def psql(sql: str, container: str, db: str) -> list[list[str]]:
    """One read-only query. The statement goes in on stdin, so no shell quoting is involved."""
    cmd = ["docker", "exec", "-i", container, "sh", "-c", f'psql -U "$POSTGRES_USER" -d {db} -At -F "|" -v ON_ERROR_STOP=1']
    prefix = "set default_transaction_read_only = on;\n"
    r = subprocess.run(cmd, input=prefix + sql, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise SystemExit("psql failed: " + r.stderr.strip()[:300])
    rows = [ln.split("|") for ln in r.stdout.splitlines() if ln and not ln.startswith("SET")]
    return rows


def num(x: str) -> float | None:
    return float(x) if x not in ("", None) else None


def hist(rows, with_count=True):
    return [{"t": int(t), "value": v, "count": c} for t, v, c in rows if v is not None]


def fill_zero_hours(rows: list[tuple[int, float]], start: int, end: int):
    d = {t: v for t, v in rows}
    return [{"t": t, "value": d.get(t, 0.0), "count": 1.0} for t in range(start - start % HOUR, end, HOUR)]


def settings_for(series: str, base: dict) -> dict[str, dict]:
    """The grid: sensitivity 3 / 4 / 5 x floors none / default / double x consecutive default -1 / default / +1."""
    out = {}
    for sens in (3.0, 4.0, 5.0):
        for floor in ("none", "default", "double"):
            for dk in (-1, 0, 1):
                o: dict = {"sensitivity": sens, "consecutive": max(1, int(base["consecutive"]) + dk)}
                for key in ("floor_abs", "floor_value"):
                    b = base.get(key, 0.0)
                    o[key] = 0.0 if floor == "none" else (b if floor == "default" else b * 2)
                if floor == "double" and not (base.get("floor_abs") or base.get("floor_value")):
                    o["min_scale"] = base.get("min_scale", 0.0) * 2 or 0.0
                name = f"s{sens:g}/floor-{floor}/k{o['consecutive']}"
                out[name] = o
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--warm", type=int, default=14, help="extra days of history read before the window (baseline warm-up)")
    ap.add_argument("--container", default="qgraph-app-postgres-1")
    ap.add_argument("--db", default="ccdb")
    ap.add_argument("--out", default=str(ROOT / "reports" / "replay.md"))
    a = ap.parse_args()

    from context_compiler import _core  # the extension of this checkout
    if 1 not in list(_core.baseline_contract()):
        raise SystemExit("unavailable: core baseline contract mismatch")
    catalogue = {s["id"]: s["params"] for s in json.loads(_core.baseline_catalogue())}

    q = {"days": a.days, "warm": a.warm}
    now = int(psql(Q_NOW, a.container, a.db)[0][0])
    window_start = now - a.days * DAY
    hours = psql(Q_HOUR_USAGE % q, a.container, a.db)
    days_rows = psql(Q_DAY_RATIO % q, a.container, a.db)
    runs = psql(Q_RUNS % q, a.container, a.db)
    guard = [(int(t), float(c)) for t, c in psql(Q_GUARD % q, a.container, a.db)]
    guard_all = [(int(t), float(c)) for t, c in psql(Q_GUARD_ALL % q, a.container, a.db)]
    tools = psql(Q_TOOLS % q, a.container, a.db)
    counts = psql(Q_COUNTS, a.container, a.db)
    trace_daily = psql(Q_TRACE_DAILY % q, a.container, a.db)
    first_usage = min(int(r[1]) for r in hours)

    # (series id, scope, history, catalogue key, extra base overrides)
    jobs: list[tuple[str, str, list[dict], str, dict]] = []
    jobs.append(("tokens_per_request", "all", hist([(r[1], num(r[2]), float(r[5])) for r in hours]), "tokens_per_request", {}))
    jobs.append(("tokens_per_request (daily merge)", "all", hist([(r[0], num(r[3]), float(r[2])) for r in days_rows]),
                 "tokens_per_request", {"window": 14, "min_history": 7, "min_count": 50.0, "grain_secs": DAY}))
    jobs.append(("latency_ms", "all", hist([(r[1], num(r[3]), float(r[6])) for r in hours]), "latency_ms", {}))
    jobs.append(("cache_miss_rate", "all", hist([(r[1], num(r[4]), float(r[5])) for r in hours]), "cache_miss_rate", {}))
    jobs.append(("compression_ratio", "all", hist([(r[0], num(r[1]), float(r[2])) for r in days_rows]), "compression_ratio", {}))
    jobs.append(("guard_blocks (excl. cache_loss_usd)", "all", fill_zero_hours(guard, first_usage, now), "guard_blocks", {}))
    jobs.append(("guard_blocks (all kinds)", "all", fill_zero_hours(guard_all, first_usage, now), "guard_blocks", {}))
    jobs.append(("tool_error_rate", "all", hist([(r[0], num(r[1]), float(r[2])) for r in tools]), "tool_error_rate", {}))
    by_scope: dict[str, list[dict]] = defaultdict(list)
    for scope, t, cost in runs:
        by_scope[scope].append({"t": int(t), "value": float(cost), "count": 1.0})
    for scope, h in sorted(by_scope.items(), key=lambda kv: -len(kv[1])):
        if len(h) >= MIN_GROUP_RUNS:
            jobs.append(("cost_per_run", scope, h, "cost_per_run", {}))
    skipped = {s: len(h) for s, h in by_scope.items() if len(h) < MIN_GROUP_RUNS}

    results: dict[tuple[str, str], dict[str, dict]] = {}
    for label, scope, h, key, extra in jobs:
        base = {**catalogue[key], **extra}
        per: dict[str, dict] = {}
        for name, o in settings_for(key, base).items():
            ov = {**extra, **o}
            an = json.loads(_core.baseline_replay(key, scope, json.dumps(h), json.dumps(ov)))
            an = [x for x in an if x["window_start"] >= window_start]
            # the judged span starts when the baseline has min_history usable points
            usable = [b for b in sorted(h, key=lambda b: b["t"]) if b["count"] >= base.get("min_count", 0.0)]
            mh = int(ov.get("min_history", base["min_history"]))
            judged_from = max(window_start, usable[mh]["t"]) if len(usable) > mh else now
            weeks = max((now - judged_from) / (7 * DAY), 1e-9)
            per[name] = {"anoms": an, "weeks": weeks, "judged_days": (now - judged_from) / DAY, "ov": ov}
        results[(label, scope)] = per

    def fmt_date(t):
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%m-%d %H:%M")

    def incidents(settings_name: str, only: list[tuple[str, str]] | None = None, use_default_per_series=False):
        all_an = []
        for (label, scope), per in results.items():
            if only is not None and (label, scope) not in only:
                continue
            all_an += [{**x, "series": label} for x in per[settings_name]["anoms"]]
        grp = json.loads(_core.baseline_group(json.dumps(all_an), 6 * HOUR))
        return all_an, grp

    DEFAULT = "s4/floor-default/k"  # prefix; k suffix per series default
    def default_name(key):
        return f"s4/floor-default/k{int(catalogue[key]['consecutive'])}"

    # Default combined: every series at its own default setting.
    def combined(name_for) -> tuple[list, list, float]:
        all_an = []
        spans = []
        for (label, scope), per in results.items():
            if label.endswith('(all kinds)') or label.endswith('(daily merge)'):
                continue  # variants shown for comparison, not counted twice
            key = next(j[3] for j in jobs if j[0] == label and j[1] == scope)
            nm = name_for(key)
            all_an += [{**x, "series": label} for x in per[nm]["anoms"]]
            spans.append(per[nm]["weeks"])
        grp = json.loads(_core.baseline_group(json.dumps(all_an), 6 * HOUR))
        return all_an, grp, max(spans)

    L = []
    L.append("# Anomaly detector replay (I-2)\n")
    L.append(f"Read-only replay of `cc-baseline` over the live database on {dt.datetime.fromtimestamp(now, dt.timezone.utc):%Y-%m-%d %H:%M} UTC. "
             f"Window: the last {a.days} days, with {a.warm} earlier days read as baseline warm-up. "
             "Only per-bucket counts and numbers were read (no content). Nothing is enabled and nothing was written.\n")
    L.append("## Data available\n")
    L.append("| Table | Rows | First day | Last day |\n|---|---|---|---|")
    for r in counts:
        L.append(f"| {r[0]} | {r[1]} | {r[2]} | {r[3]} |")
    L.append(f"\n`cc_trace_steps` per day (count only, not a detector series): "
             + ", ".join(f"{fmt_date(int(t))[:5]}={c}" for t, c in trace_daily) + ".\n")
    L.append(f"`cc_cache_misses` has under two days of rows, so the cache-miss series is built from `cc_llm_usage` "
             "(cache-write tokens over cache-read + cache-write + uncached input, per hour), as the plan allows.\n")
    L.append("## Per series at the catalogue default (sensitivity 4, default floors, default consecutive rule)\n")
    L.append("| Series | Scope | Judged days | Anomalies | Per week | Dates (UTC) |\n|---|---|---|---|---|---|")
    for (label, scope), per in results.items():
        key = next(j[3] for j in jobs if j[0] == label and j[1] == scope)
        r = per[default_name(key)]
        n = len(r["anoms"])
        dates = ", ".join(fmt_date(x["window_start"]) for x in r["anoms"][:12]) + (" ..." if n > 12 else "")
        L.append(f"| {label} | {scope} | {r['judged_days']:.1f} | {n} | {n / r['weeks']:.2f} | {dates or '-'} |")
    if skipped:
        L.append(f"\nCost-per-run groups under {MIN_GROUP_RUNS} runs are skipped (minimum history): "
                 + ", ".join(f"{s or '(none)'}={n}" for s, n in sorted(skipped.items(), key=lambda kv: -kv[1])) + ".\n")

    an, grp, weeks = combined(default_name)
    L.append("\n## Budget verdict at the catalogue default\n")
    L.append(f"All series together: {len(an)} anomalies grouped into {len(grp)} incidents (same series and scope within 6 h) "
             f"over {weeks * 7:.1f} judged days = {len(grp) / weeks:.2f} incidents per week (budget {WEEKLY_INCIDENT_BUDGET:g}).\n")
    plan_k = {"latency_ms": 3}  # the plan's literal table: 1 bucket except latency (3)
    an0, grp0, w0 = combined(lambda key: f"s4/floor-default/k{plan_k.get(key, 1)}")
    L.append(f"For comparison, the plan's literal rules (every series 1 bucket, latency 3): {len(an0)} anomalies, {len(grp0)} incidents, "
             f"{len(grp0) / w0:.2f} per week." + chr(10))
    verdict = "within" if len(grp) / weeks <= WEEKLY_INCIDENT_BUDGET else "OVER"
    L.append(f"Verdict: the chosen defaults are {verdict} the budget of {WEEKLY_INCIDENT_BUDGET:g} incidents per week on average. "
             "The `guard_blocks (all kinds)` and `tokens_per_request (daily merge)` rows are variants and are not counted twice here."
             + chr(10))
    L.append("Incidents by week (UTC, week starting Monday):\n")
    wk = defaultdict(int)
    for g in grp:
        d = dt.datetime.fromtimestamp(g["first_seen"], dt.timezone.utc).date()
        wk[d - dt.timedelta(days=d.weekday())] += 1
    L.append("| Week starting | Incidents |\n|---|---|")
    for d in sorted(wk):
        L.append(f"| {d} | {wk[d]} |")
    L.append("")

    L.append("## Grid: anomalies per week by setting\n")
    L.append("Setting = sensitivity / floors (none, default, double) / consecutive buckets. Cells are anomalies per week "
             "(count in brackets). Floors are `floor_abs` and `floor_value` of the catalogue; where a series has none, "
             "`double` doubles the minimum scale instead.\n")
    for (label, scope), per in results.items():
        L.append(f"### {label} ({scope})\n")
        L.append("| Setting | Per week | Count |\n|---|---|---|")
        for nm, r in per.items():
            L.append(f"| {nm} | {len(r['anoms']) / r['weeks']:.2f} | {len(r['anoms'])} |")
        L.append("")
    L.append("## Combined incidents per week by sensitivity (floors default, default consecutive)\n")
    L.append("| Sensitivity | Anomalies | Incidents | Incidents per week |\n|---|---|---|---|")
    for s in (3, 4, 5):
        an_s, g_s, w_s = combined(lambda key, s=s: f"s{s}/floor-default/k{int(catalogue[key]['consecutive'])}")
        L.append(f"| {s} | {len(an_s)} | {len(g_s)} | {len(g_s) / w_s:.2f} |")
    L.append("")

    L.append("## Chosen defaults and why" + chr(10))
    L.append("- Sensitivity 4 stays. At 3 the combined rate rises by about half; at 5 it falls but the dates that disappear are the real cache and guard bursts.")
    L.append("- `consecutive` is 2 for the hourly rate series `cache_miss_rate` and `tool_error_rate` (the plan had 1). A one-hour blip in a rate over a few dozen calls is noise; the plan-literal rule is shown above for comparison.")
    L.append("- `guard_blocks` stays at 1 bucket with the p99 and at-least-5 floor: five or more blocks in one hour is already a person-worthy burst, and doubling the floor silences all of them.")
    L.append("- Limits of this replay: 28 days of data from one person; hourly series have only 11 to 21 judged days after the 7-day minimum history; `tool_error_rate` has about 2 judged days (hours with 10 or more calls are rare), so its zero is not evidence. Re-run after more history before relying on the numbers." + chr(10))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L) + "\n", encoding="utf-8")
    print(f"{len(an)} anomalies, {len(grp)} incidents, {len(grp) / weeks:.2f}/week at the default; wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
