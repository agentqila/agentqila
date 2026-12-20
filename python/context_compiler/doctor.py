"""`agentqila doctor`: read-only health checks over a running install (plan 2026-11-05 operate-and-connect, OC2).

This module only GATHERS FACTS (sockets, one read-only database session, environment, file modes, free disk). What
the facts mean is decided in Rust (`crates/cc-scale/src/doctor.rs`, through `_core.doctor_evaluate`): the verdict
rules, the version and handshake comparison, the key-fingerprint comparison, the configuration verdicts and the exit
code. A check this host cannot gather answers `fail` with code `check_error` (the exception's type name only) or
`timeout`, never a traceback.

Guarantees (tests pin each one):

- Never writes: the database session is `read_only`, statements are SELECTs, nothing is created; HTTP is GET (HEAD
  to a provider host only with `--network`); no file is opened for writing.
- Never prints a secret: environment values are handed to Rust to be judged and only the variable name and a code
  come back; a key file's contents are never read (only its mode); key fingerprints are compared, not shown; a DSN is
  never shown (an unreachable database is reported by code).
- Bounded: every socket has a timeout, every check runs in its own thread, and the whole run stops waiting at
  `DEADLINE_S` (a check that has not answered by then is `timeout`).
- Works in local mode (no shared tables: those checks answer `na`) and shared mode.
"""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DEADLINE_S = 14.0  # two probes in one check at HTTP_TIMEOUT_S each fit
HTTP_TIMEOUT_S = 5.0  # a build-heavy host answered /__cc_ready slower than 2 s
DB_TIMEOUT_S = 3
MAX_BODY = 4 << 20
#: Hosts probed with `--network`: the upstream's host only (a HEAD, no credential, no body).
DEFAULT_UPSTREAM = "https://api.anthropic.com"
REPORT_ORDER = None  # set lazily from the core (`_core.doctor_checks()`)
_TRUE = ("1", "true", "yes", "on")

STATE_DIR = ".context-compiler"  # under the home directory
#: Key files this install may hold: (label, environment variable naming a path or None, default path).
KEY_FILES = (
    ("vault", "CC_VAULT_KEY_PATH", f"{STATE_DIR}/vault.key"),
    ("checkpoint", "CC_CHECKPOINT_KEY_FILE", f"{STATE_DIR}/checkpoint.key"),
    ("dashboard_secret", "CC_DASHBOARD_SECRET_PATH", f"{STATE_DIR}/dashboard-secret.key"),
    ("attach", "CC_ATTACH_KEY_PATH", f"{STATE_DIR}/attach.key"),
    ("handoff", "CC_HANDOFF_KEY_PATH", None),
    ("telemetry", "CC_TELEMETRY_KEY_PATH", None),
    ("secret_key_file", "CC_SECRET_KEY_FILE", None),
    ("encryption_key_file", "CC_ENCRYPTION_KEY_FILE", None),
    ("vault_key_file", "CC_VAULT_KEY_FILE", None),
    ("single_use_key_file", "CC_SINGLE_USE_KEY_FILE", None),
)


# ── small helpers ────────────────────────────────────────────────────────────────────────────────────────────────

def _core():
    from context_compiler import _core
    return _core


def _flag(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in _TRUE


def _int_or_none(raw: Optional[str], default: int) -> Optional[int]:
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return None


class Http:
    """GET (or HEAD) with a short timeout, ignoring HTTP(S)_PROXY. `get(url) -> (status | None, json | None)`;
    None for the status means nothing answered."""

    def __init__(self, timeout: float = HTTP_TIMEOUT_S):
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, url: str, method: str = "GET") -> tuple:
        req = urllib.request.Request(url, method=method, headers={"Accept": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout) as r:  # noqa: S310 - the operator's own services
                status, raw = r.status, r.read(MAX_BODY) if method == "GET" else b""
        except urllib.error.HTTPError as e:
            status, raw = e.code, (e.read(MAX_BODY) if method == "GET" else b"")
        except (urllib.error.URLError, OSError, ValueError):
            return None, None
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        return status, body if isinstance(body, dict) else None

    def get(self, url: str) -> tuple:
        return self.request(url, "GET")

    def head(self, url: str) -> tuple:
        return self.request(url, "HEAD")


class Gatherer:
    """Facts for each check. Every `facts_<id>()` returns a JSON-able dict for `_core.doctor_evaluate(<id>, ...)`.
    Tests replace the I/O (`http`, `connect`, `env`, `home`, `disk_free`, `now`) or a whole `facts_*` method."""

    def __init__(self, env: Optional[dict] = None, *, http: Optional[Http] = None, mode: Optional[str] = None,
                 proxy_url: Optional[str] = None, dashboard_url: Optional[str] = None, dsn: Optional[str] = None,
                 network: bool = False, tls_terminated: bool = False, backup_dir: Optional[str] = None,
                 connect: Optional[Callable[[str], Any]] = None, disk_free: Optional[Callable[[str], int]] = None,
                 home: Optional[Path] = None, now: Callable[[], float] = time.time):
        self.env = dict(os.environ if env is None else env)
        self.http = http or Http()
        self.network, self.tls_terminated, self.backup_dir = network, tls_terminated, backup_dir
        self._connect = connect or self._psycopg_connect
        self._disk_free = disk_free or (lambda p: shutil.disk_usage(p).free)
        self.home = home or Path.home()
        self.now = now
        self._lock = threading.Lock()
        self._memo: Dict[str, Any] = {}
        host = (self.env.get("CC_PROXY_HOST") or "").strip() or "127.0.0.1"
        self._bind_loopback = host in ("127.0.0.1", "::1", "localhost")
        self._probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        self.proxy_port = _int_or_none(self.env.get("CC_PROXY_PORT"), 8760)
        self.dashboard_port = _int_or_none(self.env.get("CC_DASHBOARD_PORT"), 8741)
        self.proxy_url = (proxy_url or f"http://{self._probe_host}:{self.proxy_port or 8760}").rstrip("/")
        self.dashboard_url = (dashboard_url or f"http://127.0.0.1:{self.dashboard_port or 8741}").rstrip("/")
        self.dsn = dsn if dsn is not None else self._resolve_dsn()
        self.mode = mode or self._resolve_mode()

    # ── resolution ──
    def _resolve_dsn(self) -> str:
        """The DSN the way the services find it (CC_PROXY_DSN, CC_METRICS_DSN(_FILE), cc.config.json metrics_dsn).
        Read, never printed."""
        for name in ("CC_PROXY_DSN", "CC_METRICS_DSN"):
            v = (self.env.get(name) or "").strip()
            if v:
                return v
        path = (self.env.get("CC_METRICS_DSN_FILE") or "").strip()
        if path:
            try:
                return Path(path).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        for cfg in (Path(self.env.get("CC_CONFIG") or self.env.get("CC_CONFIG_PATH") or "cc.config.json"),
                    self.home / ".cc.config.json"):
            try:
                v = json.loads(cfg.read_text(encoding="utf-8")).get("metrics_dsn")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    def _resolve_mode(self) -> str:
        raw = (self.env.get("CC_INSTALL_MODE") or "").strip().lower()
        if raw in ("local", "shared"):
            return raw
        return "local" if self._bind_loopback else "shared"

    @staticmethod
    def _psycopg_connect(dsn: str) -> Any:
        import psycopg
        conn = psycopg.connect(dsn, connect_timeout=DB_TIMEOUT_S, autocommit=False,
                               options="-c statement_timeout=2000 -c default_transaction_read_only=on")
        conn.read_only = True
        return conn

    # ── memoised probes (one per run) ──
    def _once(self, key: str, fn: Callable[[], Any]) -> Any:
        with self._lock:
            if key in self._memo:
                return self._memo[key]
        value = fn()
        with self._lock:
            return self._memo.setdefault(key, value)

    def proxy_probe(self) -> dict:
        def go():
            live, _ = self.http.get(self.proxy_url + "/__cc_live")
            if live is None:  # nothing listens: no point waiting on two more probes
                return {"reachable": False, "live": None, "ready": None, "ready_checks": [], "status": None}
            ready, ready_body = self.http.get(self.proxy_url + "/__cc_ready")
            status_code, status = self.http.get(self.proxy_url + "/__cc_status")
            return {"reachable": live is not None or ready is not None, "live": live, "ready": ready,
                    "ready_checks": [c for c in (ready_body or {}).get("checks", []) if isinstance(c, str)]
                    if isinstance(ready_body, dict) else [],
                    "status": status if status_code == 200 else None}
        return self._once("proxy", go)

    def dashboard_probe(self) -> dict:
        def go():
            live, _ = self.http.get(self.dashboard_url + "/api/live")
            if live is None:
                return {"reachable": False, "live": None, "ready": None, "ready_checks": [], "install_mode": None}
            ready, body = self.http.get(self.dashboard_url + "/api/ready")
            health_code, health = self.http.get(self.dashboard_url + "/api/health")
            checks = body.get("checks", []) if isinstance(body, dict) else []
            return {"reachable": live is not None or ready is not None, "live": live, "ready": ready,
                    "ready_checks": [c for c in checks if isinstance(c, str)],
                    "install_mode": (health or {}).get("install_mode") if health_code == 200 else None}
        return self._once("dashboard", go)

    def db_probe(self) -> dict:
        """One read-only session: tables, migrations, the database clock, replica rows, privacy settings."""
        def go():
            out: dict = {"configured": bool(self.dsn), "reachable": False, "missing_tables": [], "migrations": None,
                         "skew_s": None, "replicas": [], "privacy": None}
            if not self.dsn:
                return out
            try:
                conn = self._connect(self.dsn)
            except Exception:  # noqa: BLE001 - the reason is not shown (it may carry the DSN)
                return out
            try:
                out["reachable"] = True
                need = ["cc_runs", "cc_workspaces", "cc_schema_migrations"]
                if self.mode == "shared":
                    need += ["cc_dataplane_replicas", "cc_dataplane_replica_state"]
                have = {}
                for t in need + ["cc_privacy_settings"]:
                    have[t] = bool(conn.execute("SELECT to_regclass(%s) IS NOT NULL", (t,)).fetchone()[0])
                out["missing_tables"] = [t for t in need if not have[t]]
                if have["cc_schema_migrations"]:
                    out["migrations"] = int(conn.execute("SELECT count(*) FROM cc_schema_migrations").fetchone()[0])
                t0 = self.now()
                db_now = float(conn.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp())::float8").fetchone()[0])
                t1 = self.now()
                out["skew_s"] = db_now - (t0 + t1) / 2.0  # the round trip is split evenly
                if self.mode == "shared" and not out["missing_tables"]:
                    rows = conn.execute(
                        """SELECT r.replica_id, r.kind, COALESCE(s.key_fps, '{}'::jsonb), COALESCE(s.ready, FALSE),
                                  EXTRACT(EPOCH FROM (clock_timestamp() - r.heartbeat_at))::float8,
                                  COALESCE(s.sync_errors, 0)
                           FROM cc_dataplane_replicas r
                           LEFT JOIN cc_dataplane_replica_state s ON s.replica_id = r.replica_id
                           WHERE r.heartbeat_at > NOW() - interval '1 day' ORDER BY r.started_at LIMIT 64""").fetchall()
                    out["replicas"] = [{"replica": a, "kind": b, "key_fps": c if isinstance(c, dict) else {},
                                        "ready": bool(d), "heartbeat_age_s": float(e), "sync_errors": int(f)}
                                       for a, b, c, d, e, f in rows]
                if self.mode == "shared":  # install.admins: other organizations, and which install admins SSO made
                    from context_compiler.dashboard import scope as _scope
                    try:
                        out["several_orgs"] = _scope.several_orgs(conn)
                        out["sso_admins"] = sorted(n for n in _scope.install_admins(self.env) if not _scope.is_local_account(conn, n))
                    except Exception:  # noqa: BLE001 - unknown
                        conn.rollback()
                if have["cc_privacy_settings"]:
                    rows = conn.execute("SELECT scope, mode FROM cc_privacy_settings").fetchall()
                    out["privacy"] = [str(m) for _, m in rows if m]  # '' = a row for command-capture flags only
            except Exception:  # noqa: BLE001
                out["partial"] = True
            finally:
                try:
                    conn.rollback()
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
            return out
        return self._once("db", go)

    # ── the checks ──
    def facts_database(self) -> dict:
        d = self.db_probe()
        return {"mode": self.mode, "configured": d["configured"], "reachable": d["reachable"],
                "missing_tables": d["missing_tables"], "migrations": d["migrations"]}

    def facts_proxy(self) -> dict:
        p = self.proxy_probe()
        return {k: p[k] for k in ("reachable", "live", "ready", "ready_checks")}

    def facts_dashboard(self) -> dict:
        p = self.dashboard_probe()
        return {k: p[k] for k in ("reachable", "live", "ready", "ready_checks")}

    def facts_proxy_status(self) -> dict:
        from context_compiler import versioning
        st = self.proxy_probe()["status"]
        if not isinstance(st, dict):
            return {"available": False}
        loader = st.get("loader") if isinstance(st.get("loader"), dict) else None
        build = st.get("core_build") if isinstance(st.get("core_build"), dict) else None
        out: dict = {"available": True, "doctor_version": versioning.info()["version"],
                     "version": st.get("version") if isinstance(st.get("version"), dict) else None,
                     "core_build": ({"status": str(build.get("status", "")), "warnings": list(build.get("warnings") or [])}
                                    if build else None),
                     "loader": ({"failures": int(loader.get("failures") or 0), "last_error": bool(loader.get("last_error")),
                                 "rules_error": bool(loader.get("rules_error")), "error": bool(loader.get("error"))}
                                if loader else None),
                     "guard_enabled": st.get("guard_enabled") if isinstance(st.get("guard_enabled"), bool) else None,
                     "tool_decisions": ({"enabled": bool(st["tool_decisions"].get("enabled"))}
                                        if isinstance(st.get("tool_decisions"), dict) else None),
                     "secret_guard": ({"available": bool(st["secret_guard"].get("available"))}
                                      if isinstance(st.get("secret_guard"), dict) else None)}
        return out

    def facts_build(self) -> dict:
        from context_compiler import _build, versioning
        info = versioning.info()
        b = _build.status()
        st = self.proxy_probe()["status"]
        pv = st.get("version") if isinstance(st, dict) and isinstance(st.get("version"), dict) else None
        return {"version": info["version"], "core_version": info["core"], "commit": info["commit"],
                "build_status": str(b.get("status", "error")), "build_warnings": list(b.get("warnings") or []),
                "strict": (self.env.get("CC_CORE_STRICT") or "").strip() == "1",
                "proxy": ({"core": str(pv.get("core", "")), "commit": str(pv.get("commit", "unknown"))} if pv else None)}

    def facts_keys(self) -> dict:
        d = self.db_probe()
        st = self.proxy_probe()["status"]
        mism = None
        if isinstance(st, dict) and isinstance(st.get("scale"), dict) and isinstance(st["scale"].get("keys"), dict):
            m = st["scale"]["keys"].get("mismatch")
            mism = [x for x in m if isinstance(x, str)] if isinstance(m, list) else None
        return {"mode": self.mode, "allow_mismatch": (self.env.get("CC_ALLOW_KEY_MISMATCH") or "").strip() == "1",
                "replicas": [{"replica": r["replica"], "kind": r["kind"], "key_fps": r["key_fps"]}
                             for r in d["replicas"] if r["heartbeat_age_s"] <= 30.0], "status_mismatch": mism}

    def facts_key_files(self) -> dict:
        files = []
        for label, env_name, default in KEY_FILES:
            raw = (self.env.get(env_name) or "").strip() if env_name else ""
            path = Path(raw).expanduser() if raw else (self.home / default if default else None)
            if path is None:
                continue
            try:
                st = path.stat()
                files.append({"name": label, "exists": True, "mode": stat.S_IMODE(st.st_mode)})
            except OSError:
                files.append({"name": label, "exists": False})
        return {"posix": os.name == "posix", "files": files}

    def facts_config(self) -> dict:
        return {"env": {k: v for k, v in self.env.items() if k.startswith("CC_")}}

    def facts_outbound(self) -> dict:
        from context_compiler import outbound_url
        raw = (self.env.get("CC_OUTBOUND_PROXY") or "").strip()
        valid = True
        if raw:
            try:
                outbound_url.parse_outbound_proxy(raw)
            except Exception:  # noqa: BLE001 - the URL (it may carry credentials) is not shown
                valid = False
        tp = (self.env.get("CC_TRUSTED_PROXIES") or "").strip()
        entries = [p for p in tp.replace(" ", ",").split(",") if p.strip()]
        invalid = wildcard = 0
        for e in entries:
            try:
                if ipaddress.ip_network(e.strip(), strict=False).prefixlen == 0:
                    wildcard += 1
            except ValueError:
                invalid += 1
        return {"outbound": {"set": bool(raw), "valid": valid},
                "trusted": {"set": bool(entries), "entries": len(entries), "invalid": invalid, "wildcard": bool(wildcard)}}

    def facts_ports(self) -> dict:
        return {"proxy_port": self.proxy_port, "dashboard_port": self.dashboard_port}

    def facts_tls(self) -> dict:
        return {"loopback_bind": self._bind_loopback, "terminator_declared": self.tls_terminated}

    def facts_clock(self) -> dict:
        d = self.db_probe()
        return {"configured": d["configured"] and d["reachable"], "skew_s": d["skew_s"]}

    def facts_disk(self) -> dict:
        paths = [("state", self.home / STATE_DIR)]
        if self.backup_dir:
            paths.append(("backup", Path(self.backup_dir)))
        log = (self.env.get("CC_PROXY_DEBUG_LOG") or "").strip()
        if log and not _flag(log) and log not in ("0", "false", "no", "off"):
            paths.append(("debug_log", Path(log).expanduser().parent))
        out = []
        for label, p in paths:
            probe = p
            while not probe.exists() and probe.parent != probe:
                probe = probe.parent
            try:
                out.append({"name": label, "free_bytes": int(self._disk_free(str(probe)))})
            except OSError:
                out.append({"name": label, "free_bytes": None})
        return {"paths": out}

    def facts_replicas(self) -> dict:
        d = self.db_probe()
        return {"mode": self.mode, "replicas": d["replicas"]}

    def facts_identity_listener(self) -> dict:
        """Check `identity.listener`: the proxy's auth listener health (/__cc_status.attribution.listener), shapes and
        numbers only. An unreachable proxy and one that reports no listener are both `listener: None` (unknown)."""
        st = self.proxy_probe()["status"]
        att = st.get("attribution") if isinstance(st, dict) and isinstance(st.get("attribution"), dict) else None
        lst = att.get("listener") if att is not None and isinstance(att.get("listener"), dict) else None
        since = lst.get("seconds_since_healthy") if lst is not None else None
        return {"mode": self.mode,
                "listener": None if lst is None else {
                    "healthy": lst.get("healthy") is True,
                    "seconds_since_healthy": float(since) if isinstance(since, (int, float)) else None,
                    "unhealthy_episodes": int(lst.get("unhealthy_episodes") or 0)}}

    #: `name -> User or None`; None: the dashboard's user store (tests set a stub, never the real file)
    user_lookup: Optional[Callable[[str], Any]] = None

    def facts_install_admins(self) -> dict:
        """Check `install.admins`: in shared mode, whether the install holds more than one organization, whether
        CC_INSTALL_ADMINS is set, and per install administrator in force whether it is an active local account with
        the admin role (names only; nothing else about the accounts)."""
        if self.mode != "shared":
            return {"mode": self.mode}
        from context_compiler.dashboard import permissions, scope as _scope
        names = sorted(_scope.install_admins(self.env))
        d = self.db_probe()
        several, sso = d.get("several_orgs"), set(d.get("sso_admins") or ())
        env_set = bool((self.env.get(_scope.INSTALL_ADMINS_ENV) or "").strip())
        if several is not True:  # one organization (or unknown): the accounts do not matter
            return {"mode": self.mode, "several_orgs": several, "env_set": env_set, "admins": []}
        lookup = self.user_lookup
        if lookup is None:
            from context_compiler.dashboard.auth import UserStore
            from context_compiler.dashboard.security import users_path
            lookup = UserStore(users_path()).get_user

        def ok(n: str) -> bool:
            try:
                u = lookup(n)
            except Exception:  # noqa: BLE001
                return False
            return u is not None and bool(u.active) and permissions.org_admin(str(u.role)) and n not in sso
        return {"mode": self.mode, "several_orgs": several, "env_set": env_set,
                "admins": [{"name": n, "ok": ok(n)} for n in names]}

    def facts_compression_level_o0(self) -> dict:
        """Check `compression.level_o0`: the names of the client profiles in force whose level is O0 (the table as the
        core serialises it; `default` for the default profile). Names only, never other fields."""
        from context_compiler import client_profiles
        t = client_profiles.effective()
        names = [n for n, p in sorted((t.get("clients") or {}).items()) if isinstance(p, dict) and p.get("level") == "O0"]
        d = t.get("default_client")
        if isinstance(d, dict) and d.get("level") == "O0":
            names.append("default")
        return {"o0_profiles": names}

    def facts_content(self) -> dict:
        st = self.proxy_probe()["status"]
        rec = st.get("content_recording") if isinstance(st, dict) and isinstance(st.get("content_recording"), dict) else None
        store = bool(rec.get("store_content")) if rec else _flag(self.env.get("CC_PROXY_STORE_CONTENT"))
        prot = rec.get("content_protection") if rec else None
        priv = (self.env.get("CC_PRIVACY_MODE") or "").strip().lower() or "standard"
        order = {"standard": 0, "encrypted": 1, "sealed": 2}
        for m in self.db_probe().get("privacy") or []:  # the strictest of the org floor and workspace rows
            if order.get(m, -1) > order.get(priv, 0):
                priv = m
        key = (self.env.get("CC_ENCRYPTION_KEY") or "").strip()
        return {"store_content": store, "content_protection": prot, "privacy_mode": priv, "has_encryption_key": len(key) == 64}

    def facts_provider_keys(self) -> dict:
        cfg = False
        for p in (Path(self.env.get("CC_CONFIG") or "cc.config.json"), self.home / ".cc.config.json"):
            try:
                pk = json.loads(p.read_text(encoding="utf-8")).get("provider_keys")
                cfg = cfg or bool(pk)
            except (OSError, ValueError, AttributeError):
                pass
        return {"anthropic": bool((self.env.get("ANTHROPIC_API_KEY") or "").strip()),
                "openai": bool((self.env.get("OPENAI_API_KEY") or "").strip()), "config_refs": cfg}

    def facts_provider_network(self) -> dict:
        if not self.network:
            return {"network": False}
        up = (self.env.get("CC_UPSTREAM") or DEFAULT_UPSTREAM).strip()
        parts = urllib.parse.urlsplit(up)
        host = parts.hostname or ""
        results = []
        if host and parts.scheme in ("http", "https"):
            status, _ = self.http.head(f"{parts.scheme}://{parts.netloc}/")
            results.append({"host": host, "reachable": status is not None})  # any HTTP answer proves the route
        return {"network": True, "results": results}


# ── running ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _fixed(check: str, status: str, code: str, detail: str) -> dict:
    return {"id": check, "status": status, "code": code, "items": [], "detail": detail}


def run_checks(gatherer: Gatherer, only: Optional[List[str]] = None, deadline_s: float = DEADLINE_S,
               clock: Callable[[], float] = time.monotonic) -> List[dict]:
    """Every check (or `only`), each in its own daemon thread; stops waiting at `deadline_s`. Returns the verdict
    dicts in report order."""
    core = _core()
    ids = [c for c in core.doctor_checks() if only is None or c in only]
    results: Dict[str, dict] = {}

    def work(check: str) -> None:
        try:
            facts = getattr(gatherer, "facts_" + check.replace(".", "_"))()  # identity.listener -> facts_identity_listener
            results[check] = json.loads(core.doctor_evaluate(check, json.dumps(facts)))
        except Exception as e:  # noqa: BLE001 - only the type name leaves this function
            results[check] = _fixed(check, "fail", "check_error", f"the check could not run ({type(e).__name__})")

    threads = [threading.Thread(target=work, args=(c,), daemon=True, name="doctor-" + c) for c in ids]
    start = clock()
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, deadline_s - (clock() - start)))
    out = []
    for c in ids:
        out.append(results.get(c) or _fixed(c, "warn", "timeout", "the check did not finish in time"))
    return out


def summarize(results: List[dict]) -> dict:
    return json.loads(_core().doctor_summarize(json.dumps([r["status"] for r in results])))


def render_json(results: List[dict], summary: dict, mode: str) -> str:
    """`{version, mode, summary, checks: [{id, status, code, items, detail}]}`. Codes and names; never a value."""
    return json.dumps({"schema": 1, "mode": mode, "exit": summary["exit"],
                       "summary": {k: summary[k] for k in ("pass", "warn", "fail", "na")}, "checks": results},
                      indent=2, sort_keys=False)


_MARK = {"pass": "PASS", "warn": "WARN", "fail": "FAIL", "na": "n/a"}


def render_table(results: List[dict], summary: dict, mode: str) -> str:
    width = max((len(r["id"]) for r in results), default=4)
    lines = [f"agentqila doctor ({mode} mode)", ""]
    for r in results:
        names = []
        for it in r.get("items", []):
            if isinstance(it, dict):
                s = str(it.get("name", ""))
                if it.get("suggest"):
                    s += f" (did you mean {it['suggest']}?)"
                if it.get("use"):
                    s += f" (use {it['use']})"
                names.append(s)
            elif isinstance(it, str) and it != r.get("code"):
                names.append(it)
        extra = ("  [" + ", ".join(n for n in names if n) + "]") if any(names) else ""
        text = r["detail"] if r["code"] == "ok" else f"{r['code']}: {r['detail']}"
        lines.append(f"{_MARK.get(r['status'], r['status']):<5} {r['id']:<{width}}  {text}{extra}")
    lines += ["", f"{summary['pass']} passed, {summary['warn']} warnings, {summary['fail']} failures, "
                  f"{summary['na']} not applicable. Exit code {summary['exit']}."]
    return "\n".join(lines) + "\n"


def doctor_cli(*, as_json: bool, only: Optional[List[str]], gatherer: Optional[Gatherer] = None, out=None,
               **gatherer_args: Any) -> int:
    """Run, print, return the exit code (0 all pass, 1 warnings, 2 failures)."""
    import sys
    out = out or sys.stdout
    g = gatherer or Gatherer(**gatherer_args)
    results = run_checks(g, only)
    summary = summarize(results)
    out.write((render_json if as_json else render_table)(results, summary, g.mode) + ("\n" if as_json else ""))
    return int(summary["exit"])


# â”€â”€ `aq doctor --fix`: the setup checks (verdicts in Rust: cc_safety::doctor) and the fixes â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€

#: The order the auto-fixes run in: ports first (the others use the new ones), then the proxy, the client wiring, the sign-in link.
FIX_ORDER = ("free_port", "restart_proxy", "rewire", "signin_link")


def _next_free(port: int, listening: Callable[[int], bool]) -> int:
    for p in range(port + 1, port + 51):
        if not listening(p):
            return p
    return 0


def gather_setup_facts(*, home: Optional[Path] = None, project_dir: Optional[Path] = None, environ: Optional[dict] = None,
                       http_json: Optional[Callable] = None, listening: Optional[Callable[[int], bool]] = None,
                       installed_version: Optional[str] = None, pid_alive: Optional[Callable[[int], bool]] = None) -> dict:
    """The facts `cc_safety::doctor` judges: the recorded stack, the running proxy's version and clients, the ports, whether a
    provider key is visible (a yes or no, never the key), the admin sign-in files, the embedded database, the dashboard bundle and
    whether the project's client wiring is still in place. Reads only; every probe is bounded."""
    from context_compiler import local_stack as ls, scratch_stack as ss, versioning, wiring_doctor
    env = os.environ if environ is None else environ
    home = home or ls.default_home()
    project_dir = project_dir or Path(".")
    http_json = http_json or (lambda method, url, **k: ss.http_json(method, url, **k))
    listening = listening or ss._listening
    alive = pid_alive or ls.pid_alive
    installed = installed_version if installed_version is not None else str(versioning.info().get("version") or "")
    st = ls.read_state(home) or {}

    def up(name: str) -> bool:
        c = st.get(name) or {}
        return bool(c.get("pid")) and alive(int(c["pid"]))

    ports = []
    for name, default in (("dashboard", ls.DEFAULT_DASHBOARD_PORT), ("proxy", ls.DEFAULT_PROXY_PORT)):
        c = st.get(name) or {}
        port = int(c.get("port") or ls._port_of(c.get("url", "")) or default)
        ours = up(name)
        busy = (not ours) and bool(listening(port))
        ports.append({"name": name, "port": port, "busy_by_other": busy, "next_free": _next_free(port, listening) if busy else 0})

    proxy = {"running": False, "running_version": "", "installed_version": installed}
    seen: Optional[bool] = None
    proxy_url = (st.get("proxy") or {}).get("url") or ""
    if proxy_url and up("proxy"):
        status, body = http_json("GET", proxy_url + "/__cc_status", timeout=3)
        if status == 200 and isinstance(body, dict):
            proxy["running"] = True
            proxy["running_version"] = str((body.get("version") or {}).get("version") or "")
            seen = bool(body.get("recent_clients"))

    client = {"wired": False, "wiring_present": False, "request_seen": True}
    init = wiring_doctor.read_config(project_dir) if project_dir else {}
    if init and init.get("mode") in ("proxy", "hybrid"):
        url = str(init.get("proxy_url") or proxy_url or f"http://{ls.LOOPBACK}:{ls.DEFAULT_PROXY_PORT}")
        home_dir = Path(os.environ.get("USERPROFILE") or Path.home())
        facts = (wiring_doctor.claude_code_fact(home_dir / ".claude" / "settings.json", url),
                 wiring_doctor.codex_fact(home_dir / ".codex" / "config.toml", url))
        client = {"wired": True, "wiring_present": any(f is True for f in facts), "request_seen": seen is not False}

    from context_compiler import local_stack
    key_warning = local_stack.provider_key_warning(environ=env, home=home)
    dash_url = (st.get("dashboard") or {}).get("url") or ""
    dash_up = bool(dash_url) and up("dashboard") and http_json("GET", dash_url + "/api/health", timeout=3)[0] in (200, 401)
    pw_file = (home / "admin-password.txt").is_file()
    accepts: Optional[bool] = None
    if dash_up and pw_file:
        try:
            from context_compiler import wiring
            wiring.DashboardClient(dash_url).login("admin", (home / "admin-password.txt").read_text(encoding="utf-8").strip())
            accepts = True
        except Exception as e:  # noqa: BLE001 - a refusal is the fact; anything else (network) is "not tried"
            accepts = False if "HTTP 401" in str(e) or "HTTP 403" in str(e) else None

    pg = st.get("pg") or {}
    used = pg.get("kind") == "embedded" or (not st and not env.get("CC_UP_DSN"))
    lock_stale = False
    pg_started = False
    if pg.get("kind") == "embedded" and pg.get("data"):
        pidfile = Path(pg["data"]) / "postmaster.pid"
        try:
            first = pidfile.read_text(encoding="utf-8").splitlines()[0].strip()
            pg_started = bool(first.isdigit() and alive(int(first)))
            lock_stale = not pg_started
        except (OSError, IndexError):
            pass
    import importlib.util
    static = Path(__file__).resolve().parent / "dashboard" / "static" / "index.html"
    return {"client": client, "proxy": proxy, "ports": ports,
            "provider": {"client_sends_key": False, "env_key": key_warning is None, "config_key": False},
            "admin": {"dashboard_up": dash_up, "password_file": pw_file, "db_accepts": accepts},
            "embedded_db": {"used": used, "pgserver_installed": importlib.util.find_spec("pgserver") is not None,
                            "started": pg_started, "lock_stale": lock_stale},
            "bundle_present": static.is_file()}


def setup_checks(facts: dict) -> List[dict]:
    """The seven setup checks over `facts`, from the core: `[{id, status, why, fix, auto_fixable}]`."""
    return json.loads(_core().doctor_setup_checks(json.dumps(facts)))


def _problems(checks: List[dict]) -> List[dict]:
    return [c for c in checks if c["status"] in ("warn", "fail")]


def _exit(checks: List[dict]) -> int:
    return 2 if any(c["status"] == "fail" for c in checks) else (1 if any(c["status"] == "warn" for c in checks) else 0)


def run_fix(*, yes: bool = False, as_json: bool = False, out: Callable = print, home: Optional[Path] = None,
            project_dir: Optional[Path] = None, environ: Optional[dict] = None, gather: Optional[Callable] = None,
            actions: Optional[dict] = None) -> int:
    """`aq doctor --fix [--yes]`: list what is wrong and the fix for each. Without `--yes` NOTHING changes. With it, the
    auto-fixable fixes run (ports, stale proxy, client wiring, sign-in link), the checks run again and the result is reported.
    `gather` and `actions` are for tests; the actions are `{name: fn(ctx, out) -> sentence}`. Exit 0 / 1 / 2 as `aq doctor`."""
    gather = gather or gather_setup_facts
    kw = {"home": home, "project_dir": project_dir, "environ": environ}
    checks = setup_checks(gather(**kw))
    problems = _problems(checks)
    fixable = [c for c in problems if c["auto_fixable"] and _core().doctor_setup_action(c["id"])]
    if as_json:
        out(json.dumps({"checks": checks, "changed": False if not yes else bool(fixable)}, indent=2))
        if not yes or not fixable:
            return _exit(checks)
    elif not problems:
        out("all checks pass: nothing to fix")
        return 0
    else:
        for c in problems:
            out(f"[{c['status']}] {c['id']}: {c['why']}")
            out(f"       fix: {c['fix']}" + ("   (aq can do this: --fix --yes)" if c in fixable else "   (you do this)"))
        if not yes:
            out("")
            if fixable:
                out("Nothing was changed. Apply: " + ", ".join(c["id"] for c in fixable) + " with `aq doctor --fix --yes`.")
            else:
                out("Nothing was changed, and none of these can be fixed automatically: follow the fix lines above.")
            return _exit(checks)
    acts = actions if actions is not None else real_fix_actions(home=home, project_dir=project_dir, environ=environ)
    ctx: dict = {"home": home, "project_dir": project_dir, "environ": environ, "facts": gather(**kw)}
    wanted = {_core().doctor_setup_action(c["id"]) for c in fixable}
    if not as_json:
        out("")
    for name in FIX_ORDER:
        if name not in wanted:
            continue
        try:
            msg = acts[name](ctx, out)
            if msg and not as_json:
                out(f"fixed: {msg}")
        except Exception as e:  # noqa: BLE001 - one failed fix must not stop the others; say which and why (the message, never a traceback)
            if not as_json:
                out(f"could not {name}: {e}")
    after = setup_checks(gather(**kw))
    left = _problems(after)
    if as_json:
        out(json.dumps({"checks": after, "changed": True}, indent=2))
    elif not left:
        out("all checks pass")
    else:
        out("")
        out("Still needs you:")
        for c in left:
            out(f"[{c['status']}] {c['id']}: {c['why']}")
            out(f"       fix: {c['fix']}")
    return _exit(after)


def real_fix_actions(*, home: Optional[Path] = None, project_dir: Optional[Path] = None, environ: Optional[dict] = None) -> dict:
    """The fixes that touch the machine. `free_port` and `restart_proxy` stop and start the stack (`aq down`, `aq up` on the new
    ports, same mode); `rewire` runs `aq init` again for the mode it recorded; `signin_link` makes sure the admin can sign in
    (a new one-time password only when the one on file is refused) and prints one link."""
    from types import SimpleNamespace

    from context_compiler import local_stack as ls, wiring
    h = home or ls.default_home()
    project = Path(project_dir or ".")

    def _restart(ctx: dict, out: Callable) -> str:
        import argparse
        st = ls.read_state(h) or {}
        ports = ctx.get("ports") or {}
        ap = argparse.ArgumentParser()
        ls.add_arguments(ap.add_subparsers(dest="command"))
        argv = ["up", "--home", str(h), "--mode", str(st.get("mode") or "proxy"),
                "--dashboard-port", str(ports.get("dashboard") or (st.get("dashboard") or {}).get("port") or ls.DEFAULT_DASHBOARD_PORT),
                "--proxy-port", str(ports.get("proxy") or (st.get("proxy") or {}).get("port") or ls.DEFAULT_PROXY_PORT)]
        ls.down(h, out)
        rc = ls.run_up(ap.parse_args(argv), out)
        if rc != 0:
            raise RuntimeError("`aq up` failed; run it by hand to see why")
        ctx["restarted"] = True
        return "restarted the stack"

    def free_port(ctx: dict, out: Callable) -> str:
        moves = {p["name"]: p["next_free"] for p in ctx["facts"]["ports"] if p["busy_by_other"] and p["next_free"]}
        ctx["ports"] = moves
        msg = _restart(ctx, out)
        return "moved " + ", ".join(f"{n} to port {p}" for n, p in moves.items()) + f" ({msg})"

    def restart_proxy(ctx: dict, out: Callable) -> str:
        if ctx.get("restarted"):
            return "the proxy was restarted with the stack"
        return "restarted the proxy (" + _restart(ctx, out) + ")"

    def rewire(ctx: dict, out: Callable) -> str:
        init = json.loads((project / ".cc" / "init.json").read_text(encoding="utf-8"))
        st = ls.read_state(h) or {}
        args = SimpleNamespace(mode=init.get("mode") or "proxy", yes=True, dry_run=False, force=False, rotate=False, undo=False,
                               dashboard=(st.get("dashboard") or {}).get("url") or init.get("dashboard"),
                               proxy_url=(st.get("proxy") or {}).get("url") or init.get("proxy_url"),
                               workspace=st.get("workspace") or init.get("workspace"), application=None, project_dir=str(project),
                               claude_settings=None, codex_config=None, admin_user="admin", up_home=str(h))
        if wiring.run_init(args, client=wiring.DashboardClient(args.dashboard or ""), out=out, env=environ) != 0:
            raise RuntimeError("`aq init` refused; run `aq doctor --wiring` to see why")
        return "re-wired the client (restart it to pick the settings up)"

    def signin_link(ctx: dict, out: Callable) -> str:
        st = ls.read_state(h) or {}
        url = (st.get("dashboard") or {}).get("url") or ""
        pw_file = h / "admin-password.txt"
        client = wiring.DashboardClient(url)
        try:
            client.login("admin", pw_file.read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001 - lost or refused: a new one-time password, written to its owner-only file, never printed
            from context_compiler.dashboard.auth import UserStore
            ls._write_private(pw_file, UserStore(h / "users.json").reset_admin_password() + "\n")
            client.login("admin", pw_file.read_text(encoding="utf-8").strip())
        link = client.signin_link("/").get("url")
        return f"sign-in link (one use, valid 5 minutes, this machine only): {link}"

    return {"free_port": free_port, "restart_proxy": restart_proxy, "rewire": rewire, "signin_link": signin_link}
