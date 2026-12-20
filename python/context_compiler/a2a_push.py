"""The A2A push-notification relay (C3 R4, AG24, Task 8).

The remote agent never learns the caller's endpoint or token: it is given AQ's URL (`<CC_A2A_PUBLIC_URL>/a2a-push/<config
id>`) and a CC-minted token. When it calls that webhook, `PushRelay.handle_webhook`:

1. checks the token in constant time (a wrong or missing token is 401 and nothing is queued or delivered; an unknown
   config id answers the same 401);
2. reads the payload as strict JSON and hands it to the gateway's filter (`filter`, set by `Gateway`): the cc-a2a gate
   maps the ids, strips AQ metadata and runs the secret guard and moderation of the reply side (scan, redact, refuse);
   what the filter refuses is never delivered;
3. queues each filtered payload for delivery to the caller's URL.

Before EVERY delivery attempt (retries included) the worker asks `recheck(config_id)` (the gateway's
`push_recheck`: the config's row and every hop of its stored chain decided again): a reason drops the job (counted
`withheld` and `rechecked_out`), an exception is a retry on the normal schedule; nothing is delivered unchecked.

Delivery runs on bounded per-replica workers. The queue holds at most `queue_size` jobs: on overflow the oldest job is
dropped and counted. Per attempt (10 s, 3 retries after 1 s, 4 s, 16 s; at-least-once, the caller deduplicates):

- the stored URL is re-checked by cc-a2a (`push_url`: https, no userinfo / fragment / IP literal, host on the allow-list);
- the host is resolved and EVERY address must be public by cc-a2a's rule (`address_public`, Rust); one non-public
  address refuses the delivery;
- the connection goes to one of those checked addresses (pinned: the name is never resolved again) and the address is
  checked once more right before the connect and against the connected peer, so a DNS answer that changes between the
  check and the connect cannot reach a private address;
- TLS uses SNI and certificate verification against the original host name; a redirect is never followed (a 3xx is a
  refusal, its Location is never read); the response body is discarded.

The caller's credential (and notification token) is stored only as a blob encrypted with the vault's AES-256-GCM key
(`vault.encrypt` / `vault.decrypt`, key `CC_ENCRYPTION_KEY`); it is decrypted in the worker for one request and never
logged, returned or counted. Push is off (the gateway answers -32003, the card says false) unless `CC_A2A_PUBLIC_URL`,
`CC_A2A_PUSH_ALLOWED_HOSTS` and a usable vault key are all present; address decisions are the Rust core's, this module
only calls them."""
from __future__ import annotations

import collections
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from context_compiler import a2a_core, a2a_store
from context_compiler.mcp_gateway import Response, UpstreamUnavailable, _getaddrinfo, _header, _http_error, _strict_json

logger = logging.getLogger(__name__)

PUBLIC_URL_ENV = "CC_A2A_PUBLIC_URL"
ALLOWED_HOSTS_ENV = "CC_A2A_PUSH_ALLOWED_HOSTS"
VAULT_KEY_ENV = "CC_ENCRYPTION_KEY"
TOKEN_HEADER = "x-a2a-notification-token"
MAX_WEBHOOK_BYTES = 1024 * 1024
QUEUE_SIZE = 1024
WORKERS = 4
ATTEMPT_TIMEOUT_S = 10.0
RETRY_DELAYS_S = (1.0, 4.0, 16.0)
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_SCHEME = re.compile(r"[A-Za-z0-9._~+/-]{1,64}")
_VALUE = re.compile(r"[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?")
_USER_AGENT = "ContextCompiler-A2A-Push/1"
_STREAM_KEYS = frozenset(("task", "message", "statusUpdate", "artifactUpdate"))


class PushUnavailable(Exception):
    """The relay cannot do this now (no usable vault key, an encryption error). The message is fixed: never a value."""


class _Refused(Exception):
    """A delivery refused for good (no retry): `reason` is a fixed code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Retry(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _env_list(name: str) -> list:
    return [h.strip().lower() for h in (os.environ.get(name) or "").split(",") if h.strip()]


def public_url_ok(url: Any) -> bool:
    """The same shape cc-a2a takes for a gateway URL (`gateway_url_valid`): http(s), a host, no userinfo / query /
    fragment, printable. (A URL the gate refuses would make it refuse every request, so it is checked here first.)"""
    if not isinstance(url, str) or not (url.startswith("https://") or url.startswith("http://")) or len(url) > 2048:
        return False
    authority = url.split("://", 1)[1].split("/", 1)[0]
    return (bool(authority) and "@" not in authority and all(0x21 <= ord(c) < 0x7f and c != "\\" for c in url)
            and "?" not in url and "#" not in url)


class Delivery:
    """One queued delivery: the config, the payload, the attempt it is at."""
    __slots__ = ("config_id", "url", "scheme", "blob", "body", "attempt", "due")

    def __init__(self, config_id: str, url: str, scheme: Optional[str], blob: Optional[bytes], body: bytes):
        self.config_id, self.url, self.scheme, self.blob, self.body = config_id, url, scheme, blob, body
        self.attempt, self.due = 0, 0.0


def _default_socket(family: int, sockaddr: Any, timeout: float) -> socket.socket:
    """Connect to the checked address and check the connected peer once more; the socket is closed when the peer is
    not public (anything not provably public is refused)."""
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.settimeout(timeout)
        s.connect(sockaddr)
        if not a2a_store.address_public(s.getpeername()[0]):
            raise _Refused("address_refused")
        return s
    except BaseException:
        s.close()
        raise


def _default_resolve(host: str, port: int, timeout: float) -> list:
    try:
        infos = _getaddrinfo(host, port, timeout)
    except UpstreamUnavailable:
        raise _Retry("dns_failed") from None
    return [(fam, sa) for fam, _, _, _, sa in infos if fam in (socket.AF_INET, socket.AF_INET6)]


def tls_context() -> ssl.SSLContext:
    """Certificate and host name verification on, TLS 1.2 or later."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class _Pinned(http.client.HTTPSConnection):
    """HTTPS to checked addresses only: no resolution of its own, SNI and verification against `host`."""

    def __init__(self, host: str, port: int, relay: "PushRelay", addrs: list, timeout: float, deadline: float):
        super().__init__(host, port, timeout=timeout, context=relay._tls)
        self._relay, self._addrs, self._deadline, self._connect_timeout = relay, addrs, deadline, timeout

    def connect(self) -> None:
        sock = self._relay._connect_pinned(self._addrs, self._connect_timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            self.sock.settimeout(max(0.5, self._deadline - self._relay._clock()))
        except (OSError, ValueError):  # includes ssl.SSLError (a verification failure)
            sock.close()
            raise _Retry("tls_failed") from None


class PushRelay:
    """The push relay of one replica. `store` needs `push_delivery(config_id)` (the delivery facts, see
    `a2a_store.push_delivery`). `filter(delivery, payload)` -> list of JSON texts to deliver (empty: nothing), set by the
    gateway (`Gateway.push_filter`); a relay without one refuses every webhook (503).

    Injection points (tests): `resolve(host, port, timeout) -> [(family, sockaddr)]`, `socket_factory(family, sockaddr,
    timeout) -> socket`, `tls` (an SSLContext), `clock`. `workers=0` starts no thread: `process_due()` runs due jobs
    in the caller's thread."""

    def __init__(self, store: Any, *, public_url: Optional[str] = None, allowed_hosts: Optional[list] = None,
                 key: Optional[str] = None, filter: Optional[Callable[[dict, dict], Any]] = None,
                 recheck: Optional[Callable[[str], Optional[str]]] = None,
                 queue_size: int = QUEUE_SIZE, workers: int = WORKERS, retry_delays: tuple = RETRY_DELAYS_S,
                 timeout: float = ATTEMPT_TIMEOUT_S, resolve: Optional[Callable] = None,
                 socket_factory: Optional[Callable] = None, tls: Optional[ssl.SSLContext] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._store = store
        url = (public_url if public_url is not None else os.environ.get(PUBLIC_URL_ENV) or "").rstrip("/")
        self.public_url = url if public_url_ok(url) else None
        hosts = _env_list(ALLOWED_HOSTS_ENV) if allowed_hosts is None else [str(h).strip().lower() for h in allowed_hosts]
        hosts = [h for h in hosts if h]
        self.allowed_hosts = hosts if len(hosts) <= 256 and all(len(h) <= 253 for h in hosts) else []
        self._key = key if key is not None else (os.environ.get(VAULT_KEY_ENV) or "").strip()
        self.filter = filter
        #: `recheck(config_id) -> None | reason`, asked before EVERY delivery attempt (retries included; set by the
        #: gateway to `Gateway.push_recheck`): a reason drops the job (counted `rechecked_out`), an exception retries
        #: it on the normal schedule; nothing is ever delivered unchecked. None: no re-check (the webhook's filter
        #: only).
        self.recheck = recheck
        self.queue_size = max(1, int(queue_size))
        self._workers_n = max(0, int(workers))
        self._delays = tuple(retry_delays)
        self._timeout = timeout
        self._resolve = resolve or _default_resolve
        self._socket_factory = socket_factory or _default_socket
        self._tls = tls if tls is not None else tls_context()
        self._clock = clock
        self._jobs: "collections.OrderedDict[int, Delivery]" = collections.OrderedDict()
        self._seq = 0
        self._cv = threading.Condition()
        self._threads: list = []
        self._stopped = False
        self.counts: dict = {"webhooks": 0, "unauthorized": 0, "malformed": 0, "withheld": 0, "queued": 0,
                             "delivered": 0, "retried": 0, "dropped": 0, "failed": 0,
                             "rechecked_out": 0}
        self.failures: dict = {}

    # --- enabled -------------------------------------------------------------------------------------------------
    def vault_ready(self) -> bool:
        """Whether the vault key can encrypt (a 64-hex key). Without it no credential can be stored."""
        return bool(_HEX64.fullmatch(self._key or ""))

    @property
    def enabled(self) -> bool:
        """AG24: the public URL and the allow-list are both set, and the vault can encrypt; else push is off."""
        return self.public_url is not None and bool(self.allowed_hosts) and self.vault_ready()

    # --- the caller's credential: encrypted at rest --------------------------------------------------------------
    def seal(self, authentication: Any, token: Any) -> Optional[bytes]:
        """The caller's push credential (`{"scheme", "credentials"}`) and notification token as one vault-encrypted blob;
        None when there is neither. Raises PushUnavailable when the vault cannot encrypt (the config is then refused)."""
        creds = authentication.get("credentials") if isinstance(authentication, dict) else None
        if not creds and not token:
            return None
        if not self.vault_ready():
            raise PushUnavailable("vault_unavailable")
        from context_compiler import vault
        try:
            return vault.encrypt(json.dumps({"c": creds, "t": token}), self._key).encode("ascii")
        except Exception:  # noqa: BLE001 - the type is not even logged: the message could carry a value
            raise PushUnavailable("vault_unavailable") from None

    def _open(self, blob: Optional[bytes]) -> tuple:
        """-> (credentials | None, token | None). Raises _Refused when the blob cannot be read with the vault key."""
        if blob is None:
            return None, None
        from context_compiler import vault
        try:
            data = json.loads(vault.decrypt(bytes(blob).decode("ascii"), self._key))
            c, t = data.get("c"), data.get("t")
            if (c is not None and not isinstance(c, str)) or (t is not None and not isinstance(t, str)):
                raise ValueError
            return c, t
        except Exception:  # noqa: BLE001 - never a value, never the exception text
            raise _Refused("credential_unreadable") from None

    # --- the webhook ---------------------------------------------------------------------------------------------
    def _count(self, name: str, n: int = 1) -> None:
        with self._cv:
            self.counts[name] = self.counts.get(name, 0) + n

    def handle_webhook(self, config_id: Any, headers: Any, body: Any) -> Response:
        """`POST /a2a-push/<config id>` from the remote agent. 404 when push is off; 413; 401 for a missing or wrong
        token or an unknown config (the same answer, nothing delivered); 400 for a payload that is not one strict JSON
        stream response; 503 when the store or the filter cannot answer; else 202 (queued or withheld: the agent is
        not told which)."""
        if not self.enabled:
            return _http_error(404, "a2a_push_disabled")
        if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_WEBHOOK_BYTES:
            return _http_error(413, "body_too_large")
        self._count("webhooks")
        row = None
        if isinstance(config_id, str):
            try:
                row = self._store.push_delivery(config_id)
            except Exception as e:  # noqa: BLE001
                logger.warning("a2a push store failed: %s", type(e).__name__)
                return _http_error(503, "a2a_store_unavailable")
        presented = _header(headers, TOKEN_HEADER)
        if presented is None:
            auth = _header(headers, "authorization")
            if isinstance(auth, str) and auth[:7].lower() == "bearer ":
                presented = auth[7:].strip()
        expected = row.get("token_hash") if isinstance(row, dict) else None
        digest = hashlib.sha256((presented or "").encode("utf-8", "replace")).hexdigest()
        # always one constant-time comparison, against a dummy digest for an unknown config or a missing token
        ok = hmac.compare_digest(digest.encode("ascii"),
                                 (expected if isinstance(expected, str) and presented else "0" * 64).encode("ascii"))
        if not (ok and row is not None and presented):
            self._count("unauthorized")
            return _http_error(401, "unauthorized")
        try:
            payload = _strict_json(bytes(body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._count("malformed")
            return _http_error(400, "invalid_payload")
        if not isinstance(payload, dict) or len(payload) != 1 or next(iter(payload)) not in _STREAM_KEYS:
            self._count("malformed")
            return _http_error(400, "invalid_payload")
        if self.filter is None:
            return _http_error(503, "a2a_push_unavailable")
        try:
            texts = self.filter(row, payload)
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("a2a push filter failed: %s", type(e).__name__)
            return _http_error(503, "a2a_push_unavailable")
        if not texts:
            self._count("withheld")
        for text in texts or ():
            self.enqueue(Delivery(config_id, row["url"], row.get("auth_scheme"), row.get("auth_credential"),
                                  text.encode("utf-8")))
        return Response(202, [("Content-Type", "application/json")], [b'{"status":"accepted"}'])

    # --- the bounded queue ---------------------------------------------------------------------------------------
    def enqueue(self, job: Delivery, *, delay: float = 0.0) -> None:
        """Queue a job; at `queue_size` the OLDEST job is dropped (and counted)."""
        with self._cv:
            if self._stopped:
                return
            while len(self._jobs) >= self.queue_size:
                self._jobs.popitem(last=False)
                self.counts["dropped"] += 1
            self._seq += 1
            job.due = self._clock() + delay
            self._jobs[self._seq] = job
            if delay == 0.0:
                self.counts["queued"] += 1
            self._cv.notify()
            self._start_workers()

    def depth(self) -> int:
        with self._cv:
            return len(self._jobs)

    def _start_workers(self) -> None:
        # called with self._cv held
        while len(self._threads) < self._workers_n:
            t = threading.Thread(target=self._run, name="cc-a2a-push", daemon=True)
            self._threads.append(t)
            t.start()

    def _take(self) -> Optional[Delivery]:
        # called with self._cv held: the earliest-due job that is due now
        now = self._clock()
        best = None
        for seq, j in self._jobs.items():
            if j.due <= now and (best is None or j.due < self._jobs[best].due):
                best = seq
        return self._jobs.pop(best) if best is not None else None

    def _run(self) -> None:
        while True:
            with self._cv:
                job = self._take()
                while job is None:
                    if self._stopped:
                        return
                    nxt = min((j.due for j in self._jobs.values()), default=None)
                    self._cv.wait(None if nxt is None else max(0.01, min(1.0, nxt - self._clock())))
                    job = self._take()
            self._process(job)

    def process_due(self) -> int:
        """Run every job that is due now in this thread (tests, and a replica without workers). -> how many ran."""
        n = 0
        while True:
            with self._cv:
                job = self._take()
            if job is None:
                return n
            self._process(job)
            n += 1

    def stop(self) -> None:
        with self._cv:
            self._stopped = True
            self._cv.notify_all()
        for t in list(self._threads):
            t.join(timeout=2.0)

    def status(self) -> dict:
        """For `/__cc_status.a2a_gateway.push`: numbers and fixed codes only."""
        with self._cv:
            return {"enabled": self.enabled, "queue_depth": len(self._jobs), "queue_size": self.queue_size,
                    "drops": self.counts["dropped"], **{k: v for k, v in self.counts.items() if k != "dropped"},
                    "failures": dict(self.failures)}

    # --- delivery ------------------------------------------------------------------------------------------------
    def _process(self, job: Delivery) -> None:
        try:
            outcome = self._attempt(job)
        except _Refused as e:
            self._fail(e.reason)
            return
        except _Retry as e:
            outcome = e.reason
        except Exception as e:  # noqa: BLE001 - the type name only (a message could carry a value)
            logger.warning("a2a push delivery failed: %s", type(e).__name__)
            outcome = "delivery_error"
        if outcome is None:
            self._count("delivered")
            return
        if job.attempt >= len(self._delays):
            self._fail(outcome)
            return
        delay = self._delays[job.attempt]
        job.attempt += 1
        self._count("retried")
        self.enqueue(job, delay=delay)

    def _fail(self, reason: str) -> None:
        with self._cv:
            self.counts["failed"] += 1
            self.failures[reason] = self.failures.get(reason, 0) + 1

    def _connect_pinned(self, addrs: list, timeout: float) -> socket.socket:
        """Connect to the first reachable of the already-checked addresses. Every address is checked again right before
        its connect (a refusal here stops the delivery with no connection made)."""
        for family, sockaddr in addrs:
            if not a2a_store.address_public(sockaddr[0]):
                raise _Refused("address_refused")
            try:
                return self._socket_factory(family, sockaddr, timeout)
            except OSError:
                continue
        raise _Retry("connect_failed")

    def _recheck(self, job: Delivery) -> None:
        """Access decided again right before this attempt (AG24, Task 9): a reason drops the job for good (counted
        `withheld` and `rechecked_out`, the reason in `failures`); an exception is a retry (`recheck_unavailable`)."""
        if self.recheck is None:  # fail closed: access is never assumed
            raise _Refused("recheck_unconfigured")
        try:
            reason = self.recheck(job.config_id)
        except Exception as e:  # noqa: BLE001 - fail closed: never delivered unchecked, the type name only
            logger.warning("a2a push re-check failed: %s", type(e).__name__)
            raise _Retry("recheck_unavailable") from None
        if reason is not None:
            with self._cv:
                self.counts["withheld"] += 1
                self.counts["rechecked_out"] += 1
            r = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason) else "rechecked_out"
            raise _Refused(r)

    def _attempt(self, job: Delivery) -> Optional[str]:
        """One delivery attempt: None when delivered, else the retry reason; raises _Refused for a final refusal."""
        self._recheck(job)
        deadline = self._clock() + self._timeout
        checked = a2a_core.handle({"v": 1, "op": "push_url", "url": job.url, "allowed_hosts": self.allowed_hosts})
        if checked.get("ok") is not True:
            raise _Refused("url_refused")
        host, port = checked.get("host"), checked.get("port")
        parts = urlsplit(checked.get("url") or "")
        port = 443 if port is None else port
        if not isinstance(host, str) or not isinstance(port, int) or isinstance(port, bool):
            raise _Refused("url_refused")
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        addrs = self._resolve(host, port, self._timeout)
        if not addrs:
            raise _Retry("dns_failed")
        for _, sockaddr in addrs:  # every answer must be public: one that is not refuses the whole delivery
            if not a2a_store.address_public(sockaddr[0]):
                raise _Refused("address_refused")
        credentials, token = self._open(job.blob)
        headers = {"Content-Type": "application/json", "Accept": "*/*", "User-Agent": _USER_AGENT,
                   "Connection": "close"}
        if token:
            if not _VALUE.fullmatch(token):
                raise _Refused("credential_unreadable")
            headers["X-A2A-Notification-Token"] = token
        if credentials:
            scheme = job.scheme or "Bearer"
            if not _VALUE.fullmatch(credentials) or not _SCHEME.fullmatch(scheme):
                raise _Refused("credential_unreadable")
            headers["Authorization"] = f"{scheme} {credentials}"
        conn = _Pinned(host, port, self, addrs, self._timeout, deadline)
        try:
            conn.request("POST", path, body=job.body, headers=headers)
            status = conn.getresponse().status  # the body is never read: it is discarded with the connection
        except (_Refused, _Retry):
            raise
        except (OSError, http.client.HTTPException, ValueError):
            raise _Retry("delivery_failed") from None
        finally:
            conn.close()
        if 200 <= status < 300:
            return None
        if 300 <= status < 400:
            raise _Refused("redirect_refused")  # never followed, its Location never read
        if status in (408, 425, 429) or status >= 500:
            return f"http_{status}"
        raise _Refused("rejected")
