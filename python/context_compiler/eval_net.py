"""Network hardening shared by the eval judge and the HTTP target (plan 2026-11-07, review rounds 1 and 2).

* http and https only. Link-local, cloud-metadata (169.254.0.0/16, fe80::/10, 100.64.0.0/10 incl. 100.100.100.200,
  fd00:ec2::254, `metadata.*` names), unspecified and multicast addresses are refused, whatever the spelling of the
  address: dotted, decimal, octal and hex IPv4 forms are normalised before the check.
* The name is resolved, every address is checked (one bad address refuses the name), and the connection goes to that
  checked address, so the connect step does no second lookup an attacker could answer differently (DNS rebinding).
  The Host header, SNI and certificate verification keep the original hostname.
* Loopback and private ranges are allowed for a local install (the base URL may be the local proxy or a local model
  server) and refused on a shared / server-side install unless `CC_EVAL_ALLOW_PRIVATE_URLS=1`.
* No redirects: a 3xx is an error, so a key or a body is never re-sent to a host the user did not name.
* The reply is read up to MAX_BODY bytes and within one total time budget (a slow drip cannot outlast it).
"""
from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

MAX_BODY = 1 << 20
_BLOCKED_NAMES = ("metadata", "metadata.google.internal", "instance-data")
_BLOCKED_NETS = tuple(ipaddress.ip_network(n) for n in (
    "169.254.0.0/16", "fe80::/10", "100.64.0.0/10", "0.0.0.0/8", "fd00:ec2::/64", "224.0.0.0/4", "ff00::/8"))


class NetRefused(ValueError):
    """A URL this module will not talk to. The message names the rule, never the URL's credentials."""


class NetError(Exception):
    """A transport failure with a content-free `code`."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def shared_mode() -> bool:
    return os.environ.get("CC_INSTALL_MODE", "").strip().lower() == "shared"


def allow_local(explicit: Optional[bool] = None) -> bool:
    """Whether loopback and private addresses may be used: yes for a local install, no on a shared one unless the
    operator opted in."""
    if explicit is not None:
        return explicit
    if os.environ.get("CC_EVAL_ALLOW_PRIVATE_URLS", "").strip() == "1":
        return True
    return not shared_mode()


def _parse_ip(host: str):
    """An IP object for any spelling of an address (dotted, decimal, octal, hex, IPv6 with zone), else None."""
    h = host.strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    if h and all(c in "0123456789abcdefxABCDEFX." for c in h):
        try:
            return ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(h)))  # decimal, octal, hex and short forms
        except OSError:
            return None
    return None


def _embedded_v4(ip) -> list:
    """The IPv4 addresses an IPv6 address carries inside it: mapped (::ffff:a.b.c.d), NAT64 (64:ff9b::/96 and the local
    64:ff9b:1::/48 prefix), IPv4-compatible (::a.b.c.d, above 0.255.255.255 so ::1 stays loopback) and 6to4
    (2002:AABB:CCDD::/48 carries a.b.c.d in bits 16-48). Else []."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return []
    n = int(ip)
    out = []
    if ip.ipv4_mapped is not None:
        out.append(ip.ipv4_mapped)
    if ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network("64:ff9b:1::/48"):
        out.append(ipaddress.IPv4Address(n & 0xFFFFFFFF))
    elif n >> 32 == 0 and n & 0xFFFFFFFF >= 0x01000000:
        out.append(ipaddress.IPv4Address(n & 0xFFFFFFFF))
    if ip in ipaddress.ip_network("2002::/16"):
        out.append(ipaddress.IPv4Address((n >> 80) & 0xFFFFFFFF))
    if ip.teredo is not None:  # 2001::/32: the Teredo server (bits 32-63) and the obfuscated client (last 32 bits)
        out.extend(ip.teredo)
    return out


def _rule(ip, local_ok: bool) -> Optional[str]:
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or any(ip in n for n in _BLOCKED_NETS):
        return "link-local, metadata, shared-address and unspecified addresses are not allowed"
    if not local_ok and (ip.is_loopback or ip.is_private):
        return "loopback and private addresses are not allowed on a shared install (CC_EVAL_ALLOW_PRIVATE_URLS=1 allows them)"
    return None


def blocked(ip, local_ok: bool) -> Optional[str]:
    """The rule an address breaks, or None. EVERY rule is applied to the address itself and to each IPv4 address it
    embeds (mapped, NAT64, IPv4-compatible, 6to4), so a private or loopback v4 behind a v6 prefix is still private."""
    for candidate in (ip, *_embedded_v4(ip)):
        why = _rule(candidate, local_ok)
        if why:
            return why
    return None


def resolve_checked(host: str, port: int, local_ok: Optional[bool] = None) -> list:
    """The addresses of `host` after checking ALL of them. One blocked address refuses the name. Raises NetRefused;
    NetError('network') when the name does not resolve."""
    local = allow_local(local_ok)
    lit = _parse_ip(host)
    if lit is not None:
        why = blocked(lit, local)
        if why:
            raise NetRefused(why)
        return [str(lit)]
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise NetError("network") from e
    addrs = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        why = blocked(ip, local)
        if why:
            raise NetRefused(f"the host resolves to a refused address: {why}")
        addrs.append(str(ip))
    if not addrs:
        raise NetError("network")
    return addrs


def check_url(url: str, local_ok: Optional[bool] = None) -> None:
    """Raise NetRefused unless `url` is an http(s) URL to an allowed host. An unresolvable name passes here (the
    connection reports it as a network error)."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise NetRefused("only http and https URLs are allowed")
    host = (u.hostname or "").lower()
    if not host:
        raise NetRefused("the URL has no host")
    if u.username or u.password:
        raise NetRefused("credentials in the URL are not allowed")
    if host in _BLOCKED_NAMES or host.startswith("metadata."):
        raise NetRefused("metadata services are not allowed")
    try:
        resolve_checked(host, u.port or (443 if u.scheme == "https" else 80), local_ok)
    except NetError:
        return


def _connect(pinned: list, port: int, timeout: float) -> socket.socket:
    last: Optional[OSError] = None
    for ip in pinned:
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as e:
            last = e
    raise last or OSError("no address")


def fetch(req: urllib.request.Request, timeout: float, max_bytes: int = MAX_BODY, local_ok: Optional[bool] = None,
          pinned: Optional[list] = None) -> bytes:
    """One request, no redirects, connected to the address that was checked, at most `max_bytes` of reply, and at most
    `timeout` seconds in total. Raises urllib.error.HTTPError for a status >= 300 (a redirect included), NetRefused for
    a refused URL, NetError('reply_too_large' | 'time_budget' | 'network'), and OSError for a transport failure.

    `pinned`: addresses the caller already resolved and checked under its own rule (the operator's model-endpoint list,
    `models_store.endpoint_pin`); no lookup is made and the connection goes to them. The rules that hold in every mode
    (link-local, metadata, unspecified, multicast) are still applied to each one here."""
    u = urllib.parse.urlsplit(req.full_url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise NetRefused("only plain http(s) URLs without credentials are allowed")
    host, tls = u.hostname, u.scheme == "https"
    if host.lower() in _BLOCKED_NAMES or host.lower().startswith("metadata."):
        raise NetRefused("metadata services are not allowed")
    port = u.port or (443 if tls else 80)
    deadline = time.monotonic() + timeout
    if pinned is None:
        pinned = resolve_checked(host, port, local_ok)  # the one lookup: the connection below goes to this address
    else:
        pinned = [str(a) for a in pinned]
        for a in pinned:
            try:
                why = blocked(ipaddress.ip_address(a.split("%", 1)[0]), True)
            except ValueError:
                why = "not an address"
            if why:
                raise NetRefused(why)
        if not pinned:
            raise NetError("network")
    conn_cls = http.client.HTTPSConnection if tls else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        sock = _connect(pinned, port, timeout)
        if tls:
            try:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)  # SNI and cert check: the hostname
            except BaseException:
                sock.close()  # the raw socket must not leak when the handshake fails
                raise
        conn.sock = sock
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        conn.request(req.get_method(), path, body=req.data, headers=dict(req.header_items()))
        sock.settimeout(max(deadline - time.monotonic(), 0.001))
        resp = conn.getresponse()
        if resp.status >= 300:
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason, resp.headers, None)
        # getresponse() may close the connection object (HTTP/1.0, Connection: close) and hand the live socket to the
        # response, so the read timeout is set on the response's own socket.
        live = getattr(getattr(resp.fp, "raw", None), "_sock", None) or sock
        chunks, size = [], 0
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise NetError("time_budget")
            try:
                live.settimeout(left)
            except OSError:
                pass  # the response is fully buffered; the next read returns what is left
            try:
                part = resp.read1(min(65536, max_bytes + 1 - size))
            except (socket.timeout, TimeoutError) as e:
                raise NetError("time_budget") from e
            if not part:
                break
            chunks.append(part)
            size += len(part)
            if size > max_bytes:
                raise NetError("reply_too_large")
        return b"".join(chunks)
    except (socket.timeout, TimeoutError) as e:  # a connect, handshake or first-byte timeout is a network failure
        raise OSError("timed out before a reply") from e
    finally:
        conn.close()
