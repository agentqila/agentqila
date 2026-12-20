"""`cc up` / `cc down` / `cc status`: the whole local stack (database, dashboard, proxy) with one command.

    cc up        # database -> dashboard -> proxy, in that order, each waited for; idempotent
    cc status    # what is running, where, and whether it answers
    cc down      # stop the proxy, the dashboard and the database this `cc up` started

State lives under `~/.context-compiler/up/` (`CC_UP_HOME` or `--home` to move it): `stack.json` (ports, pids, no secret),
`secrets.json` and `admin-password.txt` (owner-only), `logs/`, and the database. The services run in a private `HOME`
there, so a stack started by `cc up` never reads or changes another AgentQila install on the machine.

The admin password is made the way the dashboard makes its own (`UserStore.ensure_admin`: random, stored hashed) but here,
before the dashboard starts, so it goes into `admin-password.txt` and never into a log or the terminal. `cc up` prints
the file's path; `cc up --show-password` prints the password once, on request.

The stack runs in `shared` install mode on loopback (workspaces, workspace tokens, the embedded runtime): the only mode
`import context_compiler.autowire` works in. Facts (processes, ports, files) are handled here; every decision the
services make is theirs and the Rust core's.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import pg_local
from context_compiler import scratch_stack as ss

LOOPBACK = "127.0.0.1"
DEFAULT_DASHBOARD_PORT = 8741
DEFAULT_PROXY_PORT = 8760
DEFAULT_DB_NAME = "cc"
WORKSPACE_ID = "ws_default"
WORKSPACE_NAME = "Default"
_NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACH = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if os.name == "nt" else 0

NEED_EXTRA = ('the dashboard needs its web dependencies: pip install "agentqila[local]"  '
              "(fastapi, uvicorn, psycopg and an embedded Postgres)")


class UpError(RuntimeError):
    """A start that cannot go on; the message says what to do and holds no secret."""


def default_home() -> Path:
    env = os.environ.get("CC_UP_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".context-compiler" / "up"


# ---------------------------------------------------------------- small helpers

def _write_private(path: Path, text: str) -> None:
    pg_local._private_write(path, text)


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)  # POSIX only: signal 0 checks; on Windows os.kill would terminate the process
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int, wait_s: float = 15.0) -> None:
    """Stop a process and its children: TERM, then KILL (POSIX); taskkill /T (Windows)."""
    if not pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30, creationflags=_NOWINDOW)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    end = time.time() + wait_s
    while time.time() < end and pid_alive(pid):
        time.sleep(0.2)
    if pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _health(url: str) -> bool:
    status, _ = ss.http_json("GET", url, timeout=3) if _port_of(url) and ss._listening(_port_of(url)) else (0, None)
    return status in (200, 401)


def _port_of(url: str) -> int:
    try:
        return int(url.rsplit(":", 1)[1].split("/")[0])
    except (IndexError, ValueError):
        return 0


# ---------------------------------------------------------------- the stack

@dataclass
class Options:
    home: Path
    dashboard_port: int = DEFAULT_DASHBOARD_PORT
    proxy_port: int = DEFAULT_PROXY_PORT
    with_proxy: bool = True
    mode: str = "proxy"  # the deployment mode (proxy | embedded | hybrid); `embedded` starts no proxy process
    dsn: Optional[str] = None
    db_kind: str = "auto"
    db_name: str = DEFAULT_DB_NAME
    db_port: Optional[int] = None
    upstream: str = "https://api.anthropic.com"
    container: str = pg_local.DEFAULT_CONTAINER
    volume: str = pg_local.DEFAULT_VOLUME
    governance: str = "observe"  # the quickstart preset's governance mode: set explicitly so the proof line is not a default's accident
    extra_env: dict = field(default_factory=dict)  # the preset's other settings, passed to both services as environment defaults


def state_file(home: Path) -> Path:
    return home / "stack.json"


def read_state(home: Path) -> Optional[dict]:
    return _read_json(state_file(home))


def _preflight(o: Options) -> None:
    missing = []
    for mod in ("fastapi", "uvicorn", "psycopg", "psycopg_pool"):
        try:
            __import__(mod)
        except Exception:  # noqa: BLE001
            missing.append(mod)
    if missing:
        raise UpError(NEED_EXTRA + f" (missing: {', '.join(missing)})")
    try:
        from context_compiler import _core  # noqa: F401
    except Exception:  # noqa: BLE001
        raise UpError("the compiled core (context_compiler._core) is not available for this Python: install a wheel for it "
                      "(pip install agentqila) or build it (maturin develop)") from None


def _busy_port_message(label: str, port: int, flag: str) -> str:
    return (f"port {port} (the {label}) is already in use by another program. Stop it, or pick another port with {flag} N "
            f"(`aq init` and `aq status` follow whatever port `aq up` records).")


def _secrets(home: Path) -> dict:
    path = home / "secrets.json"
    data = _read_json(path) or {}
    changed = False
    from context_compiler.runtime_api import new_seed
    for key, make in (("secret_key", lambda: secrets.token_hex(32)), ("runtime_seed", new_seed)):
        if not data.get(key):
            data[key] = make()
            changed = True
    if changed:
        _write_private(path, json.dumps(data))
    return data


def _ensure_admin(home: Path, users_path: Path) -> bool:
    """Create the admin the dashboard's own way; the one-time password goes to an owner-only file. True when created."""
    from context_compiler.dashboard.auth import UserStore
    store = UserStore(users_path)
    saved = os.environ.pop("CC_ADMIN_PASSWORD", None)  # this stack's admin is its own: never another install's password
    try:
        first = store.ensure_admin(LOOPBACK)
    finally:
        if saved is not None:
            os.environ["CC_ADMIN_PASSWORD"] = saved
    if first:
        _write_private(home / "admin-password.txt", first + "\n")
        return True
    return False


def _env_for(o: Options, dsn: str, sec: dict, workspace: str = "") -> dict:
    """The environment both services share (the dashboard compiles bundles from the proxy's settings it reads from its own
    environment, so these are set on both: docs/security.md). Provider keys pass through from the caller's environment."""
    home = o.home
    private_home = home / "home"
    private_home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.pop("CC_METRICS_DSN", None)
    dash_url = f"http://{LOOPBACK}:{o.dashboard_port}"
    proxy_url = f"http://{LOOPBACK}:{o.proxy_port}"
    env.update({
        "CC_INSTALL_MODE": "shared", "CC_RUNTIME_ISSUER": "cc_local", "CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1",
        "CC_DASHBOARD_USERS_PATH": str(home / "users.json"), "CC_DASHBOARD_SECRET_PATH": str(home / "dashboard.key"),
        "CC_DASHBOARD_PUBLIC_URL": dash_url, "CC_PROXY_URL": proxy_url if o.with_proxy else "https://proxy.invalid/",
        "CC_CONFIG_PATH": str(home / "cc.config.json"), "CC_SECRET_KEY": sec["secret_key"],
        "CC_RUNTIME_KEY_MAIN": sec["runtime_seed"], "CC_RUNTIME_SIGNING_KEY": "env:CC_RUNTIME_KEY_MAIN",
        "CC_METRICS_DSN": dsn, "CC_VAULT": "0", "CC_GOVERNANCE_MODE": o.governance,
        "CC_DEPLOYMENT_MODE": o.mode,  # the registry setting (env = its default; a value saved in the dashboard wins)
        **o.extra_env,
        "CC_AUTO_RUN_INDEXES": "1",  # a fresh database: build the run-page indexes in the background (CONCURRENTLY, never blocks writes)
        "HOME": str(private_home), "USERPROFILE": str(private_home), "PYTHONIOENCODING": "utf-8",
    })
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH", "")) if p)
    return env


_FIRST_RUN_LOGGERS = ("context_compiler.metrics.postgres", "context_compiler.rls")


@contextlib.contextmanager
def _quiet_first_run_warnings():
    """On a brand-new database the schema checks report the tables they are about to create (`cc_runs lacks ...`, `tables not in
    rls.TENANCY ...`). That is expected there and reads as an error in `cc up`'s output, so it is not printed during the
    first preparation; a real problem still surfaces (errors, and the dashboard's own log)."""
    import logging
    saved = []
    for name in _FIRST_RUN_LOGGERS:
        lg = logging.getLogger(name)
        saved.append((lg, lg.level))
        lg.setLevel(logging.ERROR)
    try:
        yield
    finally:
        for lg, level in saved:
            lg.setLevel(level)


def _prepare_database(dsn: str) -> str:
    """The schema and the runtime placement that allows embedded + proxy, on the workspace every install has (`ws_default`, shown
    as "Default"): a second, empty workspace would only make the first look at the dashboard confusing. Idempotent. Returns the
    workspace id."""
    import psycopg
    from context_compiler import catalog_store as catalog, runtime_store, workspace_store as ws
    from context_compiler.metrics.postgres import PostgresSink
    PostgresSink(dsn).close()
    with psycopg.connect(dsn) as conn:
        catalog.ensure_schema(conn)
        conn.commit()
        rows = [("admin", "admin", True)]
        if not catalog.apply_r2_migration(conn, rows):  # the one-time step that makes ws_default (the dashboard runs it too: first one wins)
            ws.mirror_users(conn, rows, complete=False)
        conn.commit()
        runtime_store.set_runtime(conn, WORKSPACE_ID, {"placement": "proxy_or_embedded"}, "cc-up")
        conn.commit()
        _ensure_tenant_roles(conn)
    return WORKSPACE_ID


def _ensure_tenant_roles(conn: Any) -> None:
    """The database tenant role the dashboard needs in shared mode, made here, serially, before the dashboard starts: the role is
    server-wide, so two starts against one Postgres can deadlock on it; made first, the dashboard's own check is read-only."""
    from context_compiler import rls
    last: Exception = RuntimeError("tenant role setup")
    for attempt in range(4):
        try:
            rls.ensure_roles(conn)
            conn.commit()
            return
        except rls.RoleSetupError as e:  # a lock not granted in time, a deadlock with another start: say retry
            last = e
            conn.rollback()
            time.sleep(1.0 + attempt)
    raise UpError(f"could not set up the database tenant role ({last}); run `cc up` again, or pass --dsn of a user that may create roles")


def _spawn(argv: list, env: dict, log: Path, cwd: Path) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    f = log.open("ab")
    kw: dict = {"creationflags": _DETACH | _NOWINDOW} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(argv, env=env, stdout=f, stderr=f, stdin=subprocess.DEVNULL, cwd=str(cwd), **kw)


def _wait(proc: subprocess.Popen, ready: Callable[[], bool], label: str, log: Path, seconds: float = 120.0) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if proc.poll() is not None:
            raise UpError(f"the {label} exited while starting; the last lines of {log} say why")
        if ready():
            return
        time.sleep(0.5)
    raise UpError(f"the {label} did not answer within {int(seconds)} s; see {log}")


def up(o: Options, out: Callable = print) -> dict:
    """Start what is not running; returns the state written to `stack.json`. Idempotent."""
    home = o.home
    home.mkdir(parents=True, exist_ok=True)
    cur = read_state(home)
    if cur and _all_up(cur) and _has_what_mode_needs(cur, o):
        cur["already_running"] = True
        return cur
    _preflight(o)
    lock = home / "up.lock"
    _lock(lock)
    try:
        cur = read_state(home)
        if cur and _all_up(cur) and _has_what_mode_needs(cur, o):
            cur["already_running"] = True
            return cur
        if cur:
            _stop_services(cur)  # a half-dead stack: stop the rest and start clean (the data stays)
        ports = [("dashboard", o.dashboard_port, "--dashboard-port")] + ([("proxy", o.proxy_port, "--proxy-port")] if o.with_proxy else [])
        for label, port, flag in ports:
            if ss._listening(port):
                raise UpError(_busy_port_message(label, port, flag))
        out("starting the database ...")
        try:
            pg = pg_local.provide(home, dsn=o.dsn, kind=o.db_kind, port=o.db_port, container=o.container, volume=o.volume)
        except pg_local.PgError as e:
            raise UpError(str(e)) from None
        try:
            pg_local.ensure_database(pg.admin_dsn, o.db_name)
            dsn = pg_local.with_database(pg.admin_dsn, o.db_name)
            sec = _secrets(home)
            created = _ensure_admin(home, home / "users.json")
            out("preparing the database ...")
            with _quiet_first_run_warnings():
                workspace = _prepare_database(dsn)
            env = _env_for(o, dsn, sec, workspace)
            procs: dict = {}
            state: dict = {"version": 1, "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "home": str(home), "workspace": workspace,
                           "workspace_name": WORKSPACE_NAME, "database": o.db_name, "pg": {"kind": pg.kind, "where": pg.where, **(pg.state or {})},
                           "dashboard": {"port": o.dashboard_port, "url": f"http://{LOOPBACK}:{o.dashboard_port}"},
                           "admin_created": created, "python": sys.executable, "mode": o.mode}
            try:
                out("starting the dashboard ...")
                dlog = home / "logs" / "dashboard.log"
                for attempt in (0, 1):  # one retry: a start can lose a race on the database (server-wide role setup) and exit at once
                    dp = _spawn([sys.executable, "-m", "context_compiler.dashboard", "--host", LOOPBACK, "--port", str(o.dashboard_port)],
                                env, dlog, home)
                    procs["dashboard"] = dp
                    state["dashboard"]["pid"] = dp.pid
                    try:
                        _wait(dp, lambda: _health(state["dashboard"]["url"] + "/api/health"), "dashboard", dlog)
                        break
                    except UpError:
                        if attempt or dp.poll() is None:  # a second failure, or a hang (not an early exit): report it
                            raise
                        out("the dashboard exited while starting; trying once more ...")
                        time.sleep(2)
                if o.with_proxy:
                    out("starting the proxy ...")
                    plog = home / "logs" / "proxy.log"
                    penv = dict(env)
                    ph = home / "proxy-home"
                    ph.mkdir(exist_ok=True)
                    penv.update(CC_PROXY_DSN=dsn, CC_PROXY_PORT=str(o.proxy_port), CC_PROXY_HOST=LOOPBACK, CC_UPSTREAM=o.upstream,
                                CC_CONFIG_FILE=str(home / "cc.config.json"), CC_PROXY_PROMPT_SCORING="0", CC_PROXY_OTEL="0",
                                CC_OUTBOX_DIR=str(ph / "outbox"), CC_CHECKPOINT_DIR=str(ph / "checkpoint"),
                                CC_HANDOFF_KEY_PATH=str(ph / "handoff.key"), CC_REPLICA_ID="cc-up-proxy")
                    penv.pop("CC_PROXY_NO_DB", None)
                    pp = _spawn([sys.executable, "-m", "context_compiler.proxy_main"], penv, plog, home)
                    procs["proxy"] = pp
                    purl = f"http://{LOOPBACK}:{o.proxy_port}"
                    state["proxy"] = {"port": o.proxy_port, "url": purl, "pid": pp.pid, "upstream": o.upstream}
                    _wait(pp, lambda: ss.http_json("GET", purl + "/__cc_status", timeout=3)[0] == 200 if ss._listening(o.proxy_port) else False,
                          "proxy", plog)
            except BaseException:
                for p in procs.values():
                    kill_tree(p.pid)
                raise
            _write_private(state_file(home), json.dumps(state, indent=2))
            state["already_running"] = False
            return state
        except BaseException:
            if pg.kind == "embedded":  # a failed start leaves no stack.json, so `aq down` could not stop it later
                try:
                    pg_local.stop(pg)
                except Exception:  # noqa: BLE001 - the original error is the one to report
                    pass
            raise
    finally:
        _unlock(lock)


def _has_what_mode_needs(state: dict, o: Options) -> bool:
    """A stack that was started embedded (no proxy) is not enough for a mode that needs the proxy: it is restarted with one.
    The other way round (a proxy running for an embedded ask) is left alone: it does no harm."""
    return not o.with_proxy or bool(state.get("proxy"))


def _lock(path: Path) -> None:
    for _ in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return
        except FileExistsError:
            try:
                holder = int(path.read_text().strip() or 0)
            except (OSError, ValueError):
                holder = 0
            if holder and pid_alive(holder) and holder != os.getpid():
                raise UpError("another `cc up` is already starting this stack; wait for it (or run `cc status`)") from None
            try:
                path.unlink()
            except OSError:
                pass
    raise UpError(f"could not take the start lock {path}")


def _unlock(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _all_up(state: dict) -> bool:
    checks = [(state.get("dashboard") or {}, "/api/health")]
    if state.get("proxy"):
        checks.append((state["proxy"], "/__cc_status"))
    return all(pid_alive(c.get("pid", 0)) and _health(c.get("url", "") + path) for c, path in checks)


def status(home: Path) -> dict:
    """{running: "all" | "partial" | "none", services: {name: {url, pid, up}}, ...}: facts only, nothing started."""
    st = read_state(home)
    if not st:
        return {"running": "none", "services": {}, "home": str(home)}
    services = {}
    for name, path in (("dashboard", "/api/health"), ("proxy", "/__cc_status")):
        c = st.get(name)
        if not c:
            continue
        services[name] = {"url": c.get("url"), "pid": c.get("pid"), "up": bool(pid_alive(c.get("pid", 0)) and _health(c.get("url", "") + path))}
    pg = st.get("pg") or {}
    pgup = _pg_up(home, st)
    ups = [s["up"] for s in services.values()] + [pgup]
    return {"running": "all" if all(ups) else "none" if not any(ups) else "partial", "services": services, "home": str(home),
            "database": {"where": pg.get("where"), "up": pgup, "name": st.get("database")}, "workspace": st.get("workspace"),
            "started": st.get("started")}


def _pg_up(home: Path, st: dict) -> bool:
    kind = (st.get("pg") or {}).get("kind")
    if kind == "embedded":
        return (Path(st["pg"]["data"]) / "postmaster.pid").is_file()
    if kind == "docker":
        r = pg_local._docker("inspect", "--format", "{{.State.Running}}", st["pg"]["container"])
        return r.returncode == 0 and r.stdout.strip() == "true"
    return kind == "dsn"


def _stop_services(st: dict) -> None:
    for name in ("proxy", "dashboard"):
        pid = (st.get(name) or {}).get("pid")
        if pid:
            kill_tree(int(pid))


def down(home: Path, out: Callable = print) -> bool:
    """Stop the proxy, the dashboard and the database that `up` started. False when nothing was running."""
    st = read_state(home)
    if not st:
        return False
    _stop_services(st)
    pg = st.get("pg") or {}
    if pg.get("kind") in ("embedded", "docker"):
        pg_local.stop(pg_local.Pg(pg["kind"], "", pg.get("where", ""), {k: v for k, v in pg.items() if k in ("data", "container")}))
    try:
        state_file(home).unlink()
    except OSError:
        pass
    return True


def discover(home: Optional[Path] = None) -> Optional[dict]:
    """What `cc init` needs from a running stack: URLs, workspace and the admin password (read from its file, in memory
    only). None when no stack is recorded for this home."""
    h = home or default_home()
    st = read_state(h)
    if not st:
        return None
    pw = ""
    try:
        pw = (h / "admin-password.txt").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return {"dashboard": (st.get("dashboard") or {}).get("url"), "proxy": (st.get("proxy") or {}).get("url"),
            "workspace": st.get("workspace"), "admin_password": pw, "password_file": str(h / "admin-password.txt"), "home": str(h)}


# ---------------------------------------------------------------- the commands

def _mode_choices() -> list:
    try:
        from context_compiler import quickstart
        return quickstart.mode_choices()
    except Exception:  # noqa: BLE001 - the parser must build even when the compiled core is missing; the command says so
        return ["proxy", "embedded", "hybrid"]


def _preset_choices() -> list:
    try:
        from context_compiler import quickstart
        return quickstart.preset_choices()
    except Exception:  # noqa: BLE001 - the parser must build even when the compiled core is missing; run_quickstart says so
        return ["solo"]


def _up_options(u: Any) -> None:
    u.add_argument("--preset", choices=_preset_choices(), default=None,
                   help="a named bundle of settings (choices come from the core; default: solo = observe only, O1, no content capture)")
    u.add_argument("--mode", choices=_mode_choices(), default=None,
                   help="how applications are governed: proxy (default), embedded (no proxy process; the app governs itself) or hybrid")
    u.add_argument("--home", help="state directory (default $CC_UP_HOME or ~/.context-compiler/up)")
    u.add_argument("--dashboard-port", type=int, default=DEFAULT_DASHBOARD_PORT, help=f"default {DEFAULT_DASHBOARD_PORT}")
    u.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT, help=f"default {DEFAULT_PROXY_PORT}")
    u.add_argument("--no-proxy", action="store_true", help="dashboard and database only")
    u.add_argument("--dsn", default=os.environ.get("CC_UP_DSN") or None,
                   help="admin DSN of a Postgres you run (default $CC_UP_DSN; else an embedded Postgres, else Docker)")
    u.add_argument("--db", choices=("auto", "embedded", "docker"), default="auto", help="where the database comes from")
    u.add_argument("--db-name", default=DEFAULT_DB_NAME, help=f"database name (default {DEFAULT_DB_NAME})")
    u.add_argument("--db-port", type=int, default=None, help="port of the embedded Postgres / Docker container")
    u.add_argument("--upstream", default=os.environ.get("CC_UPSTREAM") or "https://api.anthropic.com", help="the proxy's upstream provider URL")
    u.add_argument("--container", default=pg_local.DEFAULT_CONTAINER, help="Docker container name for the database")
    u.add_argument("--volume", default=pg_local.DEFAULT_VOLUME, help="Docker volume that keeps the database between runs")
    u.add_argument("--show-password", action="store_true", help="print the admin password once (it is otherwise only in its file)")
    u.add_argument("--open", action="store_true", help="open the dashboard in a browser")
    u.add_argument("--json", action="store_true", help="print the state as JSON")


def add_arguments(sub: Any) -> None:
    _up_options(sub.add_parser("up", help="start the whole local stack (database, dashboard, proxy) with one command"))
    q = sub.add_parser("quickstart", help="cc up, then the provider-key check, then cc init (it asks before writing anything), then what to look at")
    _up_options(q)
    q.add_argument("--project-dir", dest="project_dir", default=None, help="where .env and .cc/ go (default: cwd)")
    q.add_argument("--yes", action="store_true", help="apply the shown diff without asking (the diff is still printed)")
    q.add_argument("--dry-run", dest="dry_run", action="store_true", help="show the diff, write nothing, start nothing")
    q.add_argument("--undo", action="store_true", help="restore the files quickstart changed (byte for byte) and stop the stack")
    q.add_argument("--no-browser", dest="no_browser", action="store_true", help="print the sign-in link, do not open it")
    s = sub.add_parser("status", help="what `cc up` started and whether it answers (exit 0 all up, 1 partial, 2 none)")
    s.add_argument("--home")
    s.add_argument("--json", action="store_true")
    d = sub.add_parser("down", help="stop the proxy, dashboard and database that `cc up` started")
    d.add_argument("--home")


def _home(args: Any) -> Path:
    return Path(args.home).expanduser() if getattr(args, "home", None) else default_home()


START_BUDGET_S = 60  # the ten-minute design's budget for `aq up`
SLOW_START_HINT = "first start can be slow while the OS scans the new database binaries; later starts are fast"

PROVIDER_KEY_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")


def provider_key_warning(environ: Optional[dict] = None, home: Optional[Path] = None) -> Optional[str]:
    """A sentence when the proxy has no provider key to inject (its first call would be refused 503 `provider_key_missing`), else None.
    Looks at the same sources the proxy reads: the two environment variables and `provider_keys` in the stack's cc.config.json."""
    env = os.environ if environ is None else environ
    if any(str(env.get(k) or "").strip() for k in PROVIDER_KEY_ENV):
        return None
    if home is not None:
        try:  # a proof that succeeded without a key (subscription login) means the missing key is not a problem here
            if (json.loads((home / "proof.json").read_text(encoding="utf-8")) or {}).get("ok") is True:
                return None
        except (OSError, ValueError, AttributeError):
            pass
        try:
            if (json.loads((home / "cc.config.json").read_text(encoding="utf-8")) or {}).get("provider_keys"):
                return None
        except (OSError, ValueError, AttributeError):
            pass
    return ("no provider key is visible: the proxy has nothing to send upstream, so a client that sends only its proxy token "
            "gets 503 provider_key_missing. Export ANTHROPIC_API_KEY (and/or OPENAI_API_KEY) in this shell and run `aq down` "
            "then `aq up` again, or have each client send its own key.")


def _current_values(names: list) -> list:
    """The effective value of each named setting in this shell (what a stack started now would start with)."""
    return [(n, os.environ[n]) for n in names if os.environ.get(n)]


def _preset_gate(args: Any, preset: dict, out: Callable) -> int:
    """Show what the preset changes (the diff, before anything starts), then refuse a preset that cannot run on this machine.
    `aq up` always binds loopback, and uses the embedded database unless `--dsn` names one. Returns 0 to go on, 1 refused."""
    from context_compiler import quickstart as qs
    names = [n for n, _ in preset["settings"]] + [n for n, _ in preset["env"]]
    changes = qs._core().onboarding_preset_diff(preset["id"], _current_values(names))
    out(f"preset {preset['id']}: {preset['summary']}")
    if preset.get("audit_protect"):
        out("  also: audit protection (run `aq db audit-protect` against the shared database once it exists)")
    if changes:
        out("  changes from your current settings:")
        for c in changes:
            out(f"    {c['name']}: {c['from'] or '(unset)'} -> {c['to']}")
    else:
        out("  no changes from your current settings")
    why = qs._core().onboarding_preset_guard(preset["id"], True, not getattr(args, "dsn", None))
    if why:
        out(f"aq up: {why}. Nothing was started.")
        return 1
    return 0


def run_up(args: Any, out: Callable = print) -> int:
    preset = None
    if getattr(args, "preset", None):
        from context_compiler import quickstart as _qs
        try:
            preset = _qs._core().onboarding_preset(args.preset)
        except ValueError as e:
            out(f"aq up: {e}")
            return 2
        if not getattr(args, "_preset_gated", False) and _preset_gate(args, preset, out) != 0:
            return 1
        if not getattr(args, "mode", None):
            args.mode = preset["mode"]
        args.governance = preset["governance"]
    mode = getattr(args, "mode", None) or "proxy"
    try:
        from context_compiler import quickstart as _qs
        starts_proxy = _qs.starts_proxy(mode)
    except Exception:  # noqa: BLE001 - no compiled core: the old behaviour (a proxy unless --no-proxy)
        starts_proxy = mode != "embedded"
    o = Options(home=_home(args), dashboard_port=args.dashboard_port, proxy_port=args.proxy_port,
                with_proxy=not args.no_proxy and starts_proxy, mode=mode,
                dsn=args.dsn, db_kind=args.db, db_name=args.db_name, db_port=args.db_port, upstream=args.upstream,
                container=args.container, volume=getattr(args, "volume", pg_local.DEFAULT_VOLUME),
                governance=getattr(args, "governance", "observe"),
                extra_env=dict(preset["settings"][1:] + preset["env"][1:]) if preset else {})
    t0 = time.time()
    try:
        st = up(o, out)
    except UpError as e:
        out(f"aq up: {e}")
        return 1
    pw_file = Path(st["home"]) / "admin-password.txt"
    if getattr(args, "json", False):
        out(json.dumps({k: v for k, v in st.items() if k != "python"}, indent=2))
    else:
        out("")
        out("AgentQila is " + ("already running" if st.get("already_running") else f"up ({time.time() - t0:.0f} s)"))
        out(f"  dashboard  {st['dashboard']['url']}   sign in as: admin")
        if pw_file.is_file():
            out(f"  password   in {pw_file}   (read it with: aq up --show-password)")
        else:
            out("  password   not on file for this stack: set a new one with: cc-dashboard --reset-admin-password")
        if st.get("proxy"):
            out(f"  proxy      {st['proxy']['url']}   (upstream {st['proxy'].get('upstream')})")
        out(f"  database   {st['pg']['where']}")
        out(f"  workspace  {st['workspace_name']} ({st['workspace']})")
        if not st.get("already_running") and time.time() - t0 > START_BUDGET_S:
            out(f"  note       {SLOW_START_HINT}")
        out("")
        warn = provider_key_warning(home=Path(st["home"])) if st.get("proxy") and not getattr(args, "_quickstart", False) else None
        if warn:
            out("WARNING: " + warn)
            out("")
        if not getattr(args, "_quickstart", False):  # quickstart wires and proves next itself
            out("Next:  aq init     wire this project / Claude Code to it      (then: aq doctor)")
            out("       aq down     stop everything")
    if getattr(args, "show_password", False) and pw_file.is_file():
        out(f"admin password: {pw_file.read_text(encoding='utf-8').strip()}")
    if getattr(args, "open", False):
        try:
            import webbrowser
            webbrowser.open(st["dashboard"]["url"])
        except Exception:  # noqa: BLE001
            pass
    return 0


def run_quickstart(args: Any, out: Callable = print, *, client: Any = None, ask: Optional[Callable] = None, env: Optional[dict] = None,
                   verify: Optional[Callable] = None, verify_embedded: Optional[Callable] = None, same_app: Optional[Callable] = None) -> int:
    """`aq quickstart`: detect clients, pick the mode, show ONE diff for everything it will touch, start the stack, send one
    governed request per path of the mode and print the proof, then a one-time sign-in link. `--dry-run` stops after the diff and
    starts nothing; `--undo` restores the files and stops the stack. A file is never written without the diff and a confirm
    (`--yes` skips only the confirm). `client`, `ask`, `env`, `verify` (the proxy proof), `verify_embedded` and `same_app` are for tests."""
    from types import SimpleNamespace
    from context_compiler import quickstart as qs, wiring
    if getattr(args, "json", False):
        args.json = False
    try:
        preset = qs._core().onboarding_preset(getattr(args, "preset", None) or qs.default_preset())
    except ValueError as e:
        out(f"aq quickstart: {e}")
        return 2
    project = getattr(args, "project_dir", None)
    kw: dict = {"out": out, "env": env}
    if client is not None:
        kw["client"] = client
    if ask is not None:
        kw["ask"] = ask
    home = _home(args)
    if getattr(args, "undo", False):
        rc = wiring.run_init(SimpleNamespace(undo=True, force=False, project_dir=project), **kw)
        stopped = down(home, out)
        out("stack stopped" if stopped else "no stack was running")
        return rc
    rows = qs.detect(Path.home(), env)
    from context_compiler import adopters  # the registry names the frameworks found here (`aq adopt` wires them)
    found = adopters.found_names()  # one look, used by the table, the line below it and the SDK hint
    args._found = found
    for line in qs.render_detection(rows, found):
        out(line)
    for line in adopters.found_lines(names=found):
        out(line)
    if _preset_gate(args, preset, out) != 0:
        return 1
    args._preset_gated = True
    args.preset = preset["id"]
    out(f"preset: {preset['id']} (governance {preset['governance']}, level {preset['level']}, content capture "
        f"{'on' if preset['content_capture'] else 'off'})")
    project_dir = Path(project or os.getcwd())
    mode = _choose_mode(args, preset, rows, project_dir, ask, out)
    args.mode = mode
    out(f"mode: {mode}")
    proxy_default = f"http://{LOOPBACK}:{args.proxy_port}"
    if mode == "hybrid":
        refusal = qs.hybrid_guard(project_dir, proxy_default, env)
        if refusal:
            out("aq quickstart: " + refusal + ". Nothing was written and nothing was started.")
            return 1
    init_args = SimpleNamespace(mode=mode, yes=bool(getattr(args, "yes", False)),
                                dry_run=bool(getattr(args, "dry_run", False)), force=False, rotate=False, undo=False,
                                dashboard=None, proxy_url=None, workspace=None, application=None, project_dir=project,
                                claude_settings=None, codex_config=None, admin_user="admin", up_home=str(home))
    out("")
    if qs.is_embedded(mode):
        out(f"Your application gets one new line, before the first provider client is created (a diff of {project_dir / '.env'} follows):")
        out(f"+ {qs.import_line()}")
    if init_args.dry_run:
        init_args.workspace = WORKSPACE_ID  # every quickstart stack has this workspace; nothing is started to find out
        init_args.dashboard = f"http://{LOOPBACK}:{args.dashboard_port}"
        init_args.proxy_url = proxy_default
        out("Dry run: the diff of every file quickstart would change.")
        rc = wiring.run_init(init_args, **kw)
        out("dry run: nothing was written and no stack was started")
        return rc
    args.governance = preset["governance"]
    args._quickstart = True
    rc = run_up(args, out)
    if rc != 0:
        return rc
    st = read_state(home) or {}
    init_args.dashboard = (st.get("dashboard") or {}).get("url")
    init_args.proxy_url = (st.get("proxy") or {}).get("url")
    init_args.workspace = st.get("workspace")
    out("")
    out("Wiring (the one diff below covers every file; nothing is written until you confirm):")
    cl = client or wiring.DashboardClient(init_args.dashboard or "")
    kw["client"] = cl
    rc = wiring.run_init(init_args, **kw)
    if rc != 0:
        out("aq quickstart: the stack is up but nothing was wired; run `aq quickstart` again (`aq doctor` checks it), or `aq quickstart --undo` to stop it.")
        return rc
    url = (st.get("dashboard") or {}).get("url", f"http://{LOOPBACK}:{DEFAULT_DASHBOARD_PORT}")
    proofs = _prove(mode, st, args, init_args, cl, env, verify, verify_embedded, same_app)
    out("")
    for line in proofs["lines"](preset["governance"]):
        out(line)
    if not proofs["ok"]:
        out("aq quickstart: the proof failed; nothing is undone. `aq doctor` shows every check; `aq quickstart --undo` restores your files.")
        return 1
    link = _signin_link(cl, proofs["first"])
    out("")
    out(f"See it: {link or url}")
    if link and not getattr(args, "no_browser", False):
        try:
            import webbrowser
            webbrowser.open(link)
        except Exception:  # noqa: BLE001
            pass
    out("  (one use, valid 5 minutes, opens only on this machine; the admin password stays in its file)" if link
        else f"  sign in as admin ({url}) -> Runs: your request is the newest row")
    if mode == "proxy":
        for line in qs.sdk_env_lines(init_args.proxy_url or "", rows, getattr(args, "_found", None)):
            out(line)
    if mode == "embedded":
        out(f"Next: add `{qs.import_line()}` at the top of your application and run it.  Undo everything: aq quickstart --undo")
    else:
        out("Next: restart Claude Code (or your client) so it picks up the proxy"
            + (f", and add `{qs.import_line()}` to your application" if mode == "hybrid" else "") + ".  Undo everything: aq quickstart --undo")
    return 0


def _choose_mode(args: Any, preset: dict, rows: list, project_dir: Path, ask: Optional[Callable], out: Callable) -> str:
    """The mode: `--mode`, else the core's proposal (a Python project and no CLI agent proposes `embedded`); a proposal that
    differs from the preset's default is confirmed once (Enter takes it) unless `--yes` or `--dry-run`."""
    from context_compiler import quickstart as qs, wiring
    named = getattr(args, "mode", None)
    if named:
        return qs.parse_mode(named)
    py = bool(wiring.detect(project_dir, Path.home() / ".claude" / "settings.json", Path.home() / ".codex" / "config.toml").get("python_project"))
    proposed = qs.propose_mode(preset["mode"], rows, py)
    if proposed != preset["mode"] and not getattr(args, "yes", False) and not getattr(args, "dry_run", False):
        question = (f"No Claude Code or Codex found, but this is a Python project: govern it from inside the application? "
                    f"Mode [{proposed}] (one of {', '.join(qs.mode_choices())}; Enter = {proposed}): ")
        try:
            answer = str((ask or input)(question)).strip()
        except EOFError:
            answer = ""
        if answer:
            try:
                return qs.parse_mode(answer)
            except ValueError as e:
                out(f"aq quickstart: {e}; using {proposed}")
    return proposed


def _prove(mode: str, st: dict, args: Any, init_args: Any, cl: Any, env: Optional[dict], verify: Optional[Callable],
           verify_embedded: Optional[Callable], same_app: Optional[Callable]) -> dict:
    """The proof(s) of a mode: proxy -> one request through the proxy; embedded -> the application's own call in a child
    process; hybrid -> both, and both runs must belong to ONE application. Returns `{ok, first, lines(governance)}`."""
    from context_compiler import quickstart as qs
    proofs = []
    if mode in ("proxy", "hybrid"):
        proofs.append((verify or _verify_governed)(st, args, init_args, cl, env))
    if mode in ("embedded", "hybrid"):
        proofs.append((verify_embedded or _verify_embedded)(st, args, init_args, cl, env))
    mismatch = False
    if mode == "hybrid" and all(p.ok for p in proofs):
        app_id = proofs[1].application_id
        check = same_app or _same_application
        mismatch = not check(st, init_args, cl, proofs[0], proofs[1])
        if mismatch:
            proofs.append(qs.Proof(False, "application_mismatch", runtime="embedded", application_id=app_id))
    ok = all(p.ok for p in proofs)
    _record_proof(st, ok, "" if ok else next((p.stage for p in proofs if not p.ok), ""))

    def lines(governance: str) -> list:
        out = [ln for p in proofs for ln in p.lines(governance)]
        if ok and mode == "hybrid":
            out.append(qs.hybrid_line(proofs[1].application_id))
        return out

    return {"ok": ok, "first": proofs[0], "lines": lines}


def proof_file(home: Path) -> Path:
    return home / "proof.json"


def _record_proof(st: dict, ok: bool, stage: str) -> None:
    """Remember how the last quickstart proof ended, so the provider-key warning is shown only when the proof really failed for
    lack of a key (a subscription-login user's proof succeeds without one). Best effort."""
    try:
        Path(st["home"]).joinpath("proof.json").write_text(json.dumps({"ok": bool(ok), "stage": stage}), encoding="utf-8")
    except (OSError, KeyError, TypeError):
        pass


def _application(init_args: Any) -> str:
    from pathlib import Path as _P
    return init_args.application or _P(init_args.project_dir or os.getcwd()).resolve().name or "app"


def _verify_embedded(st: dict, args: Any, init_args: Any, cl: Any, env: Optional[dict]) -> Any:
    """The real embedded proof: a child process (the application) governs itself against the dashboard and makes one call to a
    scripted provider started here for the purpose; the run is read back. No proxy, no key, no spend."""
    from context_compiler import quickstart as qs
    from context_compiler import scratch_stack as scs
    from context_compiler import wiring
    dash = (st.get("dashboard") or {}).get("url", "")
    ws = st.get("workspace", WORKSPACE_ID)
    try:
        bearer = cl.bearer()
        app_id = cl.ensure_application(ws, _application(init_args), "embedded")["application_id"]
    except wiring.WiringError:
        return qs.Proof(False, "dashboard_down", runtime="embedded")
    project = Path(init_args.project_dir or os.getcwd())
    provider = scs.ScriptedProvider(0).start()
    try:
        http = lambda m, u, b, hd, t: scs.http_json(m, u, b, hd, timeout=t)  # noqa: E731
        return qs.verify_embedded(dashboard=dash, workspace=ws, application_id=app_id, bearer=bearer, http=http,
                                  probe=lambda: qs.run_probe(project, provider.url))
    finally:
        provider.stop()


def _same_application(st: dict, init_args: Any, cl: Any, proxy_proof: Any, embedded_proof: Any) -> bool:
    from context_compiler import quickstart as qs
    from context_compiler import scratch_stack as scs
    from context_compiler import wiring
    ws = st.get("workspace", WORKSPACE_ID)
    try:
        app_id = cl.ensure_application(ws, _application(init_args), "both")["application_id"]
        bearer = cl.bearer()
    except wiring.WiringError:
        return False
    http = lambda m, u, b, hd, t: scs.http_json(m, u, b, hd, timeout=t)  # noqa: E731
    return qs.same_application(dashboard=(st.get("dashboard") or {}).get("url", ""), workspace=ws, application_id=app_id, bearer=bearer,
                               proxy_run=proxy_proof.run_id, embedded_run=embedded_proof.run_id, http=http)


def _verify_governed(st: dict, args: Any, init_args: Any, cl: Any, env: Optional[dict]) -> Any:
    """The real proof: one request through the proxy, the run read back. Uses the sign-in `run_init` just made and the proxy
    token wiring wrote; nothing secret is printed."""
    from context_compiler import quickstart as qs, wiring
    from context_compiler import scratch_stack as scs
    dash = (st.get("dashboard") or {}).get("url", "")
    ws = st.get("workspace", WORKSPACE_ID)
    try:
        bearer = cl.bearer()
        settings = Path(getattr(init_args, "claude_settings", None) or Path.home() / ".claude" / "settings.json")
        token = wiring._token_of(wiring._claude_env(settings).get("ANTHROPIC_CUSTOM_HEADERS", ""))
        if not token:
            name = init_args.application or Path(init_args.project_dir or os.getcwd()).resolve().name or "app"
            token = cl.mint_proxy_token(ws, cl.ensure_application(ws, name, "proxy", "claude_code")["application_id"])["token"]
    except wiring.WiringError:
        return qs.Proof(False, "dashboard_down")
    http = lambda m, u, b, hd, t: scs.http_json(m, u, b, hd, timeout=t)  # noqa: E731
    return qs.verify_governed(dashboard=dash, proxy_url=(st.get("proxy") or {}).get("url", ""), token=token,
                              api_key=(env if env is not None else os.environ).get("ANTHROPIC_API_KEY", ""), bearer=bearer, http=http)


def _signin_link(cl: Any, proof: Any) -> Optional[str]:
    """A one-time sign-in link to the proven run, or None (the dashboard then shows its normal sign-in)."""
    from context_compiler import wiring
    try:
        return cl.signin_link("/runs/" + proof.run_id).get("url")
    except wiring.WiringError:
        return None


def run_status(args: Any, out: Callable = print) -> int:
    st = status(_home(args))
    if getattr(args, "json", False):
        out(json.dumps(st, indent=2))
    else:
        if st["running"] == "none" and not st["services"]:
            out("not running (start it with: cc up)")
        else:
            for name, s in st["services"].items():
                out(f"{'UP  ' if s['up'] else 'DOWN'} {name:<10} {s['url']}")
            db = st.get("database") or {}
            out(f"{'UP  ' if db.get('up') else 'DOWN'} {'database':<10} {db.get('where')} ({db.get('name')})")
            if st["running"] != "all":
                out("something is down: `cc up` starts what is missing")
    return {"all": 0, "partial": 1, "none": 2}[st["running"]]


def run_down(args: Any, out: Callable = print) -> int:
    done = down(_home(args), out)
    out("stopped" if done else "nothing to stop (no stack recorded; start one with: cc up)")
    return 0
