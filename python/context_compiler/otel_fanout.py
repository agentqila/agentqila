"""More than one OTLP destination (track E5). The primary destination is exactly what it was: the `otel` section of
cc.config.json (or the standard OTEL_* / legacy CC_OTEL_* variables) builds ONE OtelExporter, unchanged. Each enabled
`otlp_export` connector adds one more OtelExporter with its own endpoint, headers (secret references, resolved here),
level and service name. `extend` returns the primary object itself when there are no connector destinations, so the
single-destination behaviour is identical by construction (parity test: tests/test_otel_fanout.py).

Each destination keeps its own export guard, queues and counters (`status()` per destination); a slow or dead
destination drops into its own bounded queue and never delays another. Destinations are read when the exporter starts
(the proxy start); a connector change takes effect at the next proxy restart.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Mapping, Optional

from context_compiler import integrations_core as core
from context_compiler.otel_config import OtelSettings

logger = logging.getLogger("context_compiler.otel")

HEALTH_INTERVAL_S = 30.0


def destination_settings(row: dict, env: Optional[Mapping[str, str]] = None) -> tuple:
    """(OtelSettings, "") for a connector row, or (None, reason). The endpoint passes the egress check and every header
    reference must resolve; nothing is logged but the connector id and the reason."""
    cfg = row.get("config") or {}
    endpoint = str(cfg.get("endpoint") or "")
    if not core.op("check_target", {"url": endpoint, "shared": core.shared_mode()}).get("ok"):
        return None, "refused"
    headers = core.resolved_headers(cfg, env)
    if headers is None:
        return None, "secret_unavailable"
    s = OtelSettings(enabled=True, endpoint=endpoint, protocol=cfg.get("protocol") or "http/protobuf", headers=headers, level=cfg.get("level") or "info",
                     service_name=cfg.get("service_name") or "context-compiler", environment=cfg.get("environment") or "")
    return s, ""


class FanoutExporter:
    """The exporter interface (`record`, `record_firings`, `record_packet`, `status`, `force_flush`, `shutdown`) over several
    OtelExporters. The first is the primary; `names` labels each destination in `status()`."""

    def __init__(self, exporters: list, names: Optional[list] = None, ids: Optional[list] = None):
        self._exps = list(exporters)
        self.names = list(names or [f"destination-{i}" for i in range(len(self._exps))])
        self.ids = list(ids or [""] * len(self._exps))
        self._last_failed: dict = {}

    @property
    def guard(self) -> Any:
        return self._exps[0].guard

    def _each(self, method: str, *a: Any) -> None:
        for e in self._exps:
            try:
                getattr(e, method)(*a)
            except BaseException as ex:  # one destination never affects another
                logger.warning("a telemetry destination failed (non-fatal): %s", type(ex).__name__)

    def record(self, *a: Any) -> None:
        self._each("record", *a)

    def record_firings(self, *a: Any) -> None:
        self._each("record_firings", *a)

    def record_packet(self, *a: Any) -> None:
        self._each("record_packet", *a)

    def status(self) -> dict:
        """The primary's status block as before, plus `destinations`: one name and counts block per destination."""
        first = dict(self._exps[0].status())
        first["destinations"] = [{"name": n, **{k: v for k, v in e.status().items() if k in ("enabled", "available", "level", "traces", "metrics", "logs", "dropped_fields")}}
                                 for n, e in zip(self.names, self._exps)]
        return first

    def force_flush(self, timeout_s: float = 2.0) -> bool:
        return all([bool(e.force_flush(timeout_s)) for e in self._exps])

    def shutdown(self, timeout_s: float = 2.0) -> bool:
        return all([bool(e.shutdown(timeout_s)) for e in self._exps])

    def totals(self) -> list:
        """[(connector_id, exported, failed, dropped)] for the connector destinations (the primary is not a connector)."""
        out = []
        for cid, e in zip(self.ids, self._exps):
            if not cid:
                continue
            st = e.status()
            ex = sum(int(st.get(sig, {}).get("exported", 0)) for sig in ("traces", "metrics", "logs"))
            fa = sum(int(st.get(sig, {}).get("failed", 0)) for sig in ("traces", "metrics", "logs"))
            dr = sum(int(st.get(sig, {}).get("dropped", 0)) for sig in ("traces", "logs"))
            out.append((cid, ex, fa, dr))
        return out

    def start_health_sync(self, get_conn: Callable[[], Any]) -> threading.Event:
        """Every HEALTH_INTERVAL_S write each connector destination's real export counts into cc_integration_state, so the
        Integrations page shows delivered / dropped / failing from what the exporter actually did. Returns the stop event."""
        from context_compiler import integrations_store as st
        stop = threading.Event()

        def run() -> None:
            while not stop.wait(HEALTH_INTERVAL_S):
                try:
                    with get_conn() as c:
                        for cid, ex, fa, dr in self.totals():
                            row = st.get(c, cid)
                            if row is not None:
                                st.record_totals(c, row, exported=ex, dropped=dr, failing=fa > self._last_failed.get(cid, 0))
                                self._last_failed[cid] = fa
                        c.commit()
                except Exception as e:
                    logger.debug("connector health sync failed: %s", type(e).__name__)

        threading.Thread(target=run, name="cc-otel-health", daemon=True).start()
        return stop


def extend(primary: Any, rows: list, env: Optional[Mapping[str, str]] = None, *, make: Optional[Callable] = None, **kw: Any) -> Any:
    """`primary` (an OtelExporter or None) plus one exporter per usable connector row. No usable row: `primary` itself,
    untouched. `make(settings, **kw)` builds an exporter (default: otel.start_exporter)."""
    if make is None:
        from context_compiler.otel import start_exporter

        def make(s: OtelSettings, **k: Any) -> Any:  # noqa: F811
            exp, _reason = start_exporter(s, **k)
            return exp
    exps, names, ids = ([primary] if primary is not None else []), (["primary"] if primary is not None else []), ([""] if primary is not None else [])
    for row in rows or ():
        s, reason = destination_settings(row, env)
        if s is None:
            logger.warning("OTLP connector %s not started: %s", str(row.get("connector_id"))[:40], reason)
            continue
        try:
            e = make(s, **kw)
        except Exception as ex:
            logger.warning("OTLP connector %s not started: %s", str(row.get("connector_id"))[:40], type(ex).__name__)
            continue
        if e is not None:
            exps.append(e)
            names.append(str(row.get("name") or row.get("connector_id")))
            ids.append(str(row.get("connector_id")))
    if len(exps) == (1 if primary is not None else 0):
        return primary
    return FanoutExporter(exps, names, ids)


def enabled_rows(dsn: str) -> list:
    """The enabled `otlp_export` connectors of the database, or [] (no database, flag off, any error)."""
    try:
        if not core.flag_on():
            return []
        import psycopg
        from context_compiler import integrations_store as st
        with psycopg.connect(dsn, connect_timeout=3) as c:
            return [r for r in st.list_enabled(c) if r["kind"] == "otlp_export"]
    except Exception:
        return []
