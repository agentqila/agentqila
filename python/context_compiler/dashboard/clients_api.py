"""Clients & routing editor, Phase A (docs/handoff/clients-editor). Registered by dashboard/server.py with one call.

The managed clients file is `client_profiles.managed_path()` (`~/.context-compiler/clients.json`): a FIXED path, never
from a request. The proxy reads it when `CC_CLIENTS_FILE` is unset (client_profiles.clients_path) and hot-reloads it
(mtime, at most once a second). When `CC_CLIENTS_FILE` is set, that file is in force and the writes here answer 409
`env_file_in_use`: the page then edits nothing.

- `GET /api/connect/clients/config` (read): the managed file's content (only when the Rust validator accepts it),
  its `version` (sha256 of the bytes), whether it exists, its base name, and the effective table in force.
- `POST /api/connect/clients/validate` (read): `{table}` -> the Rust validator's audit (codes, client ids, field
  names; never values). The same call as `cc config check`.
- `POST /api/connect/clients/match` (read): `{route, user_agent}` -> the profile the Rust resolver picks from the table
  in force, as the proxy would (only /v1/messages and /v1/responses carry a profile). No network.
- `PUT /api/connect/clients/config` (config): `{table, expected_version}`: validate (422 + codes), version check
  (409 `stale`), audit row FIRST (503, nothing changed, when it cannot be written), back up the previous file as
  `clients.json.bak.<UTC>` (last KEEP_BACKUPS kept), atomic write (temp file in the same dir, fsync, os.replace).
- `GET /api/connect/clients/versions` (read) and `POST /api/connect/clients/revert` (config): `{name,
  expected_version}`; `name` must match the backup pattern (never a path) and goes through the same pipeline.

Every route is org scope (one proxy, install-wide). Bodies at most MAX_BODY bytes; unknown body keys refused; writes
rate limited per actor. The audit detail carries profile ids, the outcome and version hashes only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from context_compiler import client_profiles

logger = logging.getLogger("context_compiler.dashboard.clients_api")

ROUTES = (
    ("GET", "/api/connect/clients/config"), ("POST", "/api/connect/clients/validate"),
    ("POST", "/api/connect/clients/match"), ("PUT", "/api/connect/clients/config"),
    ("GET", "/api/connect/clients/versions"), ("POST", "/api/connect/clients/revert"),
)
MAX_BODY = 256 * 1024
WRITES_PER_MIN = 20
KEEP_BACKUPS = 10
BUILT_IN = ["claude_code", "codex", "embedded_sdk"]  # cc_policy::clients::Table::builtin order
CLIENT_ROUTES = ("/v1/messages", "/v1/responses")  # proxy/cc_proxy.py _CLIENT_ROUTES: only these carry a profile
BACKUP_RE = re.compile(r"clients\.json\.bak\.([0-9]{8}T[0-9]{12}Z)", re.ASCII)  # used with fullmatch only
_WRITE_LOCK = threading.Lock()  # read-check-write of the managed file is one step
_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def _err(code: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=code)


class _Limiter:
    def __init__(self, per_min: int) -> None:
        self.per_min, self.hits, self.lock = per_min, {}, threading.Lock()

    def allow(self, who: str, now: float) -> bool:
        with self.lock:
            hits = [t for t in self.hits.get(who, []) if now - t < 60.0]
            ok = len(hits) < self.per_min
            if ok:
                hits.append(now)
            self.hits[who] = hits
            return ok


_limiter = _Limiter(WRITES_PER_MIN)


def reset_limits() -> None:
    with _limiter.lock:
        _limiter.hits.clear()


def version_of(data: Optional[bytes]) -> Optional[str]:
    return None if data is None else "sha256:" + hashlib.sha256(data).hexdigest()


def _read(p: Path) -> Optional[bytes]:
    try:
        return p.read_bytes()
    except OSError:
        return None


def _issues(audit: dict) -> list:
    """The validator's issues, copied field by field (fixed codes, well-formed ids, fixed field names)."""
    out = []
    for i in audit.get("issues") or []:
        if not isinstance(i, dict):
            continue
        cl = i.get("client")
        out.append({"code": str(i.get("code") or "refused")[:40],
                    "client": cl if isinstance(cl, str) and _ID.match(cl) else None,
                    "field": str(i["field"])[:40] if isinstance(i.get("field"), str) else None})
    return out


def check(table: dict) -> dict:
    """The Rust validator on a candidate table (the same call as `cc config check`)."""
    a = client_profiles.check_text(json.dumps(table))
    return {"ok": bool(a.get("ok")), "issues": _issues(a),
            "added": [x for x in a.get("added") or [] if isinstance(x, str) and _ID.match(x)],
            "overridden": [x for x in a.get("overridden") or [] if isinstance(x, str) and _ID.match(x)],
            "default_overridden": bool(a.get("default_overridden"))}


def options() -> dict:
    """The closed value lists of the enumerated profile fields, from the Rust validator (`clients::field_options`),
    plus the routes the proxy applies profiles on. An older native core without the call: routes only."""
    try:
        out = json.loads(client_profiles.options_text())
    except Exception:  # noqa: BLE001
        out = {}
    return {**out, "routes": list(CLIENT_ROUTES)}


def _parse_text(data: bytes) -> Optional[dict]:
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return {}
    try:
        v = json.loads(text)
    except ValueError:
        try:
            import yaml  # an operator's YAML CC_CLIENTS_FILE (read-only here)
            v = yaml.safe_load(text)
        except Exception:  # noqa: BLE001
            return None
    return v if isinstance(v, dict) else ({} if v is None else None)


def _ids(table: dict) -> str:
    ids = sorted(k for k in (table.get("clients") or {}) if isinstance(k, str) and _ID.match(k))
    if isinstance(table.get("default_client"), dict):
        ids.append("default")
    return ",".join(ids)[:300] or "-"


def _backups(d: Path) -> list:
    try:
        names = [f.name for f in d.iterdir() if BACKUP_RE.fullmatch(f.name) and f.is_file()]
    except OSError:
        return []
    return sorted(names, reverse=True)


def _stamp(d: Path) -> str:
    t = datetime.now(timezone.utc)
    while True:
        name = "clients.json.bak." + t.strftime("%Y%m%dT%H%M%S%fZ")
        if not (d / name).exists():
            return name
        t = t.replace(microsecond=(t.microsecond + 1) % 1_000_000)


def _is_link(p: Path) -> bool:
    """A symlink or any reparse point (Windows junction) at the managed path: never written through."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return p.is_symlink() or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _atomic_write(p: Path, data: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f".{p.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(tmp, p)
        except PermissionError:  # Windows: a reader holding the file open; one retry, then the caller's 503
            time.sleep(0.05)
            os.replace(tmp, p)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def register_routes(app: Any, audit: Optional[Callable[..., Any]] = None,
                    clock: Callable[[], float] = time.monotonic) -> None:
    """`audit(actor, action, resource_id, request, detail)` is the dashboard's strict audit writer (raises when the
    row cannot be written)."""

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

    def _table(body: dict):
        t = body.get("table")
        return t if isinstance(t, dict) else None

    @app.get("/api/connect/clients/config")
    async def clients_config():
        def answer() -> dict:
            client_profiles.reload_if_changed()
            env = client_profiles.env_file()
            p = Path(env) if env else client_profiles.managed_path()
            data = _read(p)
            content, file_issues = (None, [])
            if data is not None:
                parsed = _parse_text(data)
                verdict = check(parsed) if isinstance(parsed, dict) else {"ok": False, "issues": [{"code": "unparseable", "client": None, "field": None}]}
                if verdict["ok"]:
                    content = parsed
                else:
                    file_issues = verdict["issues"]
            else:
                content = {}
            eff = client_profiles.effective()
            from context_compiler.dashboard.routing_api import file_label
            from context_compiler.dashboard import upstreams_api
            return {"exists": data is not None, "version": version_of(data), "file_name": file_label(str(p)),
                    "env_file_in_use": bool(env), "content": content, "file_issues": file_issues,
                    "effective": {"clients": eff.get("clients") or {}, "default_client": eff.get("default_client"),
                                  "operator_default": bool(eff.get("operator_default")), "digest": eff.get("digest")},
                    "built_in": list(BUILT_IN), "backups": KEEP_BACKUPS, "max_body": MAX_BODY,
                    "options": options(), "upstreams": upstreams_api.row_choices()}
        return await run_in_threadpool(answer)

    @app.post("/api/connect/clients/validate")
    async def clients_validate(request: Request):
        body, bad = await _body(request, ("table",), ("table",))
        if bad:
            return bad
        t = _table(body)
        if t is None:
            return _err(400, "bad_body")
        return await run_in_threadpool(check, t)

    @app.post("/api/connect/clients/match")
    async def clients_match(request: Request):
        body, bad = await _body(request, ("route", "user_agent"), ("route",))
        if bad:
            return bad
        route, ua = body.get("route"), body.get("user_agent", "")
        if not isinstance(route, str) or not isinstance(ua, str) or len(route) > 300 or len(ua) > 500:
            return _err(400, "bad_body")
        r = route.split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
        if r not in CLIENT_ROUTES:
            return {"route": r, "applies": False, "client": None, "matched_by": None, "profile": None,
                    "routes": list(CLIENT_ROUTES)}

        def resolve() -> dict:
            client_profiles.reload_if_changed()
            res = client_profiles.resolve(r, ua)
            from context_compiler.dashboard.routing_api import _profile
            by = res.get("matched_by")
            return {"route": r, "applies": True, "client": "default" if by == "default" else res.get("client"),
                    "matched_by": by, "default_applied": client_profiles.has_operator_default(),
                    "profile": _profile({**(res.get("profile") or {}), "protection_levels": res.get("protection_levels")}, "")}
        return await run_in_threadpool(resolve)

    async def _write(request: Request, table: dict, expected: Any, action: str, extra: str = "") -> Any:
        """The shared save pipeline: env check, version check, validation, audit first, backup, atomic write."""
        if client_profiles.env_file():
            return _err(409, "env_file_in_use")
        if expected is not None and not isinstance(expected, str):
            return _err(400, "bad_body")
        p = client_profiles.managed_path()
        if _is_link(p):
            return _err(409, "managed_file_is_link")
        cur = await run_in_threadpool(_read, p)
        cur_v = version_of(cur)
        if expected != cur_v:
            return _err(409, "stale", version=cur_v)
        verdict = await run_in_threadpool(check, table)
        if not verdict["ok"]:
            return _err(422, "invalid", issues=verdict["issues"])
        data = (json.dumps(table, indent=2, sort_keys=True) + "\n").encode("utf-8")
        new_v = version_of(data)
        actor = _actor(request)
        if audit is None:
            return _err(503, "audit_unavailable")
        try:  # the record comes first: no change without an audit row
            await audit(actor, action, "clients.json", request,
                        f"ids={_ids(table)}; outcome=valid; from={cur_v or 'none'}; to={new_v}{extra}")
        except Exception:  # noqa: BLE001
            return _err(503, "audit_unavailable")

        def write() -> bool:
            with _WRITE_LOCK:
                if version_of(_read(p)) != cur_v or _is_link(p):
                    return False  # another save got in between: nothing written
                _write_locked()
            return True

        def _write_locked() -> None:
            if cur is not None:
                (p.parent / _stamp(p.parent)).write_bytes(cur)
                for old in _backups(p.parent)[KEEP_BACKUPS:]:
                    try:
                        (p.parent / old).unlink()
                    except OSError:
                        pass
            _atomic_write(p, data)
        try:
            done = await run_in_threadpool(write)
        except Exception as e:  # noqa: BLE001
            logger.warning("clients file write failed: %s", type(e).__name__)
            try:
                await audit(actor, action + "_failed", "clients.json", request, "reason=write_failed")
            except Exception:  # noqa: BLE001
                logger.warning("audit_write_failed (%s_failed)", action)
            return _err(503, "write_failed")
        if not done:
            try:
                await audit(actor, action + "_failed", "clients.json", request, "reason=stale")
            except Exception:  # noqa: BLE001
                logger.warning("audit_write_failed (%s_failed)", action)
            return _err(409, "stale")
        try:
            await run_in_threadpool(client_profiles.reload_now)
        except Exception as e:  # noqa: BLE001
            logger.warning("clients reload after save failed: %s", type(e).__name__)
        from context_compiler.dashboard import routing_api
        routing_api.clear_cache()
        return {"saved": True, "version": new_v, "ids": _ids(table).split(",") if _ids(table) != "-" else []}

    def _limited(request: Request) -> bool:
        return not _limiter.allow(_actor(request), clock())

    @app.put("/api/connect/clients/config")
    async def clients_save(request: Request):
        body, bad = await _body(request, ("table", "expected_version"), ("table", "expected_version"))
        if bad:
            return bad
        t = _table(body)
        if t is None:
            return _err(400, "bad_body")
        if _limited(request):
            return _err(429, "rate_limited")
        return await _write(request, t, body.get("expected_version"), "clients_save")

    @app.get("/api/connect/clients/versions")
    async def clients_versions():
        def answer() -> dict:
            d = client_profiles.managed_path().parent
            out = []
            for n in _backups(d)[:KEEP_BACKUPS]:
                m = BACKUP_RE.fullmatch(n)
                try:
                    at = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    at = None
                out.append({"name": n, "at": at, "version": version_of(_read(d / n))})
            return {"versions": out, "env_file_in_use": bool(client_profiles.env_file())}
        return await run_in_threadpool(answer)

    @app.post("/api/connect/clients/revert")
    async def clients_revert(request: Request):
        body, bad = await _body(request, ("name", "expected_version"), ("name", "expected_version"))
        if bad:
            return bad
        name = body.get("name")
        if not isinstance(name, str) or not BACKUP_RE.fullmatch(name):
            return _err(400, "bad_name")
        if _limited(request):
            return _err(429, "rate_limited")
        d = client_profiles.managed_path().parent
        data = await run_in_threadpool(_read, d / name)
        if data is None:
            return _err(404, "backup_not_found")
        t = _parse_text(data)
        if t is None:
            return _err(422, "invalid", issues=[{"code": "unparseable", "client": None, "field": None}])
        return await _write(request, t, body.get("expected_version"), "clients_revert", f"; backup={name}")
