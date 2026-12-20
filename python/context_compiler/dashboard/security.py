"""Where the dashboard runs, and the few things that depend on it.

The default install is one person on their own machine: the dashboard bound to a loopback address. A shared install
(Docker, a team server) binds a public address and must not start with guessable credentials. This module answers
"is this bind / this request local?", owns the persistent token-signing secret and refuses unsafe starts. It decides
nothing about content. Access decisions (access.py) use it; auth providers stay in Python by design (spec 7 (b)).
"""
from __future__ import annotations

import ipaddress
import logging
import os
import secrets
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

SECRET_ENV = "CC_SECRET_KEY"
SECRET_PATH_ENV = "CC_DASHBOARD_SECRET_PATH"
USERS_PATH_ENV = "CC_DASHBOARD_USERS_PATH"
ADMIN_PASSWORD_ENV = "CC_ADMIN_PASSWORD"
API_KEY_ENV = "CC_DASHBOARD_API_KEY"
PUSH_TOKEN_ENV = "CC_DASHBOARD_PUSH_TOKEN"
ALLOWED_HOSTS_ENV = "CC_DASHBOARD_ALLOWED_HOSTS"
PUBLIC_URL_ENV = "CC_DASHBOARD_PUBLIC_URL"
TRUSTED_PROXIES_ENV = "CC_TRUSTED_PROXIES"
LOOPBACK_HOST_NAMES = ("localhost", "127.0.0.1", "::1")
MIN_SECRET_LEN = 32
MIN_PASSWORD_LEN = 12
DEFAULT_PASSWORDS = frozenset({
    "admin", "administrator", "password", "passw0rd", "changeme", "change-me", "secret", "123456", "12345678",
    "admin123", "cc", "root", "default", "letmein", "dashboard",
})
FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip")
_HEX = frozenset("0123456789abcdef")
# How long a reader waits for an empty or partly written secret file to be completed by another process (only the
# non-atomic fallback writes in place; see _create_secret) before refusing.
SECRET_WAIT_S = 2.0

logger = logging.getLogger("context_compiler.dashboard.security")


class InsecureStartup(RuntimeError):
    """The dashboard refuses to start; the message says what to set."""


def state_dir() -> Path:
    return Path.home() / ".context-compiler"


def secret_path() -> Path:
    env = os.environ.get(SECRET_PATH_ENV, "").strip()
    return Path(env) if env else state_dir() / "dashboard-secret.key"


def users_path() -> Path:
    env = os.environ.get(USERS_PATH_ENV, "").strip()
    return Path(env) if env else state_dir() / "dashboard-users.json"


def is_loopback_host(host: Optional[str]) -> bool:
    """127.0.0.0/8, ::1, ::ffff:127.0.0.0/104 (IPv4-mapped, as a dual-stack socket reports an IPv4 peer) or
    `localhost` (brackets allowed). Anything else, including 0.0.0.0 and ::, is not."""
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped.is_loopback if mapped is not None else ip.is_loopback)


def host_header_name(value: str) -> str:
    """The host part of a Host header: `[::1]:8741` -> `::1`, `localhost:8741` -> `localhost`."""
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v[1:v.find("]")] if "]" in v else v
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


def is_local_request(peer_host: Optional[str], headers: Mapping[str, str], bind_host: str) -> bool:
    """True only when all four hold: loopback bind, loopback peer, a loopback Host header (a DNS-rebinding page sends
    its own host name), and no forwarding header (a reverse proxy on this machine makes every peer look local)."""
    if not is_loopback_host(bind_host) or not is_loopback_host(peer_host):
        return False
    if any(h in headers for h in FORWARDING_HEADERS):  # present at all, even with an empty value
        return False
    return is_loopback_host(host_header_name(headers.get("host", "")))


def split_host_port(value: str) -> tuple:
    """`dash.example:8741` -> ("dash.example", 8741), `[::1]` -> ("::1", None), `::1` -> ("::1", None). Lowercase.
    ValueError for an empty host, a bad port or an unclosed bracket."""
    v = (value or "").strip().lower()
    port: Optional[str] = None
    if v.startswith("["):
        end = v.find("]")
        if end < 0 or (v[end + 1:] and not v[end + 1:].startswith(":")):
            raise ValueError(f"bad host {value!r}")
        host, rest = v[1:end], v[end + 1:]
        port = rest[1:] if rest else None
    elif v.count(":") == 1:
        host, port = v.split(":")
    else:
        host = v  # a name, an IPv4 address, or a bare IPv6 address (no port)
    if not host or any(c in host for c in "/@?#* \t"):
        raise ValueError(f"bad host {value!r}")
    if port is None:
        return host, None
    if not port.isdigit() or port.startswith("0") or not 0 < int(port) < 65536:  # no leading zeros
        raise ValueError(f"bad port in {value!r}")
    return host, int(port)


def host_allowlist(bind_host: str) -> list:
    """The (host, port or None) pairs a request's Host header may name, a defence against DNS rebinding (a page on
    another site whose name resolves to this machine sends its own name as Host). Every entry of
    CC_DASHBOARD_ALLOWED_HOSTS (comma list; `name` matches any port, `name:port` only that port); on a loopback bind
    also localhost, 127.0.0.1 and [::1] on any port (a dev server such as Vite proxies with its own port in Host; a
    rebinding page cannot send these names). Off loopback nothing is allowed by default (check_startup refuses to start without the variable). InsecureStartup for an
    entry that is not a host name, an address or host:port (a wildcard such as `*` is refused)."""
    allowed, bad = [], []
    for entry in os.environ.get(ALLOWED_HOSTS_ENV, "").split(","):
        if entry.strip():
            try:
                allowed.append(split_host_port(entry))
            except ValueError:
                bad.append(entry.strip())
    if bad:
        raise InsecureStartup(f"{ALLOWED_HOSTS_ENV}: not a host name or host:port: {', '.join(bad)} "
                              f"(wildcards are not supported; list every name browsers use)")
    if is_loopback_host(bind_host):
        allowed.extend((name, None) for name in LOOPBACK_HOST_NAMES)
    return allowed


def public_url() -> Optional[str]:
    """The dashboard's public URL from CC_DASHBOARD_PUBLIC_URL (read once, at startup): `scheme://host[:port]`,
    normalised (lowercase host), or None when unset. https, or plain http only to a loopback host; no user info,
    path, query or fragment. InsecureStartup otherwise. When set it is what browsers and the identity provider use:
    the OIDC redirect_uri, the device verification URI, SCIM locations, the expected Origin of the SSO exchange and
    the Secure flag of the dashboard's cookies. An environment setting only, never an org setting."""
    raw = os.environ.get(PUBLIC_URL_ENV, "").strip()
    if not raw:
        return None

    def bad(why: str) -> InsecureStartup:
        return InsecureStartup(f"{PUBLIC_URL_ENV}: {why}. Set it to the scheme and host[:port] browsers use, such "
                               f"as https://dashboard.example.com (no path, query or fragment), or unset it.")
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise bad("not a URL with a valid host and port") from None
    if parts.scheme not in ("http", "https") or not host:
        raise bad("must be an http(s) URL with a host")
    if parts.path or parts.query or parts.fragment or "?" in raw or "#" in raw:
        raise bad("must not have a path, query or fragment")
    if parts.username is not None or parts.password is not None or any(c.isspace() for c in raw):
        raise bad("must not carry user information or spaces")
    if parts.scheme == "http" and not is_loopback_host(host):
        raise bad("must be https unless the host is loopback")
    netloc = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    return f"{parts.scheme}://{netloc}"


def host_allowed(host_header: str, allowlist: list, scheme: str = "http") -> bool:
    """The Host header names an allowlist entry exactly (no trailing dot, IPv6 only in brackets, a Host is required).
    A Host without a port means the scheme's default port."""
    if (host_header or "").count(":") > 1 and not host_header.strip().startswith("["):
        return False  # an unbracketed IPv6 address is not a valid Host
    try:
        host, port = split_host_port(host_header)
    except ValueError:
        return False
    if port is None:
        port = 443 if scheme in ("https", "wss") else 80
    return any(h == host and (p is None or p == port) for h, p in allowlist)


def is_default_password(username: str, password: str) -> bool:
    p = (password or "").strip().lower()
    return not p or p in DEFAULT_PASSWORDS or p == (username or "").strip().lower()


def _read_secret(p: Path) -> Optional[str]:
    try:
        return p.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise InsecureStartup(
            f"cannot read the dashboard secret at {p} ({type(e).__name__}): fix it or set {SECRET_ENV}") from e


def _create_secret(p: Path) -> None:
    """Publish a new secret at `p` unless one already exists, so the file is never seen empty or half written.

    The hex is written to a private temp file in the same directory (mkstemp: O_EXCL, mode 0600), flushed and fsynced,
    then hard-linked to `p`; os.link fails rather than overwrite, so racing creators agree on the first one published.
    Where the file system has no hard links, fall back to O_CREAT|O_EXCL and write in place (readers then wait up to
    SECRET_WAIT_S for the content). On Windows mode 0600 only means "not read-only": the file keeps the profile's ACL."""
    p.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(value)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, str(p))
            return
        except FileExistsError:
            return  # another process published first: use its secret
        except OSError:
            pass  # no hard links here: fall through to the in-place fallback
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())


def _tighten(p: Path) -> None:
    """POSIX: an existing secret file readable by group or others is narrowed to 0600, with a warning."""
    if os.name != "posix":
        return
    try:
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            os.chmod(p, 0o600)
            logger.warning("dashboard secret %s had mode %o; narrowed to 600", p, mode)
    except OSError as e:
        raise InsecureStartup(f"cannot make the dashboard secret at {p} owner-only ({type(e).__name__})") from e


def _maybe_incomplete(text: str) -> bool:
    return len(text) < 64 and set(text) <= _HEX


def load_or_create_secret(path: Optional[Path] = None, *, create: bool = True) -> str:
    """The token-signing secret from `path` (default `secret_path()`), created once with 32 random bytes as 64 hex
    characters (see _create_secret). An empty or short hex file is re-read for up to SECRET_WAIT_S (another process may
    be finishing it), then refused. A file with other content is refused at once. The file is never overwritten."""
    p = path or secret_path()
    text = _read_secret(p)
    if text is None and create:
        _create_secret(p)
        text = _read_secret(p)
    if text is None:
        raise InsecureStartup(f"no dashboard secret at {p}: set {SECRET_ENV}")
    deadline = time.monotonic() + SECRET_WAIT_S
    while _maybe_incomplete(text) and time.monotonic() < deadline:
        time.sleep(0.05)
        text = _read_secret(p) or ""
    if _maybe_incomplete(text):
        raise InsecureStartup(
            f"{p} is empty or incomplete (an interrupted first start?): remove it so a new secret is created, "
            f"or set {SECRET_ENV}")
    if len(text) != 64 or not set(text) <= _HEX:
        raise InsecureStartup(
            f"{p} does not hold a dashboard secret (64 hex characters): remove it or set {SECRET_ENV}")
    _tighten(p)
    return text


_file_secrets: dict = {}


def token_secret() -> str:
    """`CC_SECRET_KEY` when set (read on every call), else the secret file (read once per path)."""
    env = os.environ.get(SECRET_ENV, "")
    if env:
        return env
    p = secret_path()
    if str(p) not in _file_secrets:
        _file_secrets[str(p)] = load_or_create_secret(p)
    return _file_secrets[str(p)]


def check_startup(bind_host: str, store: Any) -> None:
    """Refuse to serve a non-loopback bind with missing or weak credentials. A loopback bind needs nothing: the
    first admin password is generated (UserStore.ensure_admin) and the secret file is created on first use."""
    if is_loopback_host(bind_host):
        return
    problems = []
    env_secret = os.environ.get(SECRET_ENV, "")
    if env_secret:
        if len(env_secret) < MIN_SECRET_LEN:
            problems.append(f"{SECRET_ENV} is shorter than {MIN_SECRET_LEN} characters")
    elif secret_path().exists():
        try:
            load_or_create_secret(secret_path(), create=False)
        except InsecureStartup as e:
            problems.append(str(e))
    else:
        problems.append(f"set {SECRET_ENV} (at least {MIN_SECRET_LEN} random characters) so sign-ins survive "
                        f"restarts and every instance accepts the same tokens")
    if not store.has_admin():
        problems.append(f"no admin account: set {ADMIN_PASSWORD_ENV} (at least {MIN_PASSWORD_LEN} characters, "
                        f"not a default password)")
    weak = store.weak_users()
    if weak:
        problems.append("these accounts have a short password: " + ", ".join(weak)
                        + f" (set {ADMIN_PASSWORD_ENV} for admin, or delete them)")
    for name in (API_KEY_ENV, PUSH_TOKEN_ENV):
        value = os.environ.get(name, "")
        if value and len(value) < MIN_SECRET_LEN:
            problems.append(f"{name} is shorter than {MIN_SECRET_LEN} characters")
    try:
        if not host_allowlist(bind_host):
            problems.append(f"set {ALLOWED_HOSTS_ENV} to the host names browsers use for this dashboard (comma "
                            f"list, e.g. dash.example.com or dash.example.com:8741); a request naming any other "
                            f"host is refused (DNS-rebinding defence)")
    except InsecureStartup as e:
        problems.append(str(e))
    if problems:
        raise InsecureStartup(
            f"Refusing to serve the dashboard on {bind_host} (not a loopback address):\n  - "
            + "\n  - ".join(problems)
            + "\nOn your own machine, bind 127.0.0.1 (the default) instead. See docs/security.md.")


# ── Response headers (security review ent-security-review, F-02) ──────────────────────────────────────────────────

#: The dashboard serves its own built single-page app and its own API: nothing is loaded from another origin. Styles
#: keep 'unsafe-inline' (React inline style attributes); scripts do not. 'wasm-unsafe-eval' is the rule builder's
#: WebAssembly. frame-ancestors/X-Frame-Options stop the dashboard being framed (clickjacking of admin actions).
CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
                           "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
                           "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
HSTS = "max-age=31536000; includeSubDomains"


def security_headers(https: bool) -> dict:
    """The headers added to every response. HSTS only when the browser reached us over https (a plain-http dashboard
    on loopback must not pin the host to https)."""
    out = {"Content-Security-Policy": CONTENT_SECURITY_POLICY, "X-Content-Type-Options": "nosniff",
           "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
           "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
           "Cross-Origin-Opener-Policy": "same-origin"}
    if https:
        out["Strict-Transport-Security"] = HSTS
    return out


class SecurityHeaders:
    """Pure ASGI middleware: adds `security_headers` to every HTTP response (a header a route set itself is kept).
    `https(scope)` says whether the browser reached the dashboard over https."""

    def __init__(self, app: Any, https: Any = None):
        self.app = app
        self._https = https or (lambda scope: scope.get("scheme") == "https")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        extra = security_headers(bool(self._https(scope)))

        async def send_with(message: Any) -> None:
            if message.get("type") == "http.response.start":
                have = {k.lower() for k, _ in message.get("headers", [])}
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + [
                    (k.lower().encode(), v.encode()) for k, v in extra.items() if k.lower().encode() not in have]
            await send(message)

        await self.app(scope, receive, send_with)


def trusted_proxies() -> Any:
    """`CC_TRUSTED_PROXIES` (comma or space separated addresses and CIDRs) as a cc-core TrustedProxies; read once at
    start. Empty or unset: no forwarding header is ever believed (the peer address is the client). A bad entry, or a
    core that cannot parse the list, refuses the start rather than trusting more or less than the admin wrote."""
    from context_compiler.catalog import TrustedProxies
    raw = os.environ.get(TRUSTED_PROXIES_ENV, "").strip()
    try:
        return TrustedProxies(raw)
    except ValueError as e:
        raise InsecureStartup(f"{TRUSTED_PROXIES_ENV} is not a list of addresses or CIDRs ({e})") from None


def client_ip(request: Any) -> str:
    """The client address a request is counted under (sign-in throttle, request rate limit, audit rows): the TCP peer,
    or, only when that peer is in CC_TRUSTED_PROXIES, the address the proxy forwarded (cc-core decides)."""
    peer = request.client.host if getattr(request, "client", None) else "unknown"
    proxies = getattr(getattr((getattr(request, "scope", None) or {}).get("app"), "state", None), "trusted_proxies", None)
    if not proxies:
        return peer
    h = request.headers
    return proxies.client_address(peer, h.get("x-forwarded-for"), h.get("forwarded"))
