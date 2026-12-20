"""A Postgres for the local stack (`cc up`, `cc demo`): the simplest one that is safe, found in this order.

1. an admin DSN you give (`--dsn` / `CC_UP_DSN` / `CC_DEMO_DSN`): used as is, nothing is started;
2. an embedded Postgres, when the optional `pgserver` package is installed (`pip install "agentqila[local]"`):
   its bundled server binaries, a data directory under the stack's state directory, loopback only, a random superuser
   password kept in an owner-only file;
3. Docker, when it is installed and running: a container (`cc-postgres`, volume `cc-postgres-data`) published on loopback only;
4. otherwise a refusal that says what to do (never a traceback).

The dashboard's storage layer is Postgres only (row-level security, hundreds of tables, `psycopg`), so a lighter store
such as SQLite is not an option; an embedded Postgres is the lightest real one. Nothing here prints a password. This
module only starts and stops servers; it makes no product decision.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 54329
DEFAULT_CONTAINER = "cc-postgres"
DEFAULT_VOLUME = "cc-postgres-data"
DOCKER_IMAGE = "postgres:16"
_NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class PgError(RuntimeError):
    """No usable Postgres; the message says what to do and holds no secret."""


@dataclass
class Pg:
    """A running Postgres. `admin_dsn` connects as a superuser (it creates databases and roles); never print it."""
    kind: str  # "dsn" | "embedded" | "docker"
    admin_dsn: str
    where: str  # what to show a person: "embedded Postgres in <dir>", "Docker container cc-postgres", "your server"
    state: Optional[dict] = None  # how to stop it again (no secret)

    def stop(self) -> None:
        stop(self)


def _private_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _free_port(preferred: int) -> int:
    for p in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind((LOOPBACK, p))
            except OSError:
                continue
            return s.getsockname()[1]
    raise PgError("no free local port")


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((LOOPBACK, port)) == 0


def _wait_ready(dsn: str, seconds: float = 60.0) -> None:
    import psycopg
    end = time.time() + seconds
    last = ""
    while time.time() < end:
        try:
            psycopg.connect(dsn, connect_timeout=2).close()
            return
        except Exception as exc:  # noqa: BLE001
            last = type(exc).__name__
            time.sleep(0.5)
    raise PgError(f"Postgres did not become ready in {int(seconds)} s ({last}); see the log next to its data directory")


# ---------------------------------------------------------------- embedded (pgserver's bundled binaries)

def embedded_available() -> bool:
    try:
        import pgserver  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _bin(name: str) -> str:
    from pgserver._commands import POSTGRES_BIN_PATH
    exe = Path(POSTGRES_BIN_PATH) / (name + (".exe" if os.name == "nt" else ""))
    if not exe.is_file():
        raise PgError(f"the embedded Postgres is incomplete (missing {name}); reinstall pgserver")
    return str(exe)


def _run(cmd: list, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=_NOWINDOW)


def _run_detached(cmd: list, out_file: Path, timeout: float = 90) -> tuple:
    """Run a command that leaves a daemon behind (`pg_ctl start`) and return (exit code, what it printed). Its output goes to a FILE,
    never a pipe: the daemon inherits the standard handles, and a pipe it keeps open would make this wait for it for ever (the
    server stays up, so the pipe never reaches end of file)."""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with out_file.open("wb") as f:
        try:
            rc = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=timeout,
                                creationflags=_NOWINDOW).returncode
        except subprocess.TimeoutExpired:
            rc = 124
    try:
        return rc, out_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rc, ""


def initdb_timeout() -> float:
    """Seconds `initdb` may take: `CC_PG_INITDB_TIMEOUT`, default 900 (a first start on a slow disk with antivirus took 3.5 minutes)."""
    try:
        v = float(os.environ.get("CC_PG_INITDB_TIMEOUT") or 900)
    except ValueError:
        return 900.0
    return v if v > 0 else 900.0


def _initdb(data: Path, pwfile: Path, user: str) -> None:
    """Make the data directory. A failure or timeout removes the half-made directory (so a retry starts clean) and raises PgError."""
    limit = initdb_timeout()
    print(f"first start sets up a local database; this can take a few minutes (up to {int(limit)} s) ...", flush=True)
    if data.exists() and not (data / "PG_VERSION").is_file():
        shutil.rmtree(data, ignore_errors=True)  # left by an earlier interrupted attempt: never a finished cluster
    pw = secrets.token_urlsafe(24)
    _private_write(pwfile, pw)
    try:
        init = _run([_bin("initdb"), "-D", str(data), "-U", user, "--auth=scram-sha-256", "--pwfile", str(pwfile),
                     "-E", "UTF8", "--no-locale", "--no-sync"], timeout=limit)  # fsync pass: 10-30 s on Windows, empty cluster
    except subprocess.TimeoutExpired:
        shutil.rmtree(data, ignore_errors=True)
        raise PgError(f"the embedded Postgres took more than {int(limit)} s to initialise (slow disk or antivirus scanning it). "
                      f"Run `cc up` again (the half-made directory was removed), set CC_PG_INITDB_TIMEOUT=<seconds> for "
                      f"longer, or pass --dsn / --db docker") from None
    if init.returncode != 0:
        shutil.rmtree(data, ignore_errors=True)
        lines = (init.stderr or init.stdout).strip().splitlines() or ["no output"]
        raise PgError("initdb failed: " + lines[-1][:200])


def _embedded(state_dir: Path, port: Optional[int]) -> Pg:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise PgError("Postgres refuses to run as root: run `cc up` as a normal user (or pass --dsn)")
    base = state_dir / "pg"
    data, pwfile, portfile, log = base / "data", base / "superuser.pw", base / "port", base / "server.log"
    base.mkdir(parents=True, exist_ok=True)
    user = "cc"
    if not (data / "PG_VERSION").is_file():
        _initdb(data, pwfile, user)
    try:
        pw = pwfile.read_text(encoding="utf-8").strip()
    except OSError:
        raise PgError(f"the embedded Postgres password file {pwfile} is missing; remove {data} to start over "
                      "(this deletes its data)") from None
    use = port or (int(portfile.read_text().strip()) if portfile.is_file() else DEFAULT_PORT)
    running = (data / "postmaster.pid").is_file() and _listening(use)
    if not running:
        if _listening(use):
            use = _free_port(0)
        _private_write(portfile, str(use))
        code, said = _run_detached([_bin("pg_ctl"), "-D", str(data), "-w", "-t", "60", "-l", str(log), "-o",
                                    f"-p {use} -h {LOOPBACK}", "start"], base / "pg_ctl.out", timeout=90)
        if code != 0:
            raise PgError("the embedded Postgres did not start: " + said.strip()[-300:] + f" (log: {log})")
    dsn = f"postgresql://{user}:{pw}@{LOOPBACK}:{use}/postgres"
    _wait_ready(dsn)
    return Pg("embedded", dsn, f"embedded Postgres in {base}", {"data": str(data)})


# ---------------------------------------------------------------- Docker

def docker_available() -> bool:
    exe = shutil.which("docker")
    if not exe:
        return False
    try:
        return subprocess.run([exe, "info"], capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
                              creationflags=_NOWINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker(*args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    return _run(["docker", *args], timeout=timeout)


def _docker_container(state_dir: Path, port: Optional[int], name: str, volume: Optional[str]) -> Pg:
    base = state_dir / "pg"
    cred = base / "docker.json"
    inspect = _docker("inspect", "--format", "{{.State.Running}}", name)
    exists = inspect.returncode == 0
    if exists:
        try:
            meta = json.loads(cred.read_text(encoding="utf-8"))
            pw, use = meta["password"], int(meta["port"])
        except (OSError, ValueError, KeyError):
            raise PgError(f"a Docker container named {name} exists but this stack did not create it (no password on file in "
                          f"{cred}); remove it (`docker rm -f {name}`) or pass --dsn / --container with another name") from None
        if inspect.stdout.strip() != "true":
            started = _docker("start", name)
            if started.returncode != 0:
                raise PgError(f"could not start container {name}: {started.stderr.strip()[:200]}")
    else:
        pw = secrets.token_urlsafe(24)
        use = _free_port(port or DEFAULT_PORT)
        made = _docker("run", "-d", "--name", name, "--label", "cc.managed=up", "-e", "POSTGRES_USER=cc",
                       "-e", f"POSTGRES_PASSWORD={pw}", "-p", f"{LOOPBACK}:{use}:5432",
                       *(["-v", f"{volume}:/var/lib/postgresql/data"] if volume else []), DOCKER_IMAGE, timeout=900)
        if made.returncode != 0:
            raise PgError("could not start the Postgres container: " + (made.stderr or made.stdout).strip()[-300:])
        _private_write(cred, json.dumps({"password": pw, "port": use, "container": name}))
    dsn = f"postgresql://cc:{pw}@{LOOPBACK}:{use}/postgres"
    _wait_ready(dsn)
    return Pg("docker", dsn, f"Docker container {name}", {"container": name})


# ---------------------------------------------------------------- the choice

NO_POSTGRES = ("no Postgres available. Pick one:\n"
               "  1. pip install \"agentqila[local]\"   (an embedded Postgres, no Docker needed)\n"
               "  2. start Docker Desktop / the Docker daemon and run this again\n"
               "  3. pass an admin DSN of a Postgres you run: --dsn postgresql://USER:PASSWORD@HOST:PORT/postgres")


def provide(state_dir: Path, *, dsn: Optional[str] = None, kind: str = "auto", port: Optional[int] = None,
            container: str = DEFAULT_CONTAINER, volume: Optional[str] = DEFAULT_VOLUME) -> Pg:
    """A running Postgres (see the module docs for the order). `kind`: auto | embedded | docker (a DSN always wins).
    `volume=None` makes a Docker container throwaway (no named volume; remove it with `stop(pg, remove=True)`)."""
    if kind not in ("auto", "embedded", "docker"):
        raise PgError("--db must be auto, embedded or docker")
    if dsn:
        return Pg("dsn", dsn, "the Postgres you named")
    if kind in ("auto", "embedded") and embedded_available():
        return _embedded(Path(state_dir), port)
    if kind == "embedded":
        raise PgError("the embedded Postgres needs the pgserver package: pip install \"agentqila[local]\"")
    if kind in ("auto", "docker") and docker_available():
        return _docker_container(Path(state_dir), port, container, volume)
    raise PgError(NO_POSTGRES)


def stop(pg: Pg, *, remove: bool = False) -> None:
    """Stop what `provide` started (an admin DSN is not ours to stop). `remove`: also delete a container."""
    if pg.kind == "embedded" and pg.state:
        _run([_bin("pg_ctl"), "-D", pg.state["data"], "-m", "fast", "-w", "-t", "30", "stop"], timeout=60)
    elif pg.kind == "docker" and pg.state:
        _docker("rm", "-f", pg.state["container"]) if remove else _docker("stop", pg.state["container"], timeout=60)


def running_state(state_dir: Path) -> Optional[Pg]:
    """The Postgres a previous `cc up` started under `state_dir`, if it is still up (for `cc down` / `cc status`); None
    otherwise. Starts nothing."""
    base = Path(state_dir) / "pg"
    data = base / "data"
    if (data / "postmaster.pid").is_file():
        try:
            return Pg("embedded", "", f"embedded Postgres in {base}", {"data": str(data)})
        except Exception:  # noqa: BLE001
            return None
    try:
        meta = json.loads((base / "docker.json").read_text(encoding="utf-8"))
        return Pg("docker", "", f"Docker container {meta['container']}", {"container": meta["container"]})
    except (OSError, ValueError, KeyError):
        return None


def with_database(admin_dsn: str, name: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    return make_conninfo(**{**conninfo_to_dict(admin_dsn), "dbname": name})


def ensure_database(admin_dsn: str, name: str) -> bool:
    """CREATE DATABASE `name` when it is missing. True when it was created."""
    import re

    import psycopg
    from psycopg import sql
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name or ""):
        raise PgError("a database name is lowercase letters, digits and underscores")
    with psycopg.connect(admin_dsn, autocommit=True) as c:
        if c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            return False
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        return True


def python_for_children() -> str:
    return sys.executable
