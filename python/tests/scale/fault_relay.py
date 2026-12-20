"""The TCP relay between the replicas and Postgres (C3 R3 Task 13, G8): the replicas' DSN points at this relay, the
harness's own connections go to Postgres directly. `cut()` resets every relayed connection and refuses new ones (what a
client sees when the network path to the database goes away); `restore()` relays again. `cut_for(s)` does both around
a sleep. Built on `_tcp_relay.TcpRelay` (Task 3), adding libpq key=value DSNs (`_world.create_db` returns those) and
the times of each cut and restore on the harness's clocks."""
from __future__ import annotations

import time
from typing import Optional

from _tcp_relay import TcpRelay


def _parts(dsn: str) -> dict:
    from psycopg.conninfo import conninfo_to_dict
    return conninfo_to_dict(dsn)


class FaultRelay(TcpRelay):
    def __init__(self, target_host: str, target_port: int):
        super().__init__(target_host, target_port)
        self.events: list = []  # (what, wall time, perf_counter)
        self.cut_at: Optional[float] = None       # perf_counter of the latest cut
        self.restored_at: Optional[float] = None  # perf_counter of the latest restore

    @classmethod
    def for_dsn(cls, dsn: str) -> "FaultRelay":
        """A relay in front of the server `dsn` names (URL or key=value form)."""
        p = _parts(dsn)
        host = p.get("host") or p.get("hostaddr") or "localhost"
        if "," in host:
            raise ValueError("one database host only")
        return cls(host, int(p.get("port") or 5432))

    def dsn(self, dsn: str) -> str:
        """`dsn` pointed at this relay: same user, password, database and options, host and port replaced. Returned
        as a key=value string (never logged: it carries the password)."""
        from psycopg.conninfo import make_conninfo
        p = {k: v for k, v in _parts(dsn).items() if k != "hostaddr"}
        p.update(host="127.0.0.1", port=str(self.port))
        return make_conninfo("", **p)

    def cut(self) -> None:
        self.cut_at = time.perf_counter()  # stamped before the first connection is reset (the outage's start)
        self.events.append(("cut", time.time(), self.cut_at))
        super().cut()

    def restore(self) -> None:
        super().restore()
        self.restored_at = time.perf_counter()
        self.events.append(("restore", time.time(), self.restored_at))

    def cut_for(self, seconds: float) -> tuple:
        """Cut, wait `seconds`, restore. Returns (cut_at, restored_at) on perf_counter."""
        self.cut()
        time.sleep(seconds)
        self.restore()
        return self.cut_at, self.restored_at

    @property
    def is_cut(self) -> bool:
        with self._lock:
            return self._cut
