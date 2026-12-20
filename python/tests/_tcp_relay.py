"""A loopback TCP relay in front of Postgres for outage tests (C3 R3 scale-out: Task 3's freshness gate, Task 13's
scaling test). Clients connect to `relay.dsn(dsn)`; `cut()` closes every relayed connection and refuses new ones (the
database link is gone, as a real network cut seen by the client: resets, then refused connects); `restore()` relays
again. `stall()` keeps every connection open but forwards nothing (a half-open link: the client sees no error, its
reads wait) until `flow()`. Threads only; no content is inspected or kept."""
from __future__ import annotations

import socket
import threading


class TcpRelay:
    def __init__(self, target_host: str, target_port: int):
        self.target = (target_host, int(target_port))
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(64)
        self.port = self._srv.getsockname()[1]
        self._lock = threading.Lock()
        self._socks: set = set()
        self._cut = False
        self._closed = False
        self._flowing = threading.Event()
        self._flowing.set()
        self.accepted = 0
        threading.Thread(target=self._accept, name="cc-test-relay", daemon=True).start()

    @classmethod
    def for_dsn(cls, dsn: str) -> "TcpRelay":
        """A relay in front of the server `dsn` names (a postgresql:// URL or a key=value string alike)."""
        from psycopg.conninfo import conninfo_to_dict
        d = conninfo_to_dict(dsn)
        return cls(d.get("host") or "localhost", int(d.get("port") or 5432))

    def dsn(self, dsn: str) -> str:
        """`dsn` pointed at this relay (same user, password, database and options)."""
        from psycopg.conninfo import conninfo_to_dict, make_conninfo
        d = conninfo_to_dict(dsn)
        d.update(host="127.0.0.1", port=str(self.port))
        d.pop("hostaddr", None)
        return make_conninfo(**d)

    def cut(self) -> None:
        with self._lock:
            self._cut = True
            socks, self._socks = self._socks, set()
        for s in socks:
            _close(s)

    def stall(self) -> None:
        self._flowing.clear()

    def flow(self) -> None:
        self._flowing.set()

    def restore(self) -> None:
        with self._lock:
            self._cut = False

    def close(self) -> None:
        self._closed = True
        self._flowing.set()
        self.cut()
        _close(self._srv)

    def _accept(self) -> None:
        while not self._closed:
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            with self._lock:
                refuse = self._cut
            if refuse:
                _close(client)
                continue
            try:
                upstream = socket.create_connection(self.target, timeout=3)
                upstream.settimeout(None)
            except OSError:
                _close(client)
                continue
            with self._lock:
                if self._cut:
                    _close(client)
                    _close(upstream)
                    continue
                self._socks.update((client, upstream))
                self.accepted += 1
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                while not self._flowing.wait(0.1):
                    if self._closed:
                        return
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                _close(s)
            with self._lock:
                self._socks.discard(src)
                self._socks.discard(dst)


def _close(s: socket.socket) -> None:
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        s.close()
    except OSError:
        pass
