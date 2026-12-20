"""Check a provider key (connect your first agent): ONE authenticated read-only `GET <base>/v1/models` to the host the
proxy really uses for the family, under the same address guard as the unauthenticated upstream test
(dashboard/upstreams_api: port, reserved names, outbound policy, pinned addresses). 5 s total, no redirect followed, the
body is never read (status line only). The key goes into one request header and nowhere else: not the result, not a
log line, not an exception text. States: valid | rejected | rate_limited | unreachable | unknown."""
from __future__ import annotations

import http.client
import os
import socket
import ssl
import time
import urllib.parse
from typing import Any, Callable, Optional

from context_compiler import _core, upstream_routes

TOTAL_S = 5.0
CONNECT_S = 3.0
PATH = "/v1/models"
MESSAGES = {
    "valid": "The provider accepted this key.",
    "rejected": "The provider rejected this key. Check that it was copied whole and is still active.",
    "rate_limited": "The provider is rate limiting this key right now; try again in a minute.",
    "unreachable": "The provider could not be reached from this install, so the key was not checked.",
    "refused": "This address is not allowed for a key check, so no request was sent.",
    "unknown": "The provider answered in a way this check does not recognise, so the key was not confirmed.",
}


def _result(state: str, host: str, message_key: str = "") -> dict:
    return {"state": state, "message": MESSAGES[message_key or state], "host": host}


def _target(family: str, env: Any = None) -> tuple:
    """(scheme, host[:port], base_path) the proxy uses for the family. Anthropic: CC_UPSTREAM when set, else the public
    host. OpenAI (and any other family): the public host (a managed upstreams table is not consulted here)."""
    fam = next(f for f in _core.provider_key_families() if f["id"] == family)
    e = os.environ if env is None else env
    if family == "anthropic":
        raw = (e.get("CC_UPSTREAM") or "").strip()
        if raw:
            try:
                u = urllib.parse.urlsplit(raw)
                host = u.netloc.rsplit("@", 1)[-1]
                if u.scheme in ("https", "http") and host:
                    return u.scheme, host, u.path.rstrip("/")
            except ValueError:
                pass
    return "https", fam["public_host"], ""


def _guard(scheme: str, host: str) -> Optional[str]:
    """None when the target may be contacted, else a short refusal code (same rules as upstreams_api.probe)."""
    from context_compiler import outbound_url
    from context_compiler.dashboard import upstreams_api as ua
    try:
        name, port = ua._split_host(host.lower(), scheme)
    except ValueError:
        return "row_refused"
    loopback = name in ("localhost", "127.0.0.1", "::1")
    if loopback and not ua.sandbox():
        return "refused_address"
    if scheme != "https" and not (loopback and ua.sandbox()):  # a key never travels in cleartext
        return "not_https"
    if ua.reserved_host(name):
        return "reserved_host"
    if not loopback and port not in ua.ALLOWED_PORTS:
        return "port_not_allowed"
    if ua._shared() and (loopback or not outbound_url.outbound_allowed(f"{scheme}://{host}/", resolve=False)):
        return "refused_by_outbound_policy"
    return None


def real_transport(scheme: str, host: str, path: str, headers: dict, clock: Callable[[], float] = time.monotonic) -> int:
    """GET with a pinned, checked address; returns the status code only. Raises OSError-family on any failure."""
    from context_compiler.dashboard import upstreams_api as ua
    name, port = ua._split_host(host.lower(), scheme)
    loopback = name in ("localhost", "127.0.0.1", "::1")
    t0 = clock()
    pinned = ua.resolve_pinned(name, port, loopback)  # raises ua.Refused
    sock = None
    for ip in pinned:
        left = TOTAL_S - (clock() - t0)
        if left <= 0:
            raise socket.timeout()
        try:
            sock = ua._connect(ip, port, min(CONNECT_S, left))
            break
        except (socket.timeout, TimeoutError):
            raise
        except OSError:
            sock = None
    if sock is None:
        raise ConnectionError("connect_failed")
    try:
        if scheme == "https":
            sock.settimeout(max(TOTAL_S - (clock() - t0), 0.001))
            sock = ua._tls(sock, name)
        sock.settimeout(max(TOTAL_S - (clock() - t0), 0.001))
        conn = http.client.HTTPConnection(name, port, timeout=CONNECT_S)
        conn.sock = sock
        try:
            conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", host)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.putheader("Accept", "application/json")
            conn.putheader("User-Agent", "context-compiler-key-check")
            conn.putheader("Connection", "close")
            conn.endheaders()
            return conn.getresponse().status  # status line only; a 3xx is reported, never followed
        finally:
            conn.close()
            sock = None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def check(family: str, key: str, *, transport: Optional[Callable[..., int]] = None, env: Any = None) -> dict:
    """One read-only authenticated call. `transport(scheme, host, path, headers) -> status` is injectable (tests)."""
    scheme, host, base = _target(family, env)
    if _guard(scheme, host) is not None:
        return _result("unreachable", host, "refused")
    name, fmt = upstream_routes._HEADER[family]
    headers = {name: fmt.format(key)}
    if family == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    try:
        status = (transport or real_transport)(scheme, host, base + PATH, headers)
    except Exception:  # noqa: BLE001 - timeout, DNS, refused address, TLS: one state, never the exception text
        return _result("unreachable", host)
    if status == 200:
        return _result("valid", host)
    if status in (401, 403):
        return _result("rejected", host)
    if status == 429:
        return _result("rate_limited", host)
    return _result("unknown", host)
