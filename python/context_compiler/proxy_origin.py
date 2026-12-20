"""Host and Origin checks on the proxy's request path (security audit M1: DNS rebinding and cross-site requests).

Why: in local mode the proxy adds the machine's provider key to a request that carries no credential. A web page the
user merely visits can reach a loopback port two ways: by rebinding its own DNS name to 127.0.0.1 (the browser then
sends the page's name as `Host`), or by a plain cross-site request (the browser then sends the page's `Origin`, and
`Sec-Fetch-Site: cross-site`). Neither header can be forged by a page, and command-line clients and SDKs send no
`Origin` at all, so both checks cost real clients nothing.

The rules (Python, because they read the handler's headers; no content is involved):

Host (`host_not_allowed`), enforced in local mode, and in shared mode only once CC_PROXY_ALLOWED_HOSTS is set (a
shared install sits behind a reverse proxy under a name only the operator knows, and identifies callers by token):
    * `localhost` and every IP address literal pass: a rebinding page can only send a DNS name, never an address
    * a name listed in CC_PROXY_ALLOWED_HOSTS passes (`name` on any port, `name:port` on that port only)
    * a request with no Host header passes (HTTP/1.0 tools; a browser always sends one); two Host headers never do

Origin (`origin_not_allowed`), enforced in both modes on every route except the MCP and A2A gateways (they keep their
own lists, CC_MCP_ALLOWED_ORIGINS and CC_A2A_ALLOWED_ORIGINS):
    * no `Origin` header passes, unless `Sec-Fetch-Site` says `cross-site` or `same-site` (a browser's request from
      another site that carries no Origin, such as an image or a link)
    * one `Origin` passes only when listed in CC_PROXY_ALLOWED_ORIGINS (comma list of `scheme://host[:port]`; `null`
      may be listed); several Origin headers never pass

Environment (read once at start; an entry that is not valid is logged, reported in /__cc_status and ignored, so it
allows nothing):
    CC_PROXY_ALLOWED_HOSTS     comma list of host names the proxy is reached under (its public name behind a reverse
                               proxy, a container service name). Wildcards are not supported.
    CC_PROXY_ALLOWED_ORIGINS   comma list of browser origins allowed to call the proxy. Default: none.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import threading
from typing import Iterable, Optional

logger = logging.getLogger("cc_proxy.origin")

HOSTS_ENV, ORIGINS_ENV = "CC_PROXY_ALLOWED_HOSTS", "CC_PROXY_ALLOWED_ORIGINS"
HOST_REFUSED, ORIGIN_REFUSED = "host_not_allowed", "origin_not_allowed"
STATUS = 403
#: Fixed texts (no header value is echoed back).
MESSAGES = {
    HOST_REFUSED: ("AgentQila: host_not_allowed: the proxy does not answer to this Host name. Use "
                   "http://localhost:<port> or the machine's address, or list the name in CC_PROXY_ALLOWED_HOSTS."),
    ORIGIN_REFUSED: ("AgentQila: origin_not_allowed: the proxy does not accept requests from web pages. List "
                     "the page's origin in CC_PROXY_ALLOWED_ORIGINS to allow it."),
}
_BROWSER_CROSS_SITE = ("cross-site", "same-site")


def split_host(value: str):
    """`Name:8760` -> ("name", 8760); `[::1]:8760` -> ("::1", 8760); `localhost` -> ("localhost", None). None when
    the value is not a host or host:port (empty, a wildcard, a path, user info, a bad port, an unbracketed IPv6
    address with a port)."""
    v = (value or "").strip().lower()
    port = None
    if v.startswith("["):
        end = v.find("]")
        if end < 0 or (v[end + 1:] and not v[end + 1:].startswith(":")):
            return None
        host, rest = v[1:end], v[end + 1:]
        port = rest[1:] if rest else None
    elif v.count(":") == 1:
        host, port = v.split(":")
    else:
        host = v
    if not host or any(c in host for c in "/@?#*, \t\\"):
        return None
    if port is None:
        return host, None
    if not (port.isascii() and port.isdigit()) or not 0 < int(port) < 65536:
        return None
    return host, int(port)


def is_address(host: str) -> bool:
    """An IPv4 or IPv6 address literal (what a DNS-rebinding page can never send as Host)."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _origin(value: str) -> Optional[str]:
    """An allow-list entry or header value in its compared form: lower case, no trailing slash. None when it is not
    `scheme://host[:port]` or `null`."""
    v = (value or "").strip().rstrip("/").lower()
    if v == "null":
        return v
    scheme, sep, rest = v.partition("://")
    if not sep or not scheme.replace("-", "").replace("+", "").replace(".", "").isalnum() or not rest:
        return None
    if any(c in rest for c in "/@?#*, \t\\"):
        return None
    return v


class OriginGuard:
    """The two checks with their allow-lists. `check` returns None (serve) or the refusal code; refusals are counted
    by code (numbers only) for /__cc_status and the metrics endpoint."""

    def __init__(self, hosts: Iterable = (), origins: Iterable[str] = (), invalid: Iterable[str] = ()):
        self.hosts = [h for h in hosts]              # (name, port or None)
        self.origins = frozenset(origins)
        self.invalid = sorted(set(invalid))          # the variables that held an entry that was ignored
        self._lock = threading.Lock()
        self.refused = {HOST_REFUSED: 0, ORIGIN_REFUSED: 0}

    @classmethod
    def from_env(cls, env=None) -> "OriginGuard":
        env = os.environ if env is None else env
        hosts, origins, invalid = [], [], []
        for entry in (env.get(HOSTS_ENV) or "").split(","):
            if entry.strip():
                got = split_host(entry)
                if got is None:
                    invalid.append(HOSTS_ENV)
                else:
                    hosts.append(got)
        for entry in (env.get(ORIGINS_ENV) or "").split(","):
            if entry.strip():
                got = _origin(entry)
                if got is None:
                    invalid.append(ORIGINS_ENV)
                else:
                    origins.append(got)
        for name in sorted(set(invalid)):
            logger.warning("%s holds an entry that is not valid (a host name or host:port for hosts, "
                           "scheme://host[:port] for origins; no wildcards): the entry is ignored", name)
        return cls(hosts, origins, invalid=invalid)

    def host_checked(self, shared: bool = False) -> bool:
        """Local mode: always. Shared mode: only once the operator listed the names the proxy answers to."""
        return (not shared) or bool(self.hosts)

    def host_ok(self, values) -> bool:
        values = list(values)
        if not values:
            return True
        if len(values) != 1:
            return False
        got = split_host(values[0])
        if got is None:
            return False
        host, port = got
        if host == "localhost" or is_address(host):
            return True
        return any(h == host and (p is None or p == port) for h, p in self.hosts)

    def origin_ok(self, origins, fetch_sites=()) -> bool:
        origins = list(origins)
        if not origins:
            return not any((v or "").strip().lower() in _BROWSER_CROSS_SITE for v in fetch_sites)
        if len(origins) != 1:
            return False
        return _origin(origins[0]) in self.origins and _origin(origins[0]) is not None

    def check(self, header_items, origin: bool = True, shared: bool = False) -> Optional[str]:
        """None to serve, else `host_not_allowed` / `origin_not_allowed`. `origin=False`: the route checks Origin
        against its own list (MCP, A2A); the Host rule still applies. `shared`: the install mode is shared."""
        hosts, origins, sites = [], [], []
        for k, v in header_items:
            name = k.lower()
            if name == "host":
                hosts.append(v)
            elif name == "origin":
                origins.append(v)
            elif name == "sec-fetch-site":
                sites.append(v)
        code = None
        if self.host_checked(shared) and not self.host_ok(hosts):
            code = HOST_REFUSED
        elif origin and not self.origin_ok(origins, sites):
            code = ORIGIN_REFUSED
        if code is not None:
            with self._lock:
                self.refused[code] += 1
        return code

    def status(self, shared: bool = False) -> dict:
        """/__cc_status.origin_guard: what is enforced and how often it refused (never a header value)."""
        with self._lock:
            refused = dict(self.refused)
        return {"host_check": self.host_checked(shared), "allowed_hosts": len(self.hosts),
                "allowed_origins": len(self.origins), "invalid_settings": list(self.invalid), "refused": refused}
