"""The processes of the scaling test: k proxy replicas (`proxy/cc_proxy.py`, shared mode) and n dashboards.

Every replica gets its own `CC_REPLICA_ID` (`px_scale_<i>`) and port, and the same DSN (the fault relay's), the same
keys (vault, checkpoint, single-use, token secret: SO27 agreement), the same provider (the fake one) and the same
throwaway state directory (HOME / USERPROFILE point there too, so nothing reads or writes the real
~/.context-compiler). `start()` waits until every replica answers `GET /__cc_ready` 200 (shared tick confirmed, policy
loaded, listener healthy, keys agree). Dashboards (`_dashboard_main.py`: `server.create_app` under uvicorn) share the
database (directly, not through the relay), the users file and the token secret with the harness process, so a
bearer the harness mints works on every dashboard behind the balancer (G2, G4)."""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[3]
DEMO = ROOT / "proxy"
DASH_MAIN = Path(__file__).with_name("_dashboard_main.py")

#: Fixed test keys (64 hex each; never a real install's).
VAULT_KEY = "5c" * 32
CHECKPOINT_KEY = "c4" * 32
SINGLE_USE_KEY = "a7" * 32
TOKEN_SECRET = "scale-test-token-secret-0123456789abcdef0123456789"
ASSERT_SECRET = "scale-test-assertion-secret-0123456789abcdef"
ASSERT_ENV = "CC_GW_SECRET_SCALE_ASSERT"
PROVIDER_KEY = "test-provider-key-0001"  # not shaped like a real key


#: Checkpoint read-through deadline and write-through wait for the scaling harness's replicas (production: 0.25 s).
SYNC_DEADLINE_S = 3.0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_get(port: int, path: str, timeout: float = 5.0) -> tuple:
    """(status, parsed JSON or raw bytes) of a GET to 127.0.0.1:port; (None, None) when it cannot connect."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw
    except OSError:
        return None, None
    finally:
        c.close()


def state_env(state_dir: Path) -> dict:
    """The throwaway state every process of a run shares (also set in the harness process by the demo)."""
    s = str(state_dir)
    return {"HOME": s, "USERPROFILE": s,
            "CC_DASHBOARD_USERS_PATH": os.path.join(s, "dashboard-users.json"),
            "CC_DASHBOARD_SECRET_PATH": os.path.join(s, "dashboard-secret.key"),
            "CC_HANDOFF_KEY_PATH": os.path.join(s, "handoff.key"),
            "CC_ATTACH_KEY_PATH": os.path.join(s, "attach.key"),
            "CC_SECRET_KEY": TOKEN_SECRET}


def _base_env(state_dir: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(state_env(state_dir))
    env.update({"PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1",
                "PYTHONPATH": os.pathsep.join(p for p in (str(ROOT / "python"), os.environ.get("PYTHONPATH")) if p)})
    return env


def replica_env(i: int, port: int, dsn: str, upstream: str, state_dir: Path, shared: bool = True,
                extra: Optional[dict] = None) -> dict:
    env = _base_env(state_dir)
    env.update({
        "CC_INSTALL_MODE": "shared", "CC_PROXY_NO_DB": "0", "CC_PROXY_DSN": dsn,
        "CC_PROXY_HOST": "127.0.0.1", "CC_PROXY_PORT": str(port), "CC_UPSTREAM": upstream,
        "ANTHROPIC_API_KEY": PROVIDER_KEY, "CC_REPLICA_ID": f"px_scale_{i}",
        "CC_VAULT_KEY": VAULT_KEY, "CC_CHECKPOINT_KEY": CHECKPOINT_KEY, "CC_SINGLE_USE_KEY": SINGLE_USE_KEY,
        "CC_PROXY_PROMPT_SCORING": "0", "CC_PROXY_OTEL": "0", "CC_DASHBOARD_URL": "http://127.0.0.1:9",
        "CC_PROXY_STORE_CONTENT": "1", "CC_DRAIN_S": "0", ASSERT_ENV: ASSERT_SECRET,
        "CC_TRUSTED_PROXIES": "127.0.0.1",  # the balancer: auth failures keyed per forwarded client / credential
        "CC_SCALE_SHARED": "1" if shared else "0"})
    # The harness flag also lengthens the checkpoint read-through deadline / write-through wait (SYNC_DEADLINE_S): on a
    # CPU-starved runner a 250 ms wait is missed for reasons that are not the property G1 checks, and a late
    # write-through makes the next turn on another replica compile without the first one's pins (CI run 41333476206:
    # 278 late, 84 of 3,000 requests differing). The production bound is untouched.
    env["CC_SCALE_TEST_HARNESS"] = "1"
    env["CC_CHECKPOINT_SYNC_DEADLINE_S"] = str(SYNC_DEADLINE_S)
    env.update(extra or {})
    return env


_LIVE: list = []  # every Proc started and not yet stopped (the deadline watchdog kills them all)


def kill_tree(proc: "subprocess.Popen") -> None:
    """Kill `proc` and everything it started. On Windows a venv's python.exe is a launcher that starts the real
    interpreter as a child, so proc.kill() alone leaves the real replica running (orphaned, holding its database
    connections); `taskkill /T` takes the whole tree."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def kill_all() -> int:
    """Kill every live replica/dashboard process tree; returns how many were still running."""
    n = 0
    for p in list(_LIVE):
        if p.alive():
            n += 1
        kill_tree(p.proc)
    return n


class Proc:
    def __init__(self, name: str, port: int, args: list, env: dict, log_dir: Path):
        self.name, self.port = name, port
        self.log = Path(log_dir) / f"{name}.log"
        self._out = open(self.log, "ab")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        self.proc = subprocess.Popen(args, env=env, stdout=self._out, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, cwd=str(log_dir), creationflags=flags)
        _LIVE.append(self)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def tail(self, n: int = 40) -> str:
        try:
            self._out.flush()
            return "\n".join(self.log.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
        except OSError:
            return ""

    def stop(self) -> None:
        kill_tree(self.proc)
        try:
            self.proc.wait(15)
        except subprocess.TimeoutExpired:
            pass
        if self in _LIVE:
            _LIVE.remove(self)
        try:
            self._out.close()
        except OSError:
            pass


class Replica(Proc):
    def ready(self) -> tuple:
        return http_get(self.port, "/__cc_ready", timeout=3)

    def status(self) -> dict:
        code, body = http_get(self.port, "/__cc_status", timeout=10)
        return body if code == 200 and isinstance(body, dict) else {}


class ReplicaSet:
    def __init__(self, k: int, dsn: str, upstream: str, state_dir: Path, shared: bool = True,
                 extra: Optional[dict] = None):
        self.k, self.dsn, self.upstream, self.state_dir, self.shared = k, dsn, upstream, Path(state_dir), shared
        self.extra = extra or {}
        self.replicas: list = []

    def start(self, timeout: float = 180.0) -> "ReplicaSet":
        for i in range(self.k):
            port = free_port()
            self.replicas.append(Replica(f"px_scale_{i}", port, [sys.executable, str(DEMO / "cc_proxy.py")],
                                         replica_env(i, port, self.dsn, self.upstream, self.state_dir, self.shared,
                                                     self.extra), self.state_dir))
        self.wait_ready(timeout)
        return self

    def wait_ready(self, timeout: float = 60.0) -> float:
        """Seconds until every replica answers /__cc_ready 200; raises with the logs' tails when it does not."""
        t0 = time.monotonic()
        end = t0 + timeout
        while time.monotonic() < end:
            dead = [r for r in self.replicas if not r.alive()]
            if dead:
                raise RuntimeError(f"replica {dead[0].name} exited:\n{dead[0].tail()}")
            if all(r.ready()[0] == 200 for r in self.replicas):
                return time.monotonic() - t0
            time.sleep(0.2)
        bad = [(r.name, r.ready()) for r in self.replicas if r.ready()[0] != 200]
        raise RuntimeError(f"replicas not ready: {bad}\n{self.replicas[0].tail()}")

    def upstreams(self) -> list:
        return [(r.name, "127.0.0.1", r.port) for r in self.replicas]

    def statuses(self) -> dict:
        return {r.name: r.status() for r in self.replicas}

    def stop(self) -> None:
        for r in self.replicas:
            r.stop()


class Dashboard(Proc):
    def healthy(self) -> bool:
        """Serving: uvicorn answers only once create_app has finished. /api/health needs a sign-in (Task 8, SO23),
        so an unauthenticated probe gets 401; any answer below 500 counts."""
        status = http_get(self.port, "/api/health", timeout=3)[0]
        return status is not None and status < 500


class DashboardSet:
    def __init__(self, n: int, dsn: str, state_dir: Path):
        self.n, self.dsn, self.state_dir = n, dsn, Path(state_dir)
        self.dashboards: list = []

    def start(self, timeout: float = 120.0) -> "DashboardSet":
        for i in range(self.n):
            port = free_port()
            env = _base_env(self.state_dir)
            env.update({"CC_INSTALL_MODE": "shared", "CC_SCALE_DASH_DSN": self.dsn, "CC_SCALE_DASH_PORT": str(port),
                        "CC_DASHBOARD_ALLOWED_HOSTS": "127.0.0.1,localhost,testserver",
                        "CC_DASHBOARD_URL": "http://127.0.0.1:9", "CC_VAULT_KEY": VAULT_KEY})
            self.dashboards.append(Dashboard(f"dash_{i}", port, [sys.executable, str(DASH_MAIN)], env,
                                             self.state_dir))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            dead = [d for d in self.dashboards if not d.alive()]
            if dead:
                raise RuntimeError(f"dashboard {dead[0].name} exited:\n{dead[0].tail()}")
            if all(d.healthy() for d in self.dashboards):
                return self
            time.sleep(0.3)
        bad = [d for d in self.dashboards if not d.healthy()]
        raise RuntimeError("dashboards not healthy:\n" + "\n".join(f"--- {d.name}\n{d.tail()}" for d in bad))

    def upstreams(self) -> list:
        return [(d.name, "127.0.0.1", d.port) for d in self.dashboards]

    def stop(self) -> None:
        for d in self.dashboards:
            d.stop()
