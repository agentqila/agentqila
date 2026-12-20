"""Clients & routing editor, Phase B: the upstreams table (docs/handoff/upstreams-editor). Registered by
dashboard/server.py with one call. The save pipeline is clients_api's (Phase A), on a second fixed file.

The managed upstreams file is `upstream_routes.managed_path()` (`~/.context-compiler/upstreams.json`): a FIXED path,
never from a request. The proxy reads it when `CC_UPSTREAMS_FILE` is unset and the file exists, AT START ONLY (no hot
reload in this phase): a save applies at the proxy's next restart, and the page compares the saved file's version with
the one the proxy reports (`/__cc_status` upstreams.version). While the managed file does not exist the proxy keeps its
single `CC_UPSTREAM` exactly as before. When `CC_UPSTREAMS_FILE` is set the writes answer 409 `env_file_in_use`.

Every route needs `config` (the table holds credential references: env names, file paths) and is org scope.
- `GET  /api/connect/upstreams/config`: the file's content (only when the Rust validator accepts it), its version,
  whether it exists, the proxy's view (mode, version, applied) and the sandbox flag.
- `POST /api/connect/upstreams/validate`: `{table}` -> the Rust validator's audit (codes, row indexes) and the rows as
  the core reads them (scheme, host, base path, refusal). Never a value.
- `PUT  /api/connect/upstreams/config`: `{table, expected_version}`; `table: null` removes the file (routed mode off
  at the next restart). Validation (422), version (409 `stale`), audit row FIRST (503), backup, atomic write, lock.
- `GET  /api/connect/upstreams/versions`, `POST /api/connect/upstreams/revert` (`{name, expected_version}`).
- `POST /api/connect/upstreams/test`: `{id}` (a row of the table in force) or `{row}` (a candidate row, validated
  first): one HEAD / to the row's own host. See `probe` for the guard.

The Rust validator is reached through `upstreams_load` + `upstreams_reset` (the core holds one table per process; the
dashboard never routes, so it offers the candidate and clears it again under a lock).
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import _core, upstream_routes
from context_compiler.dashboard.clients_api import _Limiter, _atomic_write, _is_link, _read, version_of

logger = logging.getLogger("context_compiler.dashboard.upstreams_api")

ROUTES = (
    ("GET", "/api/connect/upstreams/config"), ("POST", "/api/connect/upstreams/validate"),
    ("PUT", "/api/connect/upstreams/config"), ("GET", "/api/connect/upstreams/versions"),
    ("POST", "/api/connect/upstreams/revert"), ("POST", "/api/connect/upstreams/test"),
)
MAX_BODY = 64 * 1024  # the core reads at most 64 KiB of table
WRITES_PER_MIN = 20
TESTS_PER_MIN = 10
TEST_ROW_GAP_S = 10.0
CONNECT_S = 3.0
TOTAL_S = 5.0
ALLOWED_PORTS = (443, 8443)
KEEP_BACKUPS = 10
BACKUP_RE = re.compile(r"upstreams\.json\.bak\.([0-9]{8}T[0-9]{12}Z)", re.ASCII)  # fullmatch only
_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_VERSION = re.compile(r"^sha256:[0-9a-f]{64}$")
_WRITE_LOCK = threading.Lock()
_CORE_LOCK = threading.Lock()

_writes = _Limiter(WRITES_PER_MIN)
_tests = _Limiter(TESTS_PER_MIN)
_row_last: dict = {}
_row_lock = threading.Lock()


def reset_limits() -> None:
    for lim in (_writes, _tests):
        with lim.lock:
            lim.hits.clear()
    with _row_lock:
        _row_last.clear()


def _err(code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=code)


def env_file() -> Optional[str]:
    return (os.environ.get(upstream_routes.ENV_FILE) or "").strip() or None


def managed_path() -> Path:
    return upstream_routes.managed_path(os.environ)


def sandbox() -> bool:
    """The proxy's own rule (upstream_routes.load): `http://` loopback rows only under CC_SANDBOX=1."""
    return (os.environ.get("CC_SANDBOX") or "").strip() == "1"


def _shared() -> bool:
    return (os.environ.get("CC_INSTALL_MODE") or "").strip().lower() == "shared"


# ── the Rust validator ──

def _issues(audit: dict) -> list:
    out = []
    for i in audit.get("issues") or []:
        if isinstance(i, dict):
            idx = i.get("index")
            out.append({"code": str(i.get("code") or "refused")[:40], "index": idx if isinstance(idx, int) and 0 <= idx < 64 else None})
    return out


def _row_view(r: dict) -> dict:
    from context_compiler.dashboard.routing_api import safe_host, safe_text
    bp = r.get("base_path")
    return {"id": r.get("id") if isinstance(r.get("id"), str) and _ID.match(r["id"]) else None,
            "scheme": r.get("scheme") if r.get("scheme") in ("https", "http") else None,
            "host": safe_host(r.get("host")), "base_path": bp if isinstance(bp, str) and re.fullmatch(r"[A-Za-z0-9/_.\-]{0,200}", bp) else None,
            "family": safe_text(r.get("family")), "enabled": r.get("enabled") is not False,
            "refusal": safe_text(r.get("refusal")), "account_backend": r.get("account_backend") is True}


def _file_refs(table: Any) -> list:
    """Row indexes with a `{"file": PATH}` key or ref: not writable from the dashboard (see the README ruling)."""
    out = []
    rows = table.get("upstreams") if isinstance(table, dict) else None
    for i, r in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(r, dict):
            continue
        refs = [r.get("key")] + (list(r["refs"].values()) if isinstance(r.get("refs"), dict) else [])
        if any(isinstance(x, dict) and "file" in x for x in refs):
            out.append(i)
    return out


_ENV_OK = re.compile(r"^[A-Z][A-Z0-9_]{0,63}(_API_KEY|_KEY|_TOKEN|_SECRET_ACCESS_KEY|_ACCESS_KEY_ID|_SESSION_TOKEN)$", re.ASCII)
_RESERVED_SUFFIXES = (".test", ".example", ".invalid", ".localhost")


def env_ref_allowed(name: Any) -> bool:
    """An `{"env": NAME}` reference the page may write: a provider-key-shaped name, never an internal one (CC_*,
    DATABASE_URL, PG*, *_DSN, *_PASSWORD, SECRET_KEY, *_SECRET). Dashboard narrowing; the Rust key_ref should get the
    same rule at the next core rebuild (README TODO)."""
    if not isinstance(name, str) or len(name) > 64 or not _ENV_OK.match(name):
        return False
    bad = (name.startswith("CC_") or name.startswith("PG") or name == "DATABASE_URL" or name.endswith("_DSN")
           or name.endswith("_PASSWORD") or name == "SECRET_KEY")
    return not bad  # *_SECRET cannot match the allowed suffixes; *_SECRET_ACCESS_KEY may


def reserved_host(host: Any) -> bool:
    """`*.test`, `*.example`, `*.invalid`, `localhost` / `*.localhost`: never an upstream unless CC_SANDBOX=1 (the
    provider registry treats them as local, so the core alone does not refuse them)."""
    if not isinstance(host, str) or sandbox():
        return False
    h = host.strip().lower().rstrip(".")
    if h.startswith("["):
        return False
    h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h
    return h == "localhost" or h.endswith(_RESERVED_SUFFIXES)


def _narrowing(table: Any) -> list:
    """The dashboard's own row-level refusals: env names, reserved hosts (file refs: _file_refs)."""
    out = []
    rows = table.get("upstreams") if isinstance(table, dict) else None
    for i, r in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(r, dict):
            continue
        refs = [r.get("key")] + (list(r["refs"].values()) if isinstance(r.get("refs"), dict) else [])
        if any(isinstance(x, dict) and "env" in x and not env_ref_allowed(x.get("env")) for x in refs):
            out.append({"code": "env_ref_not_allowed", "index": i})
        base = r.get("base")
        if isinstance(base, str) and "://" in base:
            host = base.split("://", 1)[1].split("/", 1)[0]
            if reserved_host(host):
                out.append({"code": "reserved_host", "index": i})
    return out


NARROWING_CODES = ("file_ref_not_editable", "env_ref_not_allowed", "reserved_host")


def check_text(text: str) -> dict:
    """The core's verdict on table text, and its rows when accepted. The process's route table is cleared afterwards."""
    with _CORE_LOCK:
        try:
            audit = json.loads(_core.upstreams_load(text, sandbox()))
            eff = json.loads(_core.upstreams_effective()) if audit.get("ok") else None
        finally:
            _core.upstreams_reset()
    rows = [_row_view(r) for r in ((eff or {}).get("upstreams") or []) if isinstance(r, dict)]
    return {"ok": bool(audit.get("ok")), "issues": _issues(audit), "rows": rows}


def check(table: Any, for_write: bool = False) -> dict:
    """The core's verdict, plus the dashboard's one narrowing: no `{"file": ...}` reference (README ruling)."""
    if not isinstance(table, dict):
        return {"ok": False, "issues": [{"code": "unparseable", "index": None}], "rows": []}
    v = check_text(json.dumps(table))
    extra = [{"code": "file_ref_not_editable", "index": i} for i in _file_refs(table)] + _narrowing(table)
    if extra:
        v = {**v, "ok": False, "issues": v["issues"] + extra}
    return v


def _parse(data: bytes) -> Optional[dict]:
    text = data.decode("utf-8", errors="replace")
    try:
        v = json.loads(text)
    except ValueError:
        try:
            import yaml
            v = yaml.safe_load(text)
        except Exception:  # noqa: BLE001
            return None
    return v if isinstance(v, dict) else None


def options() -> dict:
    """The closed value lists and suggestions of a row, from the Rust validator (`upstreams::field_options`)."""
    try:
        return json.loads(_core.upstreams_options())
    except Exception:  # noqa: BLE001  (an older native core: the editor then shows free text)
        return {}


def row_choices() -> list:
    """The rows of the upstreams file in force as upstream choices for a client profile: id, family and enabled only
    (never a key or reference). Empty when there is no readable file."""
    e = env_file()
    data = _read(Path(e) if e else managed_path())
    parsed = _parse(data) if data is not None else None
    rows = parsed.get("upstreams") if isinstance(parsed, dict) else None
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and isinstance(r.get("id"), str) and _ID.match(r["id"]):
            fam = r.get("family")
            out.append({"id": r["id"], "family": fam if isinstance(fam, str) and _ID.match(fam) else None,
                        "enabled": r.get("enabled") is not False})
    return out


def _ids(table: Optional[dict]) -> str:
    rows = (table or {}).get("upstreams") if isinstance(table, dict) else None
    ids = sorted(r["id"] for r in (rows if isinstance(rows, list) else [])
                 if isinstance(r, dict) and isinstance(r.get("id"), str) and _ID.match(r["id"]))
    return ",".join(ids)[:300] or "-"


def _backups(d: Path) -> list:
    try:
        return sorted((f.name for f in d.iterdir() if BACKUP_RE.fullmatch(f.name) and f.is_file()), reverse=True)
    except OSError:
        return []


def _stamp(d: Path) -> str:
    t = datetime.now(timezone.utc)
    while True:
        name = "upstreams.json.bak." + t.strftime("%Y%m%dT%H%M%S%fZ")
        if not (d / name).exists():
            return name
        t = t.replace(microsecond=(t.microsecond + 1) % 1_000_000)


def proxy_view(status: Optional[dict], saved_version: Optional[str]) -> dict:
    """What the proxy runs: mode (unknown | single | routed), the version it loaded, and whether that is the saved file."""
    if not isinstance(status, dict):
        return {"mode": "unknown", "version": None, "source": None, "applied": None}
    up = status.get("upstreams")
    if not isinstance(up, dict):
        return {"mode": "single", "version": None, "source": None, "applied": saved_version is None}
    pv = up.get("version") if isinstance(up.get("version"), str) and _VERSION.match(up["version"]) else None
    src = up.get("source") if up.get("source") in ("env", "managed") else None
    return {"mode": "routed", "version": pv, "source": src, "ok": up.get("ok") if isinstance(up.get("ok"), bool) else None,
            "applied": (pv == saved_version) if pv is not None and src != "env" else None}


# ── the connectivity test ──

class Refused(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _getaddrinfo(host: str, port: int) -> list:  # one place the tests replace (no network in tests)
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def _connect(ip: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((ip, port), timeout)


def _tls(sock: socket.socket, host: str) -> socket.socket:
    return ssl.create_default_context().wrap_socket(sock, server_hostname=host)


def _addr_refused(ip: Any, loopback_only: bool) -> bool:
    from context_compiler import eval_net
    if loopback_only:  # a sandbox loopback row: every answer must be loopback, nothing else
        return not ip.is_loopback
    # never loopback, private, link-local / metadata, shared, unspecified, multicast (also inside a v6 prefix);
    # for IPv4 also nothing that is not global (reserved, documentation, benchmarking)
    return eval_net.blocked(ip, False) is not None or (ip.version == 4 and not ip.is_global)


def resolve_pinned(host: str, port: int, loopback_only: bool) -> list:
    """Every address of `host`, each checked (one refused answer refuses the name); the connection goes to these."""
    from context_compiler import eval_net
    lit = eval_net._parse_ip(host)
    if lit is not None:
        answers = [lit]
    else:
        try:
            infos = _getaddrinfo(host, port)
        except OSError:
            raise Refused("dns_failed") from None
        answers = []
        for info in infos:
            try:
                answers.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
            except ValueError:
                raise Refused("refused_address") from None
    if not answers:
        raise Refused("dns_failed")
    if any(_addr_refused(ip, loopback_only) for ip in answers):
        raise Refused("refused_address")
    return [str(ip) for ip in answers]


def _split_host(host: str, scheme: str) -> tuple:
    if host.startswith("["):
        name, _, rest = host[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    else:
        name, _, port = host.partition(":")
    return name, int(port) if port else (443 if scheme == "https" else 80)


def probe(row: dict, clock: Callable[[], float] = time.monotonic) -> dict:
    """One HEAD / to a validated row's own host: pinned address, no redirect, no credential, body never read.
    Answers {reachable, tls, http_status_class, latency_ms, error_class} only."""
    scheme, host = row.get("scheme"), row.get("host")
    out = {"reachable": False, "tls": "n/a" if scheme == "http" else "failed", "http_status_class": None,
           "latency_ms": None, "error_class": None}
    if scheme not in ("https", "http") or not isinstance(host, str):
        out["error_class"] = "row_refused"
        return out
    name, port = _split_host(host.lower(), scheme)
    loopback = name in ("localhost", "127.0.0.1", "::1")  # the validator allows these only under CC_SANDBOX=1
    if loopback and not sandbox():
        out["error_class"] = "refused_address"
        return out
    if reserved_host(name):
        out["error_class"] = "reserved_host"
        return out
    if not loopback and port not in ALLOWED_PORTS:  # S1: https on 443 (8443 for a row that names it); sandbox loopback any
        out["error_class"] = "port_not_allowed"
        return out
    from context_compiler import outbound_url
    if _shared() and (loopback or not outbound_url.outbound_allowed(f"{scheme}://{host}/", resolve=False)):
        out["error_class"] = "refused_by_outbound_policy"
        return out
    t0 = clock()
    try:
        pinned = resolve_pinned(name, port, loopback)
    except Refused as e:
        out["error_class"] = e.code
        return out
    sock = None
    try:
        for ip in pinned:
            left = TOTAL_S - (clock() - t0)
            if left <= 0:
                raise socket.timeout()
            try:
                sock = _connect(ip, port, min(CONNECT_S, left))
                break
            except (socket.timeout, TimeoutError):
                raise
            except OSError:
                sock = None
        if sock is None:
            out["error_class"] = "connect_failed"
            return out
        out["reachable"] = True
        if scheme == "https":
            try:
                sock.settimeout(max(TOTAL_S - (clock() - t0), 0.001))
                sock = _tls(sock, name)
                out["tls"] = "ok"
            except (socket.timeout, TimeoutError):
                raise
            except (ssl.SSLError, OSError):
                out["error_class"] = "tls_failed"
                return out
        sock.settimeout(max(TOTAL_S - (clock() - t0), 0.001))
        conn = http.client.HTTPConnection(name, port, timeout=CONNECT_S)
        conn.sock = sock
        try:  # no Authorization, no cookie, no body; the Host header is the row's own host
            conn.putrequest("HEAD", "/", skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", host)
            conn.putheader("User-Agent", "context-compiler-upstream-test")
            conn.putheader("Connection", "close")
            conn.endheaders()
            resp = conn.getresponse()  # HEAD: no body is read; a 3xx is reported, never followed
            out["http_status_class"] = f"{resp.status // 100}xx" if 100 <= resp.status <= 599 else None
        except (socket.timeout, TimeoutError):
            raise
        except (http.client.HTTPException, OSError):
            out["error_class"] = "protocol_error"
        finally:
            conn.close()
            sock = None
    except (socket.timeout, TimeoutError):
        out["error_class"] = "timeout"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    out["latency_ms"] = int(round((clock() - t0) * 1000))
    return out


def register_routes(app: Any, audit: Optional[Callable[..., Any]] = None,
                    clock: Callable[[], float] = time.monotonic) -> None:
    def _actor(request: Request) -> str:
        u = getattr(request.state, "user", None) or {}
        return str(u.get("sub") or "unknown")[:128] if isinstance(u, dict) else "unknown"

    async def _body(request: Request, allowed: tuple, required: tuple):
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return None, _err(413, "body_too_large")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return None, _err(400, "bad_body")
        if not isinstance(body, dict) or any(k not in allowed for k in body) or any(k not in body for k in required):
            return None, _err(400, "bad_body")
        return body, None

    def _in_force_path() -> Path:
        e = env_file()
        return Path(e) if e else managed_path()

    @app.get("/api/connect/upstreams/config")
    async def upstreams_config():
        def answer() -> dict:
            p = _in_force_path()
            data = _read(p)
            content, issues, rows = None, [], []
            if data is not None:
                parsed = _parse(data)
                v = check(parsed) if parsed is not None else {"ok": False, "issues": [{"code": "unparseable", "index": None}], "rows": []}
                if v["ok"] or (parsed is not None and all(i["code"] in NARROWING_CODES for i in v["issues"])):
                    content, rows = parsed, v["rows"]
                issues = v["issues"]
            from context_compiler.dashboard import routing_api
            ver = version_of(data)
            return {"exists": data is not None, "version": ver, "file_name": routing_api.file_label(str(p)),
                    "env_file_in_use": bool(env_file()), "content": content, "rows": rows, "file_issues": issues,
                    "sandbox": sandbox(), "shared": _shared(), "proxy": proxy_view(routing_api.read_status(os.environ), ver),
                    "backups": KEEP_BACKUPS, "max_body": MAX_BODY, "options": options()}
        return await run_in_threadpool(answer)

    @app.post("/api/connect/upstreams/validate")
    async def upstreams_validate(request: Request):
        body, bad = await _body(request, ("table",), ("table",))
        if bad:
            return bad
        if not isinstance(body.get("table"), dict):
            return _err(400, "bad_body")
        return await run_in_threadpool(check, body["table"])

    async def _write(request: Request, table: Optional[dict], expected: Any, action: str, extra: str = "") -> Any:
        if env_file():
            return _err(409, "env_file_in_use")
        if expected is not None and not isinstance(expected, str):
            return _err(400, "bad_body")
        p = managed_path()
        if _is_link(p):
            return _err(409, "managed_file_is_link")
        cur = await run_in_threadpool(_read, p)
        cur_v = version_of(cur)
        if expected != cur_v:
            return _err(409, "stale", version=cur_v)
        if table is None and cur is None:
            return _err(409, "stale", version=None)
        data = new_v = None
        if table is not None:
            verdict = await run_in_threadpool(check, table, True)
            if not verdict["ok"]:
                return _err(422, "invalid", issues=verdict["issues"])
            data = (json.dumps(table, indent=2, sort_keys=True) + "\n").encode("utf-8")
            new_v = version_of(data)
        actor = _actor(request)
        if audit is None:
            return _err(503, "audit_unavailable")
        try:  # the record comes first: no change without an audit row
            await audit(actor, action, "upstreams.json", request,
                        f"ids={_ids(table)}; outcome={'valid' if table is not None else 'removed'}; from={cur_v or 'none'}; to={new_v or 'none'}{extra}")
        except Exception:  # noqa: BLE001
            return _err(503, "audit_unavailable")

        def write() -> bool:
            with _WRITE_LOCK:
                if version_of(_read(p)) != cur_v or _is_link(p):
                    return False
                if cur is not None:
                    (p.parent / _stamp(p.parent)).write_bytes(cur)
                    for old in _backups(p.parent)[KEEP_BACKUPS:]:
                        try:
                            (p.parent / old).unlink()
                        except OSError:
                            pass
                if data is None:
                    p.unlink()
                else:
                    _atomic_write(p, data)
            return True
        try:
            done = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("upstreams file write failed: %s", type(e).__name__)
            try:
                await audit(actor, action + "_failed", "upstreams.json", request, "reason=write_failed")
            except Exception:  # noqa: BLE001
                logger.warning("audit_write_failed (%s_failed)", action)
            return _err(503, "write_failed")
        if not done:
            try:
                await audit(actor, action + "_failed", "upstreams.json", request, "reason=stale")
            except Exception:  # noqa: BLE001
                logger.warning("audit_write_failed (%s_failed)", action)
            return _err(409, "stale")
        from context_compiler.dashboard import routing_api
        routing_api.clear_cache()
        return {"saved": True, "version": new_v, "removed": table is None, "restart_required": True,
                "ids": [] if _ids(table) == "-" else _ids(table).split(",")}

    def _limited(lim: _Limiter, request: Request) -> bool:
        return not lim.allow(_actor(request), clock())

    @app.put("/api/connect/upstreams/config")
    async def upstreams_save(request: Request):
        body, bad = await _body(request, ("table", "expected_version"), ("table", "expected_version"))
        if bad:
            return bad
        t = body.get("table")
        if t is not None and not isinstance(t, dict):
            return _err(400, "bad_body")
        if _limited(_writes, request):
            return _err(429, "rate_limited")
        return await _write(request, t, body.get("expected_version"), "upstreams_save" if t is not None else "upstreams_remove")

    @app.get("/api/connect/upstreams/versions")
    async def upstreams_versions():
        def answer() -> dict:
            d = managed_path().parent
            out = []
            for n in _backups(d)[:KEEP_BACKUPS]:
                m = BACKUP_RE.fullmatch(n)
                try:
                    at = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    at = None
                out.append({"name": n, "at": at, "version": version_of(_read(d / n))})
            return {"versions": out, "env_file_in_use": bool(env_file())}
        return await run_in_threadpool(answer)

    @app.post("/api/connect/upstreams/revert")
    async def upstreams_revert(request: Request):
        body, bad = await _body(request, ("name", "expected_version"), ("name", "expected_version"))
        if bad:
            return bad
        name = body.get("name")
        if not isinstance(name, str) or not BACKUP_RE.fullmatch(name):
            return _err(400, "bad_name")
        if _limited(_writes, request):
            return _err(429, "rate_limited")
        data = await run_in_threadpool(_read, managed_path().parent / name)
        if data is None:
            return _err(404, "backup_not_found")
        t = _parse(data)
        if t is None:
            return _err(422, "invalid", issues=[{"code": "unparseable", "index": None}])
        return await _write(request, t, body.get("expected_version"), "upstreams_revert", f"; backup={name}")

    @app.post("/api/connect/upstreams/test")
    async def upstreams_test(request: Request):
        body, bad = await _body(request, ("id", "row"), ())
        if bad:
            return bad
        rid, cand = body.get("id"), body.get("row")
        if (rid is None) == (cand is None) or (rid is not None and (not isinstance(rid, str) or not _ID.match(rid))) \
                or (cand is not None and not isinstance(cand, dict)):
            return _err(400, "bad_body")

        def target() -> Any:
            if cand is not None:  # the candidate alone, through the same validator (host rules included)
                v = check({"upstreams": [cand]})
                return ("candidate", v["rows"][0]) if v["ok"] and v["rows"] else ("invalid", v["issues"])
            data = _read(_in_force_path())
            v = check(_parse(data)) if data is not None else None
            if v is None or not v["rows"]:
                return ("missing", None)
            row = next((r for r in v["rows"] if r["id"] == rid), None)
            return ("saved", row) if row is not None else ("missing", None)
        kind, row = await run_in_threadpool(target)
        if kind == "invalid":
            return _err(422, "invalid", issues=row)
        if kind == "missing":
            return _err(404, "row_not_found")
        if row.get("refusal"):
            return _err(422, "row_refused", refusal=row["refusal"])
        if _limited(_tests, request):
            return _err(429, "rate_limited")
        key = (row.get("id") or "-") + "|" + str(row.get("host"))
        now = clock()
        with _row_lock:
            if now - _row_last.get(key, -1e9) < TEST_ROW_GAP_S:
                return _err(429, "row_rate_limited")
            _row_last[key] = now
        actor = _actor(request)
        if audit is None:
            return _err(503, "audit_unavailable")
        try:
            await audit(actor, "upstreams_test", "upstreams.json", request, f"row={row.get('id') or '-'}; source={kind}")
        except Exception:  # noqa: BLE001
            return _err(503, "audit_unavailable")
        res = await run_in_threadpool(probe, row)
        try:
            await audit(actor, "upstreams_test_result", "upstreams.json", request,
                        f"row={row.get('id') or '-'}; reachable={res['reachable']}; tls={res['tls']}; "
                        f"status={res['http_status_class'] or '-'}; error={res['error_class'] or '-'}")
        except Exception:  # noqa: BLE001
            logger.warning("audit_write_failed (upstreams_test_result)")
        return {"id": row.get("id"), "source": kind, **res}
