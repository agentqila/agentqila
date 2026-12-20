"""The connector delivery worker (track E5): a thin host over the Rust delivery contract (`cc_integrations::delivery`).

Rust decides: what to pull (`plan_pull`), the wire form (`wire`), what an attempt's outcome means (`settle`: retry,
dead letter, hold, counters, whether the cursor may advance), and the fail-closed gate (`gate`). This module reads the
enabled connectors, the rows after each cursor and the clock, executes the wire plan once per tick per connector and
stores what Rust decided. Delivery is at-least-once: the cursor moves only past a batch that was delivered or
dead-lettered, and every event carries a stable id (`cc:audit:<id>`), so a receiver can de-duplicate.

Audit and guard rows (the SIEM kinds) are cursor-fed from the durable tables: the rows are the queue, so a restart or an
outage loses nothing. Alert events (request-path firings) go through a bounded in-memory queue per connector whose
admission Rust decides (`admit`): full means dropped and counted. Nothing here logs a URL, a secret or a body.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Mapping, Optional

from context_compiler import integrations_core as core
from context_compiler import integrations_store as st

logger = logging.getLogger("context_compiler.integrations_worker")

SIEM_KINDS = ("siem_webhook", "siem_splunk_hec", "siem_file")
ALERT_KINDS = ("alert_webhook", "alert_slack", "alert_teams", "alert_pagerduty", "alert_opsgenie", "alert_email")
PULL_KINDS = ("usage_pull_openai", "usage_pull_anthropic")
ALERT_QUEUE_MAX = 200
TICK_S = 2.0


class DeliveryWorker:
    def __init__(self, get_conn: Optional[Callable[[], Any]] = None, *, env: Optional[Mapping[str, str]] = None, post: Callable = core.post_once,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000), jitter: Callable[[], int] = lambda: int.from_bytes(os.urandom(4), "big"),
                 capacity: Optional[int] = None, batch: Optional[int] = None, policy: Optional[dict] = None,
                 siem: bool = True, alerts: bool = True, pulls: bool = True, get: Optional[Callable] = None, sleep: Callable = time.sleep):
        self.siem, self.alerts, self.pulls = siem, alerts, pulls
        self.get, self.sleep = get or core.get_once, sleep
        self._pulling: set = set()  # connector ids with a pull running on a background thread
        self.get_conn, self.env, self.post, self.now_ms, self.jitter = get_conn, env, post, now_ms, jitter
        self.capacity, self.batch, self.policy = capacity, batch, policy
        self._mem: dict = {}
        self._alerts: dict = {}   # connector_id -> deque of events
        self._targets: list = []  # [(connector_id, failure_mode)] of enabled alert connectors, refreshed each tick
        self._drops: dict = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ── alerts: request-path entry, never blocks ──
    def emit_alert(self, event: dict) -> None:
        """Queue an alert event for every enabled alert connector. Rust admits or drops (a drop is counted on the next tick)."""
        try:
            with self._lock:
                for cid, mode in self._targets:
                    q = self._alerts.setdefault(cid, deque())
                    a = core.op("admit", {"len": len(q), "capacity": ALERT_QUEUE_MAX, "failure_mode": mode})
                    if a["decision"] == "admit":
                        q.append(dict(event))
                    elif a["dropped"]:
                        self._drops[cid] = self._drops.get(cid, 0) + 1
        except Exception:
            pass

    # ── one pass ──
    def tick(self, c: Any) -> dict:
        """One pass over every enabled connector with a live connection `c` (the caller commits). {connector_id: result}."""
        out: dict = {}
        if not core.flag_on(self.env):
            return out
        rows = st.list_enabled(c)
        with self._lock:
            self._targets = [(r["connector_id"], r["failure_mode"]) for r in rows if r["kind"] in ALERT_KINDS]
            drops, self._drops = self._drops, {}
        by_id = {r["connector_id"]: r for r in rows}
        for cid, n in drops.items():
            if cid in by_id:
                st.add_dropped(c, by_id[cid], n)
        for row in rows:
            try:
                if self.siem and row["kind"] in SIEM_KINDS:
                    out[row["connector_id"]] = self._tick_siem(c, row)
                elif self.alerts and row["kind"] in ALERT_KINDS:
                    out[row["connector_id"]] = self._tick_alert(c, row)
                elif self.pulls and row["kind"] in PULL_KINDS:
                    out[row["connector_id"]] = self._tick_pull(c, row)
            except Exception as e:  # one connector never stops the others
                logger.warning("connector tick failed: %s", type(e).__name__)
                out[row["connector_id"]] = "error"
        return out

    def _settle(self, row: dict, mem: dict, outcome: str, events: int) -> dict:
        now = self.now_ms()
        mem.setdefault("first", now)
        mem["attempt"] = mem.get("attempt", 0) + 1
        s = core.op("settle", {"failure_mode": row["failure_mode"], "attempt": mem["attempt"], "outcome": outcome, "first_at_ms": mem["first"],
                               "now_ms": now, "jitter_seed": self.jitter(), "events": events, **({"policy": self.policy} if self.policy else {})})
        if s["next"] in ("retry", "hold"):
            mem["next_at"] = s["at_ms"]
            if s["next"] == "hold":
                mem["attempt"], mem["first"] = 0, now
        else:
            mem.clear()
        return s

    def _tick_siem(self, c: Any, row: dict) -> str:
        cid, cfg = row["connector_id"], row["config"]
        mem = self._mem.setdefault(cid, {})
        if self.now_ms() < mem.get("next_at", 0):
            return "waiting"
        if not c.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s))", (cid,)).fetchone()[0]:
            return "locked"  # another process is delivering this sink
        sources = core.op("sources", {"setting": cfg.get("sources", "both")})
        text = st.get_cursor(c, row)
        if not text:
            a, g = st.max_ids(c, row)
            text = core.op("initial_cursor", {"start_from": cfg.get("start_from", "now"), "max_audit": a, "max_guard": g})["cursor"]
            st.set_cursor(c, cid, text)
        cur = json.loads(text)
        cap = self.capacity or 10_000
        backlog = st.backlog(c, sources, cur, cap)
        st.set_queued(c, cid, backlog)
        plan = core.op("plan_pull", {"backlog": backlog, "failure_mode": row["failure_mode"], "capacity": cap, **({"batch": self.batch} if self.batch else {})})
        if plan["action"] == "idle":
            return "idle"
        if plan["shed"]:
            cur = st.shed_cursor(c, sources, cur, plan["shed"])
            st.set_cursor(c, cid, json.dumps(cur))
            st.add_dropped(c, row, plan["shed"])
        rows = st.fetch_rows(c, sources, cur, plan["limit"])
        w = core.wire(row["kind"], cfg, rows=rows, now_ms=self.now_ms())
        if not w.get("ok") or not w.get("count"):
            return "idle"
        outcome, _ms = core.run_wire(row["kind"], cfg, w, self.env, self.post)
        s = self._settle(row, mem, outcome, w["count"])
        ids = ["cc:%s:%d" % (src, r["id"]) for src in ("audit", "guard") for r in rows[src]]
        st.apply_settle(c, row, s, dead_ids=ids, event_class="audit" if rows["audit"] else "guard", attempts=mem.get("attempt", 0) or 1, now_ms=self.now_ms())
        if s["advance"]:
            nxt = core.op("cursor_next", {"cursor": json.dumps(cur), "advance": w["advance"]})
            st.set_cursor(c, cid, json.dumps({"audit": nxt["audit"], "guard": nxt["guard"]}))
            st.set_queued(c, cid, max(0, backlog - plan["shed"] - w["count"]))
        return s["next"]

    def _tick_alert(self, c: Any, row: dict) -> str:
        cid = row["connector_id"]
        mem = self._mem.setdefault(cid, {})
        with self._lock:
            q = self._alerts.get(cid)
            event = q[0] if q else None
        if event is None:
            return "idle"
        if self.now_ms() < mem.get("next_at", 0):
            return "waiting"
        w = core.wire(row["kind"], row["config"], event=event, now_ms=self.now_ms())
        outcome, _ms = core.run_wire(row["kind"], row["config"], w, self.env, self.post)
        s = self._settle(row, mem, outcome, 1)
        eid = str(event.get("event_id") or event.get("run_id") or "unknown")
        st.apply_settle(c, row, s, dead_ids=[eid], event_class="alert", attempts=mem.get("attempt", 0) or 1, now_ms=self.now_ms())
        if s["advance"]:
            with self._lock:
                if q:
                    q.popleft()
        return s["next"]

    def _tick_pull(self, c: Any, row: dict) -> str:
        """A usage pull: a cheap due check every tick (Rust decides); the pull itself makes network calls that can wait out a
        Retry-After, so with a real connection pool it runs on its own thread and connection (the tick never waits for it). Without
        a pool (tests) it runs inline."""
        from context_compiler import usage_pull as up
        cid = row["connector_id"]
        if cid in self._pulling or not up.due(c, row, self.now_ms()):
            return "waiting"
        if self.get_conn is None:
            r = up.run(c, row, env=self.env, get=self.get, now_ms=self.now_ms, sleep=self.sleep, jitter=self.jitter)
            return r["outcome"]
        self._pulling.add(cid)

        def go() -> None:
            try:
                with self.get_conn() as c2:
                    up.run(c2, row, env=self.env, get=self.get, now_ms=self.now_ms, sleep=self.sleep, jitter=self.jitter)
                    c2.commit()
            except Exception as e:  # noqa: BLE001
                logger.warning("usage pull failed: %s", type(e).__name__)
            finally:
                self._pulling.discard(cid)
        threading.Thread(target=go, name="cc-usage-pull", daemon=True).start()
        return "started"

    # ── thread ──
    def start(self) -> None:
        if self._thread is not None or self.get_conn is None:
            return
        if self.alerts:
            from context_compiler import rule_actions
            rule_actions.ALERT_HOOK = self.emit_alert
        self._thread = threading.Thread(target=self._run, name="cc-connector-delivery", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                with self.get_conn() as c:
                    self.tick(c)
                    c.commit()
            except Exception as e:
                logger.warning("connector delivery pass failed: %s", type(e).__name__)


def gate_refuses(db: Any, env: Optional[Mapping[str, str]] = None) -> bool:
    """True when an enabled fail-closed audit sink is at capacity, so an audited action must be refused. Fails open on a
    read error (the gate must not turn a database blip into an outage); costs one tiny query, and nothing when the flag is off."""
    try:
        if not core.flag_on(env) or not hasattr(db, "_pool"):
            return False
        with db._pool.connection() as c:
            try:
                return bool(st.refusing(c))
            finally:
                c.rollback()
    except Exception:
        return False
