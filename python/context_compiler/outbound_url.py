"""Outbound URL guard (security review ent-security-review, finding F-01).

One rule for the URLs an administrator can configure that this server later calls: alert and rule webhooks,
breakpoint alert URLs, connector hosts and SSO issuers. It applies the address rules the MCP and A2A gateways use. The decisions are
Rust (`cc_catalog::outbound`, see `_core.outbound_*`); this module reads the environment and does the I/O. A core
without the outbound contract makes every check refuse.

- Only `http` and `https`, a host, no user info. (`urllib` would also open `file://` and `ftp://`.)
- Never, in any mode: a link-local, unspecified or multicast literal (169.254.169.254 and its alternative spellings),
  or the cloud metadata host names. A DNS name is resolved and refused when any answer is one of those.
- In shared mode (`CC_INSTALL_MODE=shared`): also no loopback, private, shared-range, ULA or reserved address and no
  `localhost` name, because there the proxy host is a server inside someone's network.
- In local mode a loopback or private target stays allowed: a single user notifying a service on their own machine.

DNS rebinding (finding F-08): `pinned_opener()` resolves the host again when the connection is made, applies the same
rules to every answer, and connects to that validated address (the pin) while the Host header and the TLS server name
stay the URL's host name. A redirect is followed by the same handlers, so each hop is checked the same way. Environment
proxies (`HTTP(S)_PROXY`) are never used by this opener: a proxy that resolves names itself would make the pin
meaningless.

Corporate proxy (`CC_OUTBOUND_PROXY`, admin-set, off by default): where only a proxy reaches the internet, the admin
names it explicitly (`http://proxy:3128` or `https://proxy:3129`, optional `user:pass@`). The destination is still
validated and resolved by us; the proxy only ever receives the VALIDATED destination IP, never a name:
HTTPS goes through `CONNECT <validated-ip>:<port>` and the TLS handshake inside the tunnel uses the URL's host name
for SNI and the certificate check; plain HTTP is sent with the validated IP as the request target and the host name
in the Host header. The proxy address itself is checked once at start (`validate_outbound_proxy`): http or https, a
host, never a link-local, unspecified or multicast address or a metadata name (loopback and private stay allowed:
corporate proxies are internal). `NO_PROXY` (exact names, `.suffix` entries, `*`) sends those hosts DIRECT; the direct
path applies the same destination rules, so it can only narrow what the proxy sees, never widen what may be reached.
"""
from __future__ import annotations

import http.client
import base64
import logging
import os
import socket
import ssl
import urllib.request
from typing import Any
from urllib.parse import unquote, urlsplit

from context_compiler import _core

logger = logging.getLogger(__name__)

MODE_ENV = "CC_INSTALL_MODE"
METADATA_NAMES = ("metadata.google.internal", "metadata.goog", "instance-data", "instance-data.ec2.internal")
REFUSED = "url refused: only http(s) to a host that is not link-local, loopback or private (shared mode)"
OUTBOUND_CONTRACT = 1

# The decisions (which address, name, scheme and proxy is refused; which DNS answer to connect to) are Rust
# (`cc_catalog::outbound`); this module reads the environment and does the I/O (getaddrinfo, sockets, TLS, openers).


def _strict() -> bool:
    return os.environ.get("CC_CORE_STRICT", "").strip() == "1"


def _handshake() -> bool:
    """Whether the loaded core answers OUTBOUND_CONTRACT. A core that does not makes every decision here refuse (fail
    closed); under CC_CORE_STRICT=1 it raises ImportError instead."""
    try:
        ok = int(_core.outbound_contract()) == OUTBOUND_CONTRACT
    except Exception:  # noqa: BLE001 - a core without the symbol, or an odd answer, does not speak the contract
        ok = False
    if not ok:
        msg = (f"context_compiler._core does not answer outbound contract {OUTBOUND_CONTRACT}: outbound URLs will be "
               f"refused; rebuild it: cd python && python dev_build_core.py")
        if _strict():
            raise ImportError(msg + " [CC_CORE_STRICT=1]")
        logger.error(msg)
    return ok


_SUPPORTED = _handshake()


class OutboundUrlError(ValueError):
    """The URL may not be called. The message is fixed and never contains the URL."""


def _shared() -> bool:
    return os.environ.get(MODE_ENV, "").strip().lower() == "shared"


def resolve_validated(host: str, port: int, *, loopback_ok: bool = False) -> str:
    """The address to connect to for `host`: every DNS answer (or the literal) must pass the outbound rules, else
    raises OutboundUrlError; an unresolvable name raises OSError. Called at connect time (F-08) and at save time.
    `loopback_ok`: a loopback literal or `localhost` stays allowed in shared mode too (the SSO provider on this machine,
    which idp_store.issuer_allowed permits); a DNS name that resolves to loopback is never exempted."""
    bad = OutboundUrlError(REFUSED)
    if not _SUPPORTED:
        raise bad
    shared = _shared()
    kind, value = _core.outbound_plan_host(host or "", shared, loopback_ok)
    if kind == "refused":
        raise bad
    if kind == "connect":
        return value
    name = (host or "").lower().rstrip(".")
    answers = [info[4][0] for info in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)]
    verdict, address = _core.outbound_pick(answers, shared, value == "loopback")
    if verdict == "refused":
        raise bad
    if verdict == "none":
        raise OSError("no address")
    return address


def host_resolves_refused(host: str) -> bool:
    """True when the name (not a literal) resolves to an address the outbound rules refuse. Unresolvable: False."""
    if not _SUPPORTED:
        return True
    if not _core.outbound_is_resolvable_name(host or ""):  # a literal or localhost: judged elsewhere
        return False
    try:
        resolve_validated(host, 443)
        return False
    except OutboundUrlError:
        return True
    except OSError:
        return False


def check_outbound_url(url: Any, *, https_only: bool = False, resolve: bool = True) -> str:
    """The URL when it may be called, else raises OutboundUrlError(REFUSED)."""
    bad = OutboundUrlError(REFUSED)
    if not _SUPPORTED or not isinstance(url, str):
        raise bad
    url = _core.outbound_url_precheck(url)
    if url is None:
        raise bad
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname or ""
    except ValueError:
        raise bad from None
    verdict = _core.outbound_url_check(parts.scheme, host, bool(parts.username or parts.password), https_only, _shared())
    if verdict == 0:
        raise bad
    if verdict == 2 and resolve:
        try:
            resolve_validated(host, port or (443 if parts.scheme == "https" else 80))
        except OSError:
            return url  # unresolvable now: the call itself will fail; nothing was reached
    return url


def never_reachable_host(host: str) -> bool:
    """True for a host that is never a legitimate target in any mode: a link-local, unspecified or multicast literal
    (any spelling) or a cloud metadata name. No DNS lookup. Used where loopback http stays allowed (SSO issuers)."""
    return True if not _SUPPORTED else bool(_core.outbound_never_reachable_host(host or ""))


def outbound_allowed(url: Any, *, https_only: bool = False, resolve: bool = True) -> bool:
    try:
        check_outbound_url(url, https_only=https_only, resolve=resolve)
        return True
    except OutboundUrlError:
        return False


# --- corporate proxy (CC_OUTBOUND_PROXY) -----------------------------------------------------------------------------

PROXY_ENV = "CC_OUTBOUND_PROXY"
NO_PROXY_ENV = "NO_PROXY"
PROXY_REFUSED = "CC_OUTBOUND_PROXY must be http(s)://host[:port] with a host that is not link-local or a metadata name"


class OutboundProxy:
    """A validated proxy: scheme, host, port and an optional Proxy-Authorization value (never logged)."""

    def __init__(self, scheme: str, host: str, port: int, auth: Any = None):
        self.scheme, self.host, self.port, self.auth = scheme, host, port, auth

    def connect(self, timeout: Any, source: Any) -> socket.socket:
        """A connection to the proxy at an address that passed the never-rules (TLS to it for an https proxy)."""
        ip = resolve_validated(self.host, self.port, loopback_ok=True)
        sock = socket.create_connection((ip, self.port), timeout, source)
        if self.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
        return sock


def parse_outbound_proxy(value: Any) -> Any:
    """The OutboundProxy for a `CC_OUTBOUND_PROXY` value; None for an empty one; OutboundUrlError(PROXY_REFUSED) for
    anything else that is not an acceptable proxy. The host is also resolved: every answer must pass the never-rules
    (an unresolvable name is not refused here: the call fails later and reaches nothing)."""
    bad = OutboundUrlError(PROXY_REFUSED)
    if not isinstance(value, str) or not value.strip():
        return None
    if not _SUPPORTED:
        raise bad
    try:
        parts = urlsplit(value.strip())
        port = parts.port
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        raise bad from None
    port = _core.outbound_proxy_check(parts.scheme, host, port, parts.path, parts.query, parts.fragment)
    if port is None:
        raise bad
    try:
        resolve_validated(host, port, loopback_ok=True)
    except OutboundUrlError:
        raise bad from None
    except OSError:
        pass
    auth = None
    if parts.username is not None:
        raw = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode()
        auth = "Basic " + base64.b64encode(raw).decode()
    return OutboundProxy(parts.scheme, host, port, auth)


def validate_outbound_proxy() -> Any:
    """Start-up check of `CC_OUTBOUND_PROXY`: the OutboundProxy, None when unset; raises OutboundUrlError."""
    return parse_outbound_proxy(os.environ.get(PROXY_ENV, ""))


def _no_proxy(host: str) -> bool:
    return _SUPPORTED and bool(_core.outbound_no_proxy(
        host or "", os.environ.get(NO_PROXY_ENV, os.environ.get(NO_PROXY_ENV.lower(), ""))))


def _proxy_for(host: str) -> Any:
    proxy = validate_outbound_proxy()
    return None if proxy is None or _no_proxy(host) else proxy


def _netloc(ip: str, port: int) -> str:
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def _tunnel(sock: socket.socket, proxy: OutboundProxy, ip: str, port: int) -> None:
    """CONNECT to the validated address; raises OSError unless the proxy answers 2xx."""
    target = _netloc(ip, port)
    head = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
    if proxy.auth:
        head += f"Proxy-Authorization: {proxy.auth}\r\n"
    sock.sendall((head + "\r\n").encode("ascii"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(1)
        if not chunk or len(buf) > 16384:
            raise OSError("proxy tunnel failed")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or not status[1].startswith(b"2"):
        raise OSError("proxy tunnel refused")


# --- connect-time pinning (F-08) ---------------------------------------------------------------------------------------

def _resolve(conn: Any) -> str:
    """The validated address for a pinned connection: `resolve_validated`, or the opener's own `resolver` (a caller
    whose rule is decided elsewhere in Rust, such as model endpoints with the operator's allow-list)."""
    if conn.resolver is not None:
        return conn.resolver(conn.host, conn.port)
    return resolve_validated(conn.host, conn.port, loopback_ok=conn.loopback_ok)


class _PinnedHTTP(http.client.HTTPConnection):
    loopback_ok = False
    resolver: Any = None
    _pin: Any = None

    def _pinned(self) -> tuple:
        if self._pin is None:  # one validated answer per connection
            self._pin = (_resolve(self), _proxy_for(self.host))
        return self._pin

    def putrequest(self, method: str, url: str, *a: Any, **k: Any) -> Any:
        ip, proxy = self._pinned()
        if proxy is not None and url.startswith("/"):  # via the proxy: the validated IP is the target, never a name
            url = f"http://{_netloc(ip, self.port)}{url}"
        out = super().putrequest(method, url, *a, **k)  # Host: stays the URL's host name
        if proxy is not None and proxy.auth:
            self.putheader("Proxy-Authorization", proxy.auth)
        return out

    def connect(self) -> None:
        ip, proxy = self._pinned()
        if proxy is None:
            self.sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
        else:
            self.sock = proxy.connect(self.timeout, self.source_address)
        self._pin = None


class _PinnedHTTPS(http.client.HTTPSConnection):
    loopback_ok = False
    resolver: Any = None

    def connect(self) -> None:
        ip = _resolve(self)
        proxy = _proxy_for(self.host)
        if proxy is None:
            sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
        else:
            sock = proxy.connect(self.timeout, self.source_address)
            try:
                _tunnel(sock, proxy, ip, self.port)
            except BaseException:
                sock.close()
                raise
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # SNI and certificate check: the name


class _HTTPHandler(urllib.request.HTTPHandler):
    conn = _PinnedHTTP

    def http_open(self, req: Any) -> Any:
        return self.do_open(self.conn, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    conn = _PinnedHTTPS

    def https_open(self, req: Any) -> Any:
        return self.do_open(self.conn, req, context=self._context)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 30x answer is a failure (it would send custom headers to another host)."""

    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


def pinned_opener(*, follow_redirects: bool = True, loopback_ok: bool = False,
                  resolver: Any = None) -> urllib.request.OpenerDirector:
    """An opener whose connections go to an address validated at connect time (see the module note). `resolver(host,
    port)` replaces `resolve_validated` for this opener: it returns the address to connect to or raises
    OutboundUrlError / OSError (model connections pass theirs, `models_store.endpoint_address`)."""
    opener = urllib.request.OpenerDirector()
    http_h, https_h = _HTTPHandler(), _HTTPSHandler()
    if loopback_ok or resolver is not None:
        own = {"loopback_ok": loopback_ok, "resolver": staticmethod(resolver) if resolver is not None else None}
        http_h.conn = type("_OwnHTTP", (_PinnedHTTP,), own)
        https_h.conn = type("_OwnHTTPS", (_PinnedHTTPS,), own)
    for h in (urllib.request.UnknownHandler(), http_h, https_h, urllib.request.HTTPDefaultErrorHandler(),
              urllib.request.HTTPRedirectHandler() if follow_redirects else NoRedirect(),
              urllib.request.HTTPErrorProcessor()):
        opener.add_handler(h)
    return opener
