"""The scaling scenarios G1-G10 (C3 R3 Task 13) and the deployment they run on.

A `Deployment` is one scratch database (fresh per run, never ccdb) seeded by `world.build`, the fake provider, the
fault relay in front of Postgres, k proxy replicas (through the relay) behind the round-robin balancer, and
optionally n dashboards (directly on the database) behind a second balancer. Every scenario takes a deployment and
returns what it measured; the `gate_*` functions turn measurements into `report.Gate`s with the value, the
threshold and how the value was measured (the `method` text is the reviewer's description of each gate).

Clocks: request timing and the fake provider's times are `time.perf_counter` in this process; quota windows use the
wall clock (`time.time`, the proxies' window clock on the same machine)."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import fake_provider, loadgen, replicas, world as world_mod
from .fault_relay import FaultRelay
from .report import Gate
from .rr_balancer import PIN_HEADER, RRBalancer

#: The status codes a client may see while the database link is cut (docs/deployment/scale-out.md, section 3a and
#: the refusal codes): served, access fail-closed 503s, single-use 503, budget / quota answers, tool refusals.
DOCUMENTED_OUTAGE = {(200, ""), (503, "attribution_unavailable"), (503, "tool_policy_unavailable"),
                     (503, "policy_unavailable"), (503, "replica_not_ready"), (503, "budget_unavailable"),
                     (503, "workspace_quota_unavailable"), (429, "workspace_quota"), (400, "budget_exhausted"),
                     (403, "tool_not_permitted")}
G7_GATED = ("cc_telemetry", "cc_content")
G7_REPORTED = ("cc_llm_usage", "cc_spans", "cc_runs", "cc_checkpoint_seen", "cc_checkpoint_pins")


# ── the database ──────────────────────────────────────────────────────────────────────────────────────────────────

def refuses_ccdb(dsn: str) -> bool:
    import os
    from psycopg.conninfo import conninfo_to_dict
    try:
        name = conninfo_to_dict(dsn).get("dbname") or os.environ.get("PGDATABASE", "")
    except Exception:  # noqa: BLE001
        return False
    return name == "ccdb"


def create_db(base: str, prefix: str) -> tuple:
    import psycopg
    from psycopg.conninfo import make_conninfo
    name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    assert name != "ccdb"
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    return name, make_conninfo(base, dbname=name)


def drop_db(base: str, name: str) -> None:
    import psycopg
    with psycopg.connect(base, autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


# ── the deployment ────────────────────────────────────────────────────────────────────────────────────────────────

class Deployment:
    def __init__(self, base_dsn: str, label: str, k: int, state_dir: Path, *, shared: bool = True,
                 dashboards: int = 0, out: Callable = print):
        self.base_dsn, self.label, self.k, self.shared, self.n_dash, self.out = base_dsn, label, k, shared, \
            dashboards, out
        self.root_state = Path(state_dir)  # the run's throwaway state: the users file and secret the world wrote
        self.state_dir = self.root_state / label
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_name: Optional[str] = None
        self.world: Optional[world_mod.World] = None
        self.provider: Optional[fake_provider.FakeProvider] = None
        self.relay: Optional[FaultRelay] = None
        self.replicas: Optional[replicas.ReplicaSet] = None
        self.balancer: Optional[RRBalancer] = None
        self.dashboards: Optional[replicas.DashboardSet] = None
        self.dash_balancer: Optional[RRBalancer] = None

    def __enter__(self) -> "Deployment":
        try:
            self.db_name, dsn = create_db(self.base_dsn, f"cc_scale_{self.label}")
            self.world = world_mod.build(dsn, out=self.out)
            self.provider = fake_provider.FakeProvider().start()
            self.relay = FaultRelay.for_dsn(dsn)
            t0 = time.monotonic()
            self.replicas = replicas.ReplicaSet(self.k, self.relay.dsn(dsn), self.provider.url, self.state_dir,
                                                shared=self.shared).start()
            self.balancer = RRBalancer(self.replicas.upstreams()).start()
            self.out(f"{self.label}: {self.k} replica(s) ready in {time.monotonic() - t0:.1f} s "
                     f"(shared state {'on' if self.shared else 'OFF'}) behind {self.balancer.url}")
            if self.n_dash:
                self.dashboards = replicas.DashboardSet(self.n_dash, dsn, self.root_state).start()
                self.dash_balancer = RRBalancer(self.dashboards.upstreams()).start()
                self.out(f"{self.label}: {self.n_dash} dashboard(s) behind {self.dash_balancer.url}")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *exc) -> None:
        for stop in (lambda: self.dash_balancer.stop(), lambda: self.dashboards.stop(),
                     lambda: self.balancer.stop(), lambda: self.replicas.stop(), lambda: self.relay.close(),
                     lambda: self.provider.stop(), lambda: self.world.close()):
            try:
                stop()
            except AttributeError:
                pass
            except Exception as e:  # noqa: BLE001
                self.out(f"{self.label}: teardown {type(e).__name__}")
        if self.db_name:
            try:
                drop_db(self.base_dsn, self.db_name)
            except Exception as e:  # noqa: BLE001
                self.out(f"{self.label}: could not drop {self.db_name}: {type(e).__name__}")

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        return self.balancer.port

    @property
    def dash_url(self) -> str:
        return self.dash_balancer.url if self.dash_balancer else ""

    def names(self) -> list:
        return [r.name for r in self.replicas.replicas]

    def modes(self) -> dict:
        """{replica: /__cc_status.scale.mode} ("shared" / "unshared"; None when not readable)."""
        return {r.name: (r.status().get("scale") or {}).get("mode") for r in self.replicas.replicas}

    def tails(self) -> str:
        return "\n".join(f"--- {r.name}\n{r.tail(15)}" for r in self.replicas.replicas)


def _post_sync(dep: Deployment, req: loadgen.Req, creds: dict, timeout: float = 30.0) -> loadgen.Result:
    drv = loadgen.Driver(dep.host, dep.port, lambda _r: creds, timeout)
    return asyncio.run(drv.one(req))


def _pinned(req: loadgen.Req, i: int) -> loadgen.Req:
    req.headers[PIN_HEADER] = str(i)
    return req


# ── G1 / G7 / G9: the decision corpus ─────────────────────────────────────────────────────────────────────────────

@dataclass
class CorpusRun:
    label: str
    k: int
    rows: dict              # request id -> (status, reason, forwarded sha256 or None)
    results: dict           # request id -> loadgen.Result
    provider: dict          # request id -> fake_provider.Record
    seconds: float
    per_replica: dict
    unkeyed: int
    duplicates: int
    counts: dict = field(default_factory=dict)  # G7 table row counts after the corpus


def pin_oversized(req: loadgen.Req) -> loadgen.Req:
    """G10 (fix round 1, I1): an `oversized` conversation's first two turns (the output arrives in turn 1) go to
    replica 0 and every later turn (the task has changed) to replica 1, so the turns after the change are always
    served by a replica that did not compile the output itself: only the shared checkpoint (write-through /
    read-through) gives them the k = 1 bytes. Used in both k > 1 runs; the pin header is not part of the body."""
    if req.kind == "oversized":
        req.headers[PIN_HEADER] = "0" if req.turn <= 1 else "1"
    return req


def run_corpus(dep: Deployment, plan: loadgen.Plan, rate: float = loadgen.RATE) -> CorpusRun:
    dep.provider.reset()
    before = dep.balancer.counts()
    t0 = time.perf_counter()
    decorate = pin_oversized if dep.k > 1 else None
    drv = asyncio.run(loadgen.run_lanes(plan, dep.host, dep.port, dep.world.creds, rate, decorate=decorate))
    seconds = time.perf_counter() - t0
    after = dep.balancer.counts()
    results = {r.id: r for r in drv.results}
    prov = {}
    rows = {}
    for rid, r in results.items():
        rec = dep.provider.get(rid)
        if rec is not None:
            prov[rid] = rec
        rows[rid] = (r.status, r.reason, rec.digest if rec is not None else None)
    run = CorpusRun(dep.label, dep.k, rows, results, prov, seconds,
                    {n: after[n] - before.get(n, 0) for n in after}, dep.provider.unkeyed, dep.provider.duplicates)
    dep.out(f"{dep.label}: corpus {len(rows)} requests in {seconds:.1f} s "
            f"({len(rows) / max(seconds, 1e-9):.1f}/s), {len(prov)} forwarded, per replica {run.per_replica}")
    return run


def compare_corpus(base: CorpusRun, other: CorpusRun) -> dict:
    ids = sorted(set(base.rows) | set(other.rows))
    diff = [i for i in ids if base.rows.get(i) != other.rows.get(i)]
    by_kind: dict = {}
    for i in diff:
        r = base.results.get(i) or other.results.get(i)
        k = r.kind if r else "?"
        by_kind[k] = by_kind.get(k, 0) + 1
    errors = [i for i in ids if (other.results.get(i) is None or other.results[i].status in (0, 502)
                                  or other.results[i].reason.startswith("transport:"))]
    real = [i for i in diff if i not in errors and i in base.results]
    pinned = [i for i in real if base.results[i].kind == "oversized"
              and base.results[i].id in other.results]
    return {"requests": len(ids), "equal": len(ids) - len(diff), "fraction": (len(ids) - len(diff)) / max(1, len(ids)),
            "errors": len(errors), "decision_or_byte_mismatches": len(real), "pinned_oversized_mismatches": len(pinned),
            "complete": len(other.results) == len(base.results) == len(ids),
            "forwarded": sum(1 for v in base.rows.values() if v[2] is not None),
            "refused": sum(1 for v in base.rows.values() if v[0] != 200),
            "mismatch_by_kind": by_kind,
            "mismatches": [{"id": i, "k1": base.rows.get(i), "other": other.rows.get(i)} for i in diff[:10]]}


def gate_g1(cmp: dict, k: int, base: CorpusRun, other: Optional[CorpusRun] = None) -> Gate:
    runs = [base] + ([other] if other is not None else [])
    ok = (cmp["fraction"] == 1.0 and cmp["requests"] >= loadgen.TOTAL
          and all(r.unkeyed == 0 and r.duplicates == 0 for r in runs))
    return Gate("G1", f"decision corpus, k = {k} equals k = 1 per request", round(cmp["fraction"], 6),
                "100 % equal over >= 3,000 requests", ok,
                "the seeded corpus (loadgen.plan_corpus) through the round-robin balancer at k = 1 and at k = "
                f"{k}, each on a fresh database seeded identically; per request id the triple (HTTP status, refusal "
                "code read from the client's reply body, SHA-256 of the body bytes the fake provider received, or "
                "none when not forwarded) must be equal; the provider keys bodies by the forwarded x-scale-req "
                "header (unkeyed bodies fail the gate)",
                detail={**cmp, "unkeyed": [r.unkeyed for r in runs], "duplicates": [r.duplicates for r in runs]})


def writethrough_late(dep: Deployment) -> int:
    """Late checkpoint write-throughs summed over the replicas (/__cc_status.scale.checkpoint_sync): each is a seen-book
    write that missed its 250 ms wait, the one documented way a second replica can record a piece again."""
    total = 0
    for r in dep.replicas.replicas:
        try:
            total += int(((r.status().get("scale") or {}).get("checkpoint_sync") or {}).get("writethrough_late") or 0)
        except Exception:  # noqa: BLE001 - an unreadable status counts as no allowance
            pass
    return total


def replica_sync_counters(dep: Deployment) -> dict:
    """Per replica: the checkpoint sync counters and the load / flush error counts (a G7 or G1 failure's evidence: a
    read that went cold or a write that failed shows here even when `writethrough_late` is 0)."""
    out = {}
    for r in dep.replicas.replicas:
        try:
            st = r.status()
            ck = st.get("checkpoint") or {}
            out[r.name] = {"sync": (st.get("scale") or {}).get("checkpoint_sync"),
                           **{k: ck.get(k) for k in ("load_errors", "flush_errors", "seen_invalid") if k in ck}}
        except Exception:  # noqa: BLE001
            out[r.name] = None
    return out


def table_counts(dep: Deployment, settle_s: float = 3.0, timeout: float = 60.0) -> dict:
    """Row counts of the G7 tables once they stop changing (the sinks' and flushers' writes are in)."""
    tables = G7_GATED + G7_REPORTED
    time.sleep(settle_s)
    last, end = None, time.monotonic() + timeout
    while time.monotonic() < end:
        with dep.world.connect() as c:
            now = {}
            for t in tables:
                ok = c.execute("SELECT to_regclass(%s)", (t,)).fetchone()[0]
                now[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] if ok else None
        if now == last:
            return {**now, "_settled": True, "_writethrough_late": writethrough_late(dep),
                    "_replica_sync": replica_sync_counters(dep)}
        last = now
        time.sleep(1.5)
    return {**(last or {}), "_settled": False}  # still moving: G7 fails rather than compare a moving count


def quiesce(dep: Deployment, stable_s: float = 10.0, timeout: float = 120.0) -> bool:
    """Wait until the replicas have flushed everything they hold: the run, span, usage and link tables have not
    changed for `stable_s` (polled every 1 s). A replica killed instead would leave usage rows whose run row was never
    written. True when the quiet was reached within `timeout`."""
    tables = ("cc_runs", "cc_spans", "cc_llm_usage", "cc_telemetry", "cc_run_workspaces", "cc_trace_steps")
    last, since, end = None, time.monotonic(), time.monotonic() + timeout
    while time.monotonic() < end:
        with dep.world.connect() as c:
            now = tuple(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables)
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= stable_s:
            return True
        time.sleep(1.0)
    return False


# Rows one late write-through can explain: the next request of that conversation on another replica records the
# pieces it did not see, at most one request's worth (the corpus averages ~2.9 telemetry rows per request).
G7_ROWS_PER_LATE = 5


def gate_g7(base: CorpusRun, other: CorpusRun) -> Gate:
    """Exact equality, except for rows accounted to counted late write-throughs (Ruling in the ledger): the excess over
    k = 1 may not exceed G7_ROWS_PER_LATE x the replicas' `writethrough_late`; fewer rows than k = 1 always fail."""
    late = int(other.counts.get("_writethrough_late") or 0)
    allowance = late * G7_ROWS_PER_LATE
    excess = {t: (other.counts.get(t) or 0) - (base.counts.get(t) or 0) for t in G7_GATED}
    ok = (all(base.counts.get(t) and other.counts.get(t) is not None and 0 <= excess[t] <= allowance
              for t in G7_GATED)
          and base.counts.get("_settled") is True and other.counts.get("_settled") is True)
    gated = {t: (base.counts.get(t), other.counts.get(t)) for t in G7_GATED}
    return Gate("G7", f"record-once: telemetry and content rows, k = {other.k} vs k = 1",
                {t: v[1] for t, v in gated.items()}, "equal to k = 1's counts (" +
                ", ".join(f"{t} {v[0]}" for t, v in gated.items()) + "); an excess only up to "
                f"{G7_ROWS_PER_LATE} rows per counted late write-through (late {late}, allowed {allowance})", ok,
                "row counts of cc_telemetry and cc_content right after the corpus, read once two reads 1.5 s apart "
                "agree (after a 3 s settle), each run on its own fresh database; cc_llm_usage, cc_spans, cc_runs and "
                "the checkpoint rows are reported, not gated; the allowance is the sum of the replicas' "
                "checkpoint_sync.writethrough_late (a seen-book write that missed its 250 ms wait under CPU "
                "saturation), so an excess nothing accounts for fails",
                detail={"k1": base.counts, f"k{other.k}": other.counts, "excess": excess,
                        "writethrough_late": late, "allowance": allowance})


def added_ms(run: CorpusRun, identity: Optional[str] = None) -> list:
    """Proxy-added time per forwarded request: client response start minus the provider's own time, in ms."""
    out = []
    for rid, rec in run.provider.items():
        r = run.results.get(rid)
        if r is None or r.status != 200 or (identity and r.identity != identity):
            continue
        out.append((r.ttfb - rec.provider_s) * 1000.0)
    return out


G9_MARGIN_MS, G9_MARGIN_REL = 5.0, 0.10
G9_CONSTRAINED_P95_RATIO, G9_CONSTRAINED_TP_RATIO = 3.0, 0.7


def g9_constrained(base: CorpusRun, k: int, cpus: Optional[int] = None) -> bool:
    """True when this machine cannot hold k replicas, the load generator and Postgres at the offered rate: fewer than
    k + 2 CPUs, or the k = 1 control itself fell below 90 % of the offered rate (it queued, so its latencies are queue
    time, not proxy time)."""
    import os
    cpus = cpus if cpus is not None else (os.cpu_count() or 1)
    achieved = len(base.rows) / max(base.seconds, 1e-9)
    return cpus < k + 2 or achieved < 0.9 * loadgen.RATE


def gate_g9(base: CorpusRun, other: CorpusRun, dash: Optional[dict] = None, cpus: Optional[int] = None) -> Gate:
    """Unconstrained machine: k's p95 <= k = 1's p95 x 1.10 + 5 ms. Constrained (g9_constrained): the replicas compete
    with the load generator for the same CPUs, so latency is measured against a relative bound from the same job -
    p95 <= 3 x the k = 1 p95 and throughput >= 70 % of k = 1's - which a lock-contention or pool regression
    (several-fold) still breaks. Both numbers are reported either way."""
    import os
    pct = loadgen.percentile
    a, b = added_ms(base), added_ms(other)
    pa, pb = pct(a, 95), pct(b, 95)
    tp_ratio = (len(other.rows) / max(other.seconds, 1e-9)) / max(len(base.rows) / max(base.seconds, 1e-9), 1e-9)
    constrained = g9_constrained(base, other.k, cpus)
    have = pa is not None and pb is not None
    if constrained:
        ok = have and pb <= pa * G9_CONSTRAINED_P95_RATIO and tp_ratio >= G9_CONSTRAINED_TP_RATIO
        rule = (f"constrained runner: <= {G9_CONSTRAINED_P95_RATIO:g}x k = 1's p95 "
                f"({'n/a' if pa is None else round(pa * G9_CONSTRAINED_P95_RATIO, 2)} ms) and throughput >= "
                f"{int(G9_CONSTRAINED_TP_RATIO * 100)} % of k = 1's (now {tp_ratio:.2f})")
    else:
        ok = have and pb <= pa * (1 + G9_MARGIN_REL) + G9_MARGIN_MS
        rule = (f"<= k = 1's p95 x {1 + G9_MARGIN_REL:.2f} + {G9_MARGIN_MS:g} ms "
                f"({'n/a' if pa is None else round(pa * (1 + G9_MARGIN_REL) + G9_MARGIN_MS, 2)} ms)")
    da, db = added_ms(base, "def_u1"), added_ms(other, "def_u1")
    return Gate("G9", f"proxy-added p95, k = {other.k} vs k = 1", None if pb is None else round(pb, 2),
                rule, ok,
                "per forwarded corpus request: (time from the client's first byte to the response head, through the "
                "balancer) minus (the fake provider's receive-to-reply time for that request id), both on this "
                "process's perf_counter; p95 over every forwarded request of the run, the ws_default member's "
                "requests included (reported separately); the bound depends on whether the machine can hold the deployment "
                "(g9_constrained: cpu_count < k + 2, or the k = 1 control below 90 % of the offered rate)",
                unit=" ms",
                detail={"constrained": constrained, "cpus": cpus if cpus is not None else os.cpu_count(),
                        "throughput_ratio": round(tp_ratio, 3),
                        "k1": {"p50": pct(a, 50), "p95": pa, "n": len(a)},
                        f"k{other.k}": {"p50": pct(b, 50), "p95": pb, "n": len(b)},
                        "ws_default": {"k1_p95": pct(da, 95), f"k{other.k}_p95": pct(db, 95), "n": len(db)},
                        "dashboard_ws_default": dash or {}})


# ── G2: the isolation suite through the balancer ──────────────────────────────────────────────────────────────────

#: Tenant tables the running deployment writes with no request at all: the dashboards' connector scheduler (a due
#: connector syncs on its own clock) and the gateway reconciler. Measured idle (no route call) on a k = 3 deployment:
#: cc_connectors / cc_connector_runs and cc_gateway_reconciliations change by themselves within a minute. The
#: isolation suite's write probes compare a digest of every tenant table before and after a route's calls, so such a
#: background write counted as a foreign write (2-6 "foreign" rows, different tables each run). The same routes are
#: probed with these tables included in the single-process suite (python/tests/isolation/test_rows.py), where nothing
#: writes in the background.
G2_BACKGROUND_WRITERS = frozenset({"cc_connectors", "cc_connector_runs", "cc_gateway_reconciliations"})
#: The replicas also keep writing their bookkeeping for the corpus world's workspaces after the corpus (the checkpoint
#: flusher and sweeper: seen in failing PATCH /api/account/groups and /gateways probes; the budget lease / ledger
#: tick: seen in failing PUT .../context-budgets probes). Tenant data, so these tables are not ignored: their digest
#: covers the rows owned by the isolation world's own workspaces (checks_rows.SCOPED_TO_WORLD), where nothing writes
#: in the background, and a probe that changes any of those rows (another workspace's, by definition) fails.
G2_WORLD_SCOPED = {"cc_checkpoint_conversations": "workspace_id", "cc_checkpoint_pins": "workspace_id",
                   "cc_checkpoint_seen": "workspace_id", "cc_budget_leases": "workspace_id",
                   "cc_budget_ledger": "workspace_id"}


def settle_tenant_tables(world, quiet_s: float = 4.0, timeout: float = 90.0) -> bool:
    """Wait until no tenant table (but the background writers above) has changed for `quiet_s`: the replicas react to
    the isolation world's seed (budget leases and ledger, snapshots) a moment after it is committed, and that follow-up
    must not land inside a write probe's before/after window."""
    from isolation import checks_rows
    last, since, end = None, time.monotonic(), time.monotonic() + timeout
    while time.monotonic() < end:
        now = checks_rows._digest(world)
        if now != last:
            last, since = now, time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            return True
        time.sleep(0.5)
    return False


def g2_isolation(dep: Deployment) -> Gate:
    from isolation import checks_rows, seed, suite
    pin = {PIN_HEADER: "0"}
    saved_noise = checks_rows.NOISE
    saved_scoped = checks_rows.SCOPED_TO_WORLD
    checks_rows.NOISE = frozenset(saved_noise | G2_BACKGROUND_WRITERS)
    checks_rows.SCOPED_TO_WORLD = dict(G2_WORLD_SCOPED)
    iw = seed.build(dep.world.dsn, base_url=dep.dash_url, stream_headers=pin)
    try:
        settle_tenant_tables(iw)
        res = suite.run_all(iw, out=lambda *_: None)
    finally:
        iw.close()
        checks_rows.NOISE = saved_noise
        checks_rows.SCOPED_TO_WORLD = saved_scoped
    areas: dict = {}
    for r in res.items:
        a = areas.setdefault(r.area, {"checks": 0, "foreign": 0})
        a["checks"] += 1
        a["foreign"] += r.foreign_count
    fails = res.failures()
    return Gate("G2", "isolation suite through the dashboard balancer, after the corpus", sum(a["foreign"]
                for a in areas.values()), "0 foreign everywhere", not fails and bool(res.items),
                "the Task 12 suite (python/tests/isolation: routes, rls_role, stream, caches, queues) seeded into "
                "this run's database after the corpus and every other scenario, its route and stream checks sent "
                f"over HTTP to {dep.n_dash} dashboards behind the round-robin balancer (shared database, users file "
                "and token secret); the stream's push and subscribers are pinned to one dashboard (x-scale-pin), so "
                "a missing own event counts too",
                detail={"areas": areas, "failures": [f.line() for f in fails[:10]]})


def dashboard_latency(dep: Deployment, calls: int = 20) -> dict:
    """GET /api/runs through the dashboard balancer as the ws_default member and as a w1 member (Task 12b: a
    ws_default session's run-family helpers also scan for linkless root runs on every statement): ms per call."""
    import http.client
    out = {}
    for who, wsid in (("def_u1", "ws_default"), ("w1_u1", dep.world.workspaces["w1"])):
        times = []
        for _ in range(calls):
            c = http.client.HTTPConnection("127.0.0.1", dep.dash_balancer.port, timeout=30)
            t0 = time.perf_counter()
            try:
                c.request("GET", "/api/runs?limit=50", headers={"Authorization": "Bearer " + dep.world.bearers[who],
                                                                 "X-CC-Workspace": wsid})
                r = c.getresponse()
                r.read()
                status = r.status
            finally:
                c.close()
            times.append((time.perf_counter() - t0) * 1000.0)
        out[who] = {"status": status, "p50_ms": loadgen.percentile(times, 50), "p95_ms": loadgen.percentile(times, 95)}
    return out


# ── G3: budget ────────────────────────────────────────────────────────────────────────────────────────────────────

def g3_budget(dep: Deployment, rate: float = 20.0, duration_s: float = 12.0) -> dict:
    w = dep.world
    ws_id = w.workspaces[world_mod.BUDGET_WS]
    who = [f"{world_mod.BUDGET_WS}_u1", f"{world_mod.BUDGET_WS}_u2"]

    def factory(i):
        return loadgen.single(f"b-{dep.label}-{i:05d}", who[i % 2], f"budget request {i} {uuid.uuid4().hex[:6]}",
                              model=world_mod.BUDGET_MODEL)
    t0 = time.perf_counter()
    drv = asyncio.run(loadgen.open_loop(factory, dep.host, dep.port, w.creds, rate, duration_s))
    res = sorted(drv.results, key=lambda r: r.sent)
    admitted = [r for r in res if r.status == 200]
    refused = [r for r in res if r.reason in ("budget_exhausted", "budget_unavailable")]
    first_refusal = refused[0].sent if refused else None

    def ledger():
        with w.connect() as c:
            return c.execute("SELECT COALESCE(SUM(usd_micros), 0)::bigint FROM cc_budget_ledger "
                             "WHERE workspace_id = %s", (ws_id,)).fetchone()[0]
    time.sleep(3.0)  # every replica's tick has flushed (0.9 s each, 2 s staleness)
    spend, end = ledger(), time.monotonic() + 15
    while time.monotonic() < end:
        time.sleep(1.0)
        again = ledger()
        if again == spend:
            break
        spend = again
    before = [r for r in admitted if first_refusal is None or r.sent < first_refusal]
    span = ((first_refusal if first_refusal is not None else res[-1].sent) - t0) if res else 0.0
    rate_micros = w.price_micros * len(before) / span if span > 0 else 0.0
    overshoot = max(0, int(spend) - w.budget_micros)
    bound = drv.in_flight_max * w.price_micros + 2.0 * rate_micros
    out = {"k": dep.k, "limit_micros": w.budget_micros, "spend_micros": int(spend),
           "admitted": len(admitted), "admitted_x_price": len(admitted) * w.price_micros,
           "refused": len(refused), "other": len(res) - len(admitted) - len(refused),
           "in_flight_max": drv.in_flight_max, "spend_rate_micros_per_s": round(rate_micros),
           "overshoot_micros": overshoot, "bound_micros": round(bound), "ok": overshoot <= bound and bool(refused)}
    dep.out(f"{dep.label}: budget overshoot ${overshoot / 1e6:.4f} <= bound ${bound / 1e6:.4f}: {out['ok']}")
    return out


def gate_g3(runs: list) -> Gate:
    ok = bool(runs) and all(r["ok"] for r in runs)
    return Gate("G3", "budget overshoot across replicas", {f"k{r['k']}": r["overshoot_micros"] for r in runs},
                "<= in-flight cost + 2 s x measured spend rate, at k = 1 and k = 3 (" +
                ", ".join(f"k{r['k']} bound {r['bound_micros']}" for r in runs) + ")", ok,
                "a blocking budget of 100 requests' Rust price on one workspace; open-loop requests at 20/s over the "
                "balancer for 12 s (fixed provider usage, so every request costs the same); spend = SUM(usd_micros) "
                "of cc_budget_ledger once it stops changing; overshoot = spend - limit; in-flight cost = most "
                "requests ever in flight x price; spend rate = price x admitted requests sent before the first "
                "budget refusal / time to it; at least one refusal required",
                unit=" micro-$", detail={"runs": runs})


# ── G4: revocation ────────────────────────────────────────────────────────────────────────────────────────────────

def g4_revocation(dep: Deployment) -> Gate:
    import http.client
    w = dep.world
    rows, acks, warm_bad = [], [], 0
    for n, (token, tid) in enumerate(w.revoke_tokens):
        creds = {"x-api-key": token}
        for i in range(dep.k):  # each replica has the token cached and admits it
            r = _post_sync(dep, _pinned(loadgen.single(f"g4w-{n}-{i}", "x", "warm"), i), creds)
            warm_bad += r.status != 200
        c = http.client.HTTPConnection("127.0.0.1", dep.dash_balancer.port, timeout=30)
        try:
            c.request("DELETE", f"/api/account/tokens/{tid}", headers={"Authorization": "Bearer " + w.bearers["root"]})
            resp = c.getresponse()
            raw = resp.read()
        finally:
            c.close()
        try:
            acks.append({"status": resp.status, "replicas": json.loads(raw).get("replicas")})
        except ValueError:
            acks.append({"status": resp.status})
        for i in range(dep.k):  # right after the revoke call returned: one request per replica
            req = _pinned(loadgen.single(f"g4-{n}-{i}", "x", "after revoke"), i)
            # one client per revoked token (the balancer is a trusted proxy, replicas.replica_env): the k failures
            # of one token stay under the shared auth failure limit, which counts every replica's failures
            req.headers["x-forwarded-for"] = f"198.51.100.{n + 1}"
            r = _post_sync(dep, req, creds)
            rows.append({"revoke": n, "replica": r.replica, "pinned": dep.names()[i], "status": r.status,
                         "reason": r.reason})
    refused = sum(1 for x in rows if x["status"] == 401 and x["reason"] == "token_revoked")
    mispinned = [x for x in rows if x["replica"] != x["pinned"]]
    ok = (refused == len(rows) == world_mod.REVOKES * dep.k and warm_bad == 0 and not mispinned
          and all(a["status"] == 200 for a in acks))
    return Gate("G4", "revocation on every replica", f"{refused}/{len(rows)}", "100 % refused token_revoked", ok,
                "10 workspace tokens, each first used once on every replica (pinned, cached, 200), then revoked "
                "through the dashboard (DELETE /api/account/tokens/{id} via the dashboard balancer, which waits for "
                "the replicas' epoch acknowledgements); as soon as that call returned, one request per replica "
                "pinned with x-scale-pin; each must be 401 token_revoked",
                detail={"warm_failures": warm_bad, "acks": acks, "not_refused": [x for x in rows
                                                                                  if x["reason"] != "token_revoked"]})


# ── G5: propagation ───────────────────────────────────────────────────────────────────────────────────────────────

def _probe_req(kind: str, i: int, n: int) -> loadgen.Req:
    h = {fake_provider.PROBE_HEADER: "1", PIN_HEADER: str(i)}
    if kind == "grant":
        tool = f"{world_mod.PROBE_GRANT_WS}_probe_tool"
        return loadgen.single(f"g5-{n}-{i}-{uuid.uuid4().hex[:8]}", f"{world_mod.PROBE_GRANT_WS}_u1", "probe",
                              headers=h, tools=[{"name": tool, "description": "probe",
                                                 "input_schema": {"type": "object", "properties": {}}}],
                              tool_choice={"type": "tool", "name": tool})
    return loadgen.single(f"g5-{n}-{i}-{uuid.uuid4().hex[:8]}", f"{world_mod.PROBE_QUOTA_WS}_u2", "probe", headers=h)


def _observed(kind: str, r: loadgen.Result) -> Optional[bool]:
    """grant: True = granted (200), False = withheld (403 tool_not_permitted); quota: True = quota on (429)."""
    if kind == "grant":
        return True if r.status == 200 else False if r.reason == "tool_not_permitted" else None
    return True if r.reason == "workspace_quota" else False if r.status == 200 else None


def g5_propagation(dep: Deployment, changes: int = 20, poll_s: float = 0.05, give_up_s: float = 6.0) -> Gate:
    from context_compiler import catalog_store as store
    from context_compiler import workspace_store as ws
    w = dep.world
    probe_ns = w.namespaces[f"{world_mod.PROBE_GRANT_WS}_probe"]
    quota_ws = w.workspaces[world_mod.PROBE_QUOTA_WS]
    state = {"grant": False, "quota": False}
    lat, rows, mispinned = [], [], []
    for n in range(changes):
        kind = "grant" if n < changes // 2 else "quota"
        want = not state[kind]
        with w.connect() as c:
            if kind == "grant":
                if want:
                    store.set_grant(c, f"{world_mod.PROBE_GRANT_WS}_u1", probe_ns, "read", world_mod.ACTOR)
                else:
                    store.revoke_grant(c, f"{world_mod.PROBE_GRANT_WS}_u1", probe_ns)
            else:
                ws.put_quota(c, quota_ws, {"rpm": 0 if want else None}, world_mod.ACTOR)
            c.commit()
        t_commit = time.perf_counter()
        state[kind] = want
        seen: dict = {}

        def poll(i):
            while time.perf_counter() - t_commit < give_up_s:
                req = _probe_req(kind, i, n)
                r = _post_sync(dep, req, w.creds(req))
                if r.replica != dep.names()[i]:
                    mispinned.append(r.replica)
                if _observed(kind, r) == want:
                    seen[i] = time.perf_counter() - t_commit  # the probe's reply showed the change
                    return
                time.sleep(poll_s)
            seen[i] = None
        threads = [threading.Thread(target=poll, args=(i,)) for i in range(dep.k)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(give_up_s + 30)
        for i in range(dep.k):
            v = seen.get(i)
            lat.append(give_up_s if v is None else v)
            rows.append({"change": n, "kind": kind, "replica": i, "s": v})
    p95, mx = loadgen.percentile(lat, 95), max(lat) if lat else None
    ok = bool(lat) and p95 <= 2.0 and mx <= 5.0 and all(x["s"] is not None for x in rows) and not mispinned
    return Gate("G5", "propagation of grant and guard-rule changes", None if p95 is None else round(p95, 3),
                f"p95 <= 2 s and max <= 5 s (max {None if mx is None else round(mx, 3)} s)", ok,
                "10 grant changes (read on a schema holding one tool, granted then revoked in turn: probe = a "
                "request forcing that tool, 200 vs 403 tool_not_permitted) and 10 guard-rule changes (the "
                "builtin.workspace_quota rule's rpm set to 0 and removed in turn: probe = a plain request, 429 "
                "workspace_quota vs 200), each committed straight to Postgres; from the commit, every replica polled "
                "every 50 ms by a probe pinned to it (x-scale-pin; the fake provider answers probes without its "
                "latency); latency = the reply of the first probe showing the change minus the commit (upper bound)",
                unit=" s", detail={"per_change": rows, "mispinned": mispinned[:10]})


# ── G6: quota ─────────────────────────────────────────────────────────────────────────────────────────────────────

def g6_quota(dep: Deployment, rate: float = 20.0, duration_s: float = 120.0) -> dict:
    who = [f"{world_mod.QUOTA_WS}_u1", f"{world_mod.QUOTA_WS}_u2"]

    def factory(i):
        return loadgen.single(f"q-{dep.label}-{i:05d}", who[i % 2], f"quota request {i}")
    drv = asyncio.run(loadgen.open_loop(factory, dep.host, dep.port, dep.world.creds, rate, duration_s))
    res = sorted(drv.results, key=lambda r: r.sent)
    windows: dict = {}
    for r in res:
        w = windows.setdefault(int(r.sent_wall // 60 * 60), {"offered": 0, "admitted": 0, "refused": 0, "other": 0})
        w["offered"] += 1
        w["admitted" if r.status == 200 else "refused" if r.reason == "workspace_quota" else "other"] += 1
    early = 0
    limit = world_mod.QUOTA_RPM
    for r in res:
        if r.reason != "workspace_quota":
            continue
        win = int(r.sent_wall // 60 * 60)
        before = sum(1 for x in res if x.status == 200 and int(x.sent_wall // 60 * 60) == win
                     and x.sent_wall < r.sent_wall)
        in_flight = sum(1 for x in res if x.sent < r.sent < x.sent + x.total)
        early += before < limit - in_flight
    offered_rps = len(res) / duration_s
    bound = limit + 2.0 * offered_rps
    worst = max((w["admitted"] for w in windows.values()), default=0)
    out = {"k": dep.k, "shared": dep.shared, "windows": {str(k): v for k, v in sorted(windows.items())},
           "max_admitted_per_window": worst, "bound": bound, "early_refusals": early, "requests": len(res),
           "early_fraction": early / max(1, len(res)), "offered_rps": round(offered_rps, 2),
           "over_bound": worst > bound,
           "ok": worst <= bound and early / max(1, len(res)) < 0.01 and any(w["refused"] for w in windows.values())}
    dep.out(f"{dep.label}: quota max admitted per window {worst} (bound {bound:.0f}), early refusals {early}")
    return out


def gate_g6(m: dict) -> Gate:
    return Gate("G6", f"workspace quota across {m['k']} replicas", m["max_admitted_per_window"],
                f"<= 600 + 2 s x offered rate ({m['bound']:.0f}) per window, early refusals < 1 % "
                f"({m['early_fraction'] * 100:.2f} %)", m["ok"],
                "a 600 rpm quota on one workspace; open-loop requests at 20/s (1,200 rpm) round-robin over the "
                "replicas for 120 s; per fixed 60 s window of the send wall clock (the proxies' window clock): "
                "admitted (200) count; a refusal (429 workspace_quota) is early when fewer than 600 - (requests in "
                "flight at its send) of its window's requests had been admitted before it was sent; at least one "
                "refusal required", detail=m)


# ── G8: outage ────────────────────────────────────────────────────────────────────────────────────────────────────

def assertion_round(dep: Deployment, n: int, assertion: Optional[str] = None) -> list:
    """One fresh assertion sent to every replica at once (pinned): [Result]."""
    a = assertion or dep.world.assertion()

    async def go():
        drv = loadgen.Driver(dep.host, dep.port, dep.world.creds, 30.0)
        reqs = [_pinned(loadgen.single(f"a-{dep.label}-{n}-{i}", "gateway", f"asserted {n}",
                                       headers={"x-cc-assertion": a}), i) for i in range(dep.k)]
        return await asyncio.gather(*(drv.one(r) for r in reqs))
    return list(asyncio.run(go()))


def g8b_replays(dep: Deployment, rounds: int = 10) -> dict:
    per = []
    for n in range(rounds):
        res = assertion_round(dep, n)
        per.append({"admitted": sum(r.status == 200 for r in res), "codes": sorted({f"{r.status}:{r.reason}"
                                                                                   for r in res})})
    replays = sum(max(0, p["admitted"] - 1) for p in per)
    return {"rounds": per, "replays": replays, "exactly_one": all(p["admitted"] == 1 for p in per)}


def g8_outage(dep: Deployment, cut_s: float = 10.0, lead_s: float = 3.0, tail_s: float = 8.0,
              rate: float = 15.0) -> list:
    w = dep.world
    healthy = g8b_replays(dep, rounds=5)
    load_ids = ["w1_u1", "w2_u1", "w4_u1", "w5_u1"]
    total = lead_s + cut_s + tail_s
    holder: dict = {}

    def factory(i):
        return loadgen.single(f"o-{dep.label}-{i:05d}", load_ids[i % len(load_ids)], f"outage request {i}")

    def load():
        holder["drv"] = asyncio.run(loadgen.open_loop(factory, dep.host, dep.port, w.creds, rate, total))
    t = threading.Thread(target=load, daemon=True)
    t.start()
    time.sleep(lead_s)
    dep.relay.cut()
    cut_at, cut_wall = dep.relay.cut_at, time.time()
    cut_rounds = []
    for n, at in enumerate((0.5, 1.5, 2.5)):
        delay = cut_at + at - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        cut_rounds.extend(assertion_round(dep, 100 + n))
    time.sleep(max(0.0, cut_at + 7.0 - time.perf_counter()))
    during = {}
    for r in dep.replicas.replicas:
        st = r.status()
        sc = st.get("scale") or {}
        bud = st.get("budgets") or {}
        cp = (st.get("checkpoint") or {}).get("sync") or {}
        during[r.name] = {"counters_mode": (sc.get("counters") or {}).get("mode"),
                          "budget_synced_age_s": bud.get("synced_age_s"), "budget_fail": bud.get("fail"),
                          "checkpoint_sync": {k: cp.get(k) for k in ("mode", "active", "readthrough_errors",
                                                                     "writethrough_errors")}}
    time.sleep(max(0.0, cut_at + cut_s - time.perf_counter()))
    dep.relay.restore()
    restored_at = dep.relay.restored_at
    rec_s = None
    while time.perf_counter() - restored_at < 30:
        if all(r.ready()[0] == 200 for r in dep.replicas.replicas):
            rec_s = time.perf_counter() - restored_at
            break
        time.sleep(0.1)
    after = [_post_sync(dep, _pinned(loadgen.single(f"o-after-{i}", "w1_u1", "after the outage"), i),
                        w.creds(loadgen.single("x", "w1_u1", ""))) for i in range(dep.k)]
    t.join(total + 120)
    res = holder.get("drv").results if holder.get("drv") else []

    def decided(r) -> float:
        """When the proxy decided (fix round 1, I2): the response head's arrival, less the provider's own time for a
        forwarded request (its access decision came before the upstream call). Never the send time: a request can
        wait (the token lookup's 2 s pool wait) and be decided well after it was sent."""
        rec = dep.provider.get(r.id)
        return r.sent + r.ttfb - (rec.provider_s if rec is not None and r.status == 200 else 0.0)
    late_ok = [r for r in res if r.status == 200 and cut_at + 5.0 <= decided(r) < restored_at]
    window = [r for r in res if cut_at <= decided(r) < restored_at + 5.0] + cut_rounds
    codes = sorted({(r.status, r.reason) for r in window})
    undocumented = [c for c in codes if c not in DOCUMENTED_OUTAGE]
    phases: dict = {}
    for r in res:
        d = decided(r)
        ph = ("before" if d < cut_at else "cut<5s" if d < cut_at + 5 else "cut>=5s" if d < restored_at else "after")
        phases.setdefault(ph, {}).setdefault(f"{r.status}:{r.reason}", 0)
        phases[ph][f"{r.status}:{r.reason}"] += 1
    cut_admitted = sum(r.status == 200 for r in cut_rounds)
    cut_codes = sorted({(r.status, r.reason) for r in cut_rounds})
    cut_lat = max((r.total for r in cut_rounds), default=None)
    method_common = (f"a {cut_s:.0f} s cut of the replicas' database link (the fault relay resets every connection "
                     f"and refuses new ones) under open-loop load at {rate:.0f}/s of four members' requests over the "
                     f"balancer, starting {lead_s:.0f} s before the cut")
    gates = [
        Gate("G8a", "outage: no access decision later than 5 s after the cut", len(late_ok),
             "0 requests answered 200 among those decided from cut + 5 s until the restore",
             not late_ok and bool(res),
             method_common + "; each request placed at its decision time: the response head's arrival on the "
             "client's clock, less the fake provider's own time when it was forwarded (cut_at is stamped before the "
             "relay resets the first connection)", detail={"phases": phases}),
        Gate("G8b", "single-use: one assertion to every replica at once", healthy["replays"] + cut_admitted,
             "0 replays (exactly 1 admitted per round with the store up, 0 admitted and only 503 "
             "attribution_unavailable within 2.5 s with the link cut)",
             healthy["exactly_one"] and cut_admitted == 0 and cut_codes == [(503, "attribution_unavailable")]
             and cut_lat is not None and cut_lat <= 2.5,
             "5 rounds before the cut and 3 during it (at cut + 0.5, 1.5, 2.5 s): one freshly signed X-CC-Assertion "
             "on the inbound gateway's key sent concurrently to every replica (pinned); admitted = 200 replies; "
             "the 2.5 s allows the token lookup's 2 s pool wait (identity.LOOKUP_POOL_TIMEOUT_S) when the cached "
             "key cannot be trusted",
             detail={"healthy": healthy, "cut_codes": [list(c) for c in cut_codes], "cut_max_s": cut_lat}),
        Gate("G8c", "outage: only documented status codes", len(undocumented),
             "0 codes outside the documented set", not undocumented,
             method_common + "; every (status, refusal code) seen from the cut until 5 s after the restore, load "
             "and assertion rounds, against scenarios.DOCUMENTED_OUTAGE (docs/deployment/scale-out.md)",
             detail={"seen": [list(c) for c in codes], "undocumented": [list(c) for c in undocumented]}),
        Gate("G8d", "outage: quota local share, budget fail mode, checkpoint cold",
             {n: (d["counters_mode"], d["budget_synced_age_s"]) for n, d in during.items()},
             "every replica: counters degraded (local share) and budget sync older than 5 s (fail mode applies)",
             all(d["counters_mode"] == "degraded" and isinstance(d["budget_synced_age_s"], (int, float))
                 and d["budget_synced_age_s"] > 5 for d in during.values()),
             "each replica's /__cc_status read directly at cut + 7 s: scale.counters.mode (cc_scale degraded = "
             "limit / last live replicas on local counts) and budgets.synced_age_s with budgets.fail (the org's "
             "cost_rules_fail after 5 s stale); the checkpoint sync counters are reported (cold start: a failed "
             "read-through is a miss, never a refusal; requests during the cut are refused by access first, so the "
             "decisions themselves are covered by Tasks 4, 6 and 7's unit tests)", detail={"status": during}),
        Gate("G8e", "outage: recovery", None if rec_s is None else round(rec_s, 2),
             "every replica ready <= 5 s after the restore, then serving",
             rec_s is not None and rec_s <= 5.0 and all(r.status == 200 for r in after),
             "GET /__cc_ready on every replica every 100 ms from the restore until all answer 200; then one "
             "request pinned to each replica must be 200", unit=" s",
             detail={"after": [f"{r.replica}:{r.status}:{r.reason}" for r in after]}),
    ]
    dep.out(f"{dep.label}: outage cut at {time.strftime('%H:%M:%S', time.localtime(cut_wall))}, "
            f"recovered in {rec_s} s")
    return gates
