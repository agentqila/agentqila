"""C3 R3 gateway reconciliation job (plan 2026-10-22-c3-r3-gateways G14, G17-G24): pulls each registered gateway's
spend logs (LiteLLM `/spend/logs/v2`, Portkey Log Export), keeps only the allow-listed fields (cc-rules
`reconcile::parse_logs`, in Rust, before Python sees a row), stores them in `cc_gateway_costs` and records one
reconciliation per gateway, direction and window (`cc_gateway_reconciliations`, verdict by cc-rules
`reconcile::reconcile`). I/O only: every parse, match, price and verdict is Rust's.

- Report-only (G14, G18): nothing here reads or writes `cc_llm_usage`, budgets, the ledger or any decision; the gateway
  figure never enters a page total. Never on the proxy's request path.
- One runner per install: a tick holds the session advisory lock `cc_gateway_reconcile` for its whole run; a second
  replica's tick skips. Every 15 minutes (INTERVAL_S) per gateway over the settled window `[last end, now - 10 min)`
  (first run: the last 24 h); a window whose pull failed is pulled again by the next run, unless the failure is one
  the same input always gets (gateway_store.SETTLED_ERRORS: a core refusal such as `invalid_cc_rows`,
  `pull_too_many_rows`, `export_too_large`), recorded `unknown` with its code and settled. AQ requests and gateway rows
  left unmatched are re-examined for 24 h (REEXAMINE_S): later matches are stored on the gateway rows.
- AQ's side: the gateway's recorded requests (`cc_request_gateways`) with their usage; a gateway row's `cc_request_id`
  is trusted only where AQ merged it (`merged_metadata`); AQ's own cache-hit record (the reply header) is carried for
  Portkey, whose export has no cache status; relays (`relay_of`) are left out so a relay counts once (G15).
- A failed pull (fixed code in PULL_ERRORS) gives the verdict `unknown` with the code (`params.pull_error`), never ok,
  and stores no gateway row.
- Log-pull safety (G24): the admin URL meets gateway_store.check_url (the gateway URL rules: https, host allow-list,
  loopback only with CC_GATEWAY_ALLOW_LOOPBACK_HTTP=1); every resolved address is checked again (the MCP gateway's M6
  rule) and the connection goes to the checked address; redirects are never followed; connect 5 s, read 60 s, at most
  64 MiB per page or export; a Portkey export is polled at most 10 min and holds at most 50k rows, so the window is
  split until each export is under the cap. Portkey's signed download URL meets the same rules and gets no credential.
- Secrets: the log credential is a reference (`env:CC_GW_SECRET_<NAME>` / `file:`), read for the pull only. No
  gateway response body, prompt, URL or secret is stored or logged: logs carry gateway ids, codes and type names."""
from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import random
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit, urlunsplit

from context_compiler import gateway_core, gateway_store as gs

logger = logging.getLogger(__name__)

INTERVAL_S = 15 * 60
SETTLE_S = 10 * 60
FIRST_RUN_S = 24 * 3600
REEXAMINE_S = 24 * 3600
#: The longest window one pass reconciles (a longer outage is caught up over several passes).
MAX_WINDOW_S = 24 * 3600
TICK_S = 60.0
CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 60.0
MAX_BODY_BYTES = 64 * 1024 * 1024
LITELLM_PAGE_SIZE = 1000
MAX_PAGES = 2000
#: One LiteLLM pull (every page of the window) ends within this long (`pull_timeout` after).
LITELLM_PULL_MAX_S = 600.0
PORTKEY_EXPORT_CAP = 50000
PORTKEY_POLL_MAX_S = 600.0
PORTKEY_POLL_S = 2.0
#: The fewest seconds a Portkey export window is split down to; a window this short still at the cap fails.
MIN_SPLIT_S = 1
#: Portkey export fields (G17); `metadata` is read for `cc_request_id` only (everything else dropped in Rust).
PORTKEY_FIELDS = ("id", "trace_id", "metadata", "cost", "cost_currency", "ai_model", "req_units", "res_units",
                  "created_at")
LOCK_KEY = "cc_gateway_reconcile"
TRY_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext(%s))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext(%s))"
#: The fixed codes a failed pull reports (the window's `error`, verdict `unknown`).
PULL_ERRORS = ("pull_credential_missing", "pull_credential_unavailable", "pull_address_refused", "pull_redirect",
               "pull_rejected", "pull_server_error", "pull_timeout", "pull_too_large", "pull_unavailable",
               "pull_invalid", "pull_too_many_rows", "export_failed", "export_timeout", "export_too_large",
               "core_unavailable")
_EXPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_GW_ROW_KEYS = ("gw_id", "call_id", "cc_request_id", "model", "input_tokens", "cache_read_tokens",
                "cache_write_tokens", "output_tokens", "cost_micros", "cache_hit", "at_ms", "error", "cc_key")
_CC_ROW_KEYS = ("request_id", "model", "input_tokens", "cache_read_tokens", "cache_write_tokens",
                "cache_write_1h_tokens", "output_tokens", "at_ms", "gateway_call_id", "merged_metadata",
                "gateway_cache_hit", "relay_of")


_BUSY = object()


class PullError(Exception):
    """A log pull failed; `code` is one of PULL_ERRORS (never gateway text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in PULL_ERRORS else "pull_invalid"


# --- HTTP (G24) ----------------------------------------------------------------------------------------------------

def _loopback_allowed() -> bool:
    return os.environ.get(gs.LOOPBACK_ENV, "") == "1"


def check_pull_url(url: Any) -> tuple:
    """`(scheme, host, port, target)` of a log-pull URL. The URL without its query must pass gateway_store.check_url
    (the gateway URL rules); the query (a page filter, a signed download's signature) is kept as given. Raises
    PullError(`pull_address_refused`)."""
    if not isinstance(url, str) or len(url) > 8192 or re.search(r"[\x00-\x20\x7f]", url or " "):
        raise PullError("pull_address_refused")
    try:
        p = urlsplit(url)
        port = p.port
        gs.check_url(urlunsplit((p.scheme, p.netloc, p.path, "", "")))
    except (ValueError, gs.GatewayStoreError):
        raise PullError("pull_address_refused") from None
    if p.fragment:
        raise PullError("pull_address_refused")
    port = port or (443 if p.scheme == "https" else 80)
    return p.scheme, p.hostname, port, (p.path or "/") + ("?" + p.query if p.query else "")


def _addresses(host: str, port: int, timeout: float) -> list:
    """Every address `host` resolves to, each checked (M6, gateway loopback switch); one refused address refuses."""
    from context_compiler import mcp_gateway as mg
    try:
        infos = mg._getaddrinfo(host, port, timeout)
    except mg.UpstreamUnavailable as e:
        raise PullError("pull_timeout" if e.code == "upstream_timeout" else "pull_unavailable") from None
    loopback, out = _loopback_allowed(), []
    for fam, _, _, _, sa in infos:
        if fam not in (socket.AF_INET, socket.AF_INET6):
            continue
        if not gs.address_allowed(sa[0], loopback):
            raise PullError("pull_address_refused")
        out.append((fam, sa))
    if not out:
        raise PullError("pull_unavailable")
    return out


def fetch(method: str, url: str, headers: Optional[dict] = None, body: Optional[bytes] = None, *,
          connect_timeout: float = CONNECT_TIMEOUT_S, read_timeout: float = READ_TIMEOUT_S,
          max_bytes: int = MAX_BODY_BYTES) -> bytes:
    """One log-pull request: the URL and every resolved address checked, connected to the checked address, no
    redirect followed, bounded time and size. `read_timeout` is one deadline for the whole exchange after the
    connect (sending, the status line and headers, the body): every socket read waits at most the time left, and a
    watchdog shuts the socket at the deadline, so a server trickling bytes cannot hold the pull (or the runner's lock)
    open. Returns the 2xx body; raises PullError (fixed code) otherwise. The body is never logged."""
    from context_compiler import mcp_gateway as mg
    scheme, host, port, target = check_pull_url(url)
    addrs = _addresses(host, port, connect_timeout)
    cls = mg._TlsConn if scheme == "https" else mg._Conn
    conn = cls(host, port, addrs, connect_timeout)
    expired = threading.Event()
    watchdog: Optional[threading.Timer] = None
    try:
        try:
            conn.connect()
        except mg.UpstreamUnavailable:
            raise PullError("pull_unavailable") from None
        deadline = time.monotonic() + read_timeout
        sock = conn.sock

        def expire() -> None:
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        watchdog = threading.Timer(read_timeout, expire)
        watchdog.daemon = True
        watchdog.start()

        def left() -> float:
            rest = deadline - time.monotonic()
            if rest <= 0 or expired.is_set():
                raise PullError("pull_timeout")
            return max(0.1, rest)
        sock.settimeout(left())
        hdrs = {"Accept": "application/json", "Accept-Encoding": "identity", **(headers or {})}
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        conn.request(method, target, body=body, headers=hdrs)
        sock.settimeout(left())
        resp = conn.getresponse()
        left()
        if 300 <= resp.status < 400:
            raise PullError("pull_redirect")
        if resp.status >= 500:
            raise PullError("pull_server_error")
        if resp.status >= 400 or resp.status < 200:
            raise PullError("pull_rejected")
        length = resp.getheader("Content-Length")
        if length and length.isdigit() and int(length) > max_bytes:
            raise PullError("pull_too_large")
        chunks, size = [], 0
        while True:
            sock.settimeout(left())
            chunk = resp.read1(min(64 * 1024, max_bytes + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise PullError("pull_too_large")
            chunks.append(chunk)
        left()
        return b"".join(chunks)
    except PullError:
        raise
    except (socket.timeout, TimeoutError):
        raise PullError("pull_timeout") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise PullError("pull_timeout" if expired.is_set() else "pull_unavailable") from None
    finally:
        if watchdog is not None:
            watchdog.cancel()
        conn.close()


def _json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PullError("pull_invalid") from None


def _parse(kind: str, text: str, cc_keys: Optional[list] = None) -> dict:
    """The core's parse of one page; its refusals as fixed codes (`too_many_rows`, over the core's row limit, is
    `pull_too_many_rows`: a Portkey window splits on it, a LiteLLM page, already one page, settles the window)."""
    page = gateway_core.parse_logs(kind, text, cc_keys)
    if page.get("error"):
        raise PullError({"page_too_large": "pull_too_large", "too_many_rows": "pull_too_many_rows"}
                        .get(page["error"], "pull_invalid"))
    return page


def _in_window(rows: list, start: datetime, end: datetime, seen: dict) -> None:
    lo, hi = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    for r in rows:
        if lo <= r["at_ms"] < hi and r["gw_id"] not in seen:
            seen[r["gw_id"]] = r


# --- log clients (G17) ---------------------------------------------------------------------------------------------

class LiteLLMLogs:
    """`GET {admin_url}/spend/logs/v2` (master key as `Authorization: Bearer`), every page of the window.

    LiteLLM caps its row count at 10,000: past it the page says `total_is_capped: true` and `total_pages` comes from
    the capped total while later pages still hold rows. So `total_pages` ends the pull only when the count is not
    capped; a capped pull keeps paging until a page comes back empty (no rows and no rejects), bounded by MAX_PAGES
    (`pull_too_large`), the per-page size cap of `fetch` and one deadline for the whole pull (`deadline_s`,
    `pull_timeout`). Paging on (rather than splitting the window under 10k) keeps one request per 1,000 rows and
    needs no extra count queries; rows are de-duplicated by id, so a row seen on two pages counts once."""

    def __init__(self, admin_url: str, secret: str, fetcher: Callable = fetch, cc_keys: Optional[list] = None, *,
                 deadline_s: float = LITELLM_PULL_MAX_S, clock: Callable[[], float] = time.monotonic):
        self.base, self.secret, self.fetch = admin_url.rstrip("/"), secret, fetcher
        #: AQ's own gateway key values (managed mode): each row is marked `cc_key` against their hashes (in Rust)
        self.cc_keys = cc_keys
        self.deadline_s, self.clock = deadline_s, clock

    @staticmethod
    def _ts(t: datetime) -> str:
        return t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def pull(self, start: datetime, end: datetime) -> tuple:
        """`(rows, rejected)`: the parsed rows with a start time in `[start, end)` (second-granular filter, inclusive
        on the gateway side; the exact window is applied here) and the rejected-row counts."""
        rows: dict = {}
        rejected: dict = {}
        last = end - timedelta(seconds=1) if end - start >= timedelta(seconds=1) else start
        until = self.clock() + self.deadline_s
        for n in range(1, MAX_PAGES + 1):
            if self.clock() >= until:
                raise PullError("pull_timeout")
            url = (f"{self.base}/spend/logs/v2?start_date={quote(self._ts(start))}&end_date={quote(self._ts(last))}"
                   f"&page={n}&page_size={LITELLM_PAGE_SIZE}")
            page = _parse("litellm", self.fetch("GET", url, {"Authorization": "Bearer " + self.secret})
                          .decode("utf-8", "replace"), self.cc_keys)
            for k, v in (page.get("rejected") or {}).items():
                rejected[k] = rejected.get(k, 0) + int(v)
            _in_window(page.get("rows") or [], start, end, rows)
            if not page.get("rows") and not page.get("rejected"):
                return list(rows.values()), rejected  # an empty page: the end, capped count or not
            total = page.get("total_pages")
            if page.get("total_is_capped") is not True and (not isinstance(total, int) or n >= total):
                return list(rows.values()), rejected
        raise PullError("pull_too_large")


class PortkeyLogs:
    """Portkey Log Export (`x-portkey-api-key`): create, start, poll, download the signed URL (no credential sent
    there), JSONL; an export at the row cap is replaced by two half windows."""

    def __init__(self, admin_url: str, secret: str, fetcher: Callable = fetch, *, cap: int = PORTKEY_EXPORT_CAP,
                 poll_s: float = PORTKEY_POLL_S, poll_max_s: float = PORTKEY_POLL_MAX_S,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.base, self.secret, self.fetch = admin_url.rstrip("/"), secret, fetcher
        self.cap, self.poll_s, self.poll_max_s, self.clock, self.sleep = cap, poll_s, poll_max_s, clock, sleep
        self.exports = 0

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        return _json(self.fetch(method, self.base + path, {"x-portkey-api-key": self.secret}, data))

    @staticmethod
    def _iso(t: datetime) -> str:
        return t.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _export(self, start: datetime, end: datetime) -> Optional[str]:
        """The JSONL text of one window's export, or None when the window holds the cap or more (split it)."""
        last = end - timedelta(milliseconds=1)
        made = self._call("POST", "/logs/exports", {
            "filters": {"time_of_generation_min": self._iso(start), "time_of_generation_max": self._iso(last),
                        "page_size": self.cap},
            "requested_data": list(PORTKEY_FIELDS)})
        eid, total = (made.get("id"), made.get("total")) if isinstance(made, dict) else (None, None)
        if not isinstance(eid, str) or not _EXPORT_ID.fullmatch(eid) or not isinstance(total, int) or total < 0:
            raise PullError("pull_invalid")
        if total >= self.cap:
            return None
        self.exports += 1
        self._call("POST", f"/logs/exports/{eid}/start", {})
        until = self.clock() + self.poll_max_s
        while True:
            st = self._call("GET", f"/logs/exports/{eid}")
            status = st.get("status") if isinstance(st, dict) else None
            if status == "success":
                break
            if status in ("failed", "stopped"):
                raise PullError("export_failed")
            if status not in ("draft", "in_progress"):
                raise PullError("pull_invalid")
            if self.clock() >= until:
                raise PullError("export_timeout")
            self.sleep(self.poll_s)
        dl = self._call("GET", f"/logs/exports/{eid}/download")
        signed = dl.get("signed_url") if isinstance(dl, dict) else None
        if not isinstance(signed, str):
            raise PullError("pull_invalid")
        return self.fetch("GET", signed, {}).decode("utf-8", "replace")

    def pull(self, start: datetime, end: datetime) -> tuple:
        rows: dict = {}
        rejected: dict = {}
        todo = [(start, end)]
        while todo:
            a, b = todo.pop()
            text = self._export(a, b)
            page = None
            if text is not None:
                try:
                    page = _parse("portkey", text)
                except PullError as e:
                    if e.code != "pull_too_many_rows":
                        raise
            if page is None:  # at the export cap, or over the core's row limit: two half windows
                if (b - a).total_seconds() < 2 * MIN_SPLIT_S:
                    raise PullError("export_too_large")
                mid = a + timedelta(seconds=int((b - a).total_seconds() // 2))
                todo += [(mid, b), (a, mid)]
                continue
            for k, v in (page.get("rejected") or {}).items():
                rejected[k] = rejected.get(k, 0) + int(v)
            _in_window(page.get("rows") or [], a, b, rows)
        return list(rows.values()), rejected


def cc_keys_of(gateway: dict, workspace_keys: list) -> Optional[list]:
    """AQ's own gateway keys (G4 managed mode: the default and per-workspace key refs, resolved) for marking log rows
    `cc_key`, so traffic that never went through AQ is told apart (`outside_cc`). None — no marking — unless the
    gateway is LiteLLM (Portkey's export names no key), outbound, managed and not inbound (the gateway's inbound calls
    to AQ are made with its clients' keys, so a foreign key there does not mean "not AQ"), or when no key resolves."""
    if (gateway.get("kind") != "litellm" or not gateway.get("outbound") or gateway.get("inbound")
            or gateway.get("outbound_credentials", "managed") != "managed"):
        return None
    refs = [gateway.get("default_key_ref")] + [k.get("key_ref") for k in workspace_keys or ()]
    keys = sorted({v for v in (gs.resolve_secret(r) for r in refs if r) if v})
    return keys or None


def client_for(gateway: dict, fetcher: Callable = fetch, *, cc_keys: Optional[list] = None, **kw: Any) -> Any:
    """The log client of a gateway row; raises PullError for a missing / unreadable credential or a refused URL."""
    ref = gateway.get("log_credential_ref")
    if not ref:
        raise PullError("pull_credential_missing")
    secret = gs.resolve_secret(ref)
    if not secret:
        raise PullError("pull_credential_unavailable")
    admin = gateway.get("admin_url") or (gs.PORTKEY_ADMIN_URL if gateway.get("kind") == "portkey"
                                         else gateway.get("base_url"))
    check_pull_url(admin)
    if gateway.get("kind") == "portkey":
        return PortkeyLogs(admin, secret, fetcher, **kw)
    return LiteLLMLogs(admin, secret, fetcher, cc_keys, **kw)


# --- the job -------------------------------------------------------------------------------------------------------

def _prices() -> dict:
    from context_compiler import spend
    return json.loads(spend.prices_json())


def _cc(rows: list) -> list:
    return [{k: r[k] for k in _CC_ROW_KEYS} for r in rows]


def _gw(rows: list) -> list:
    return [{k: r.get(k) for k in _GW_ROW_KEYS} for r in rows]


def _report(cc_rows: list, gw_rows: list, prices: dict, pull_error: Optional[str] = None,
            inbound: bool = False) -> dict:
    """The core's report. `inbound`: the rows are the inbound direction's, where an unmatched gateway cache hit was
    answered by the gateway and never reached AQ (left out of the gateway-side share, counted apart)."""
    params: dict = {"pairs": True}
    if pull_error:
        params = {"pull_error": pull_error}
    if inbound:
        params["inbound"] = True
    out = gateway_core.reconcile(_cc(cc_rows), _gw(gw_rows), prices, params)
    if out.get("verdict") not in gs.VERDICTS or "totals" not in out:
        return {"verdict": "unknown", "error": out.get("error") or "core_unavailable", "totals": {},
                "classes": {}, "discrepancies": [], "pairs": []}
    return out


def _directions(g: dict, cc_rows: list) -> list:
    on = [d for d in gs.DIRECTIONS if g.get(d)]
    return on + [d for d in gs.DIRECTIONS if d not in on and any(r["direction"] == d for r in cc_rows)]


def _trim(discrepancies: list) -> list:
    out = list(discrepancies or [])
    while out and len(json.dumps(out).encode()) > gs.DISCREPANCIES_MAX_BYTES:
        out = out[: len(out) // 2]
    return out


class Reconciler:
    """The job. `run_gateway` reconciles one gateway now (the on-demand path); `tick` is one scheduled pass over
    every due gateway under the install's advisory lock. `fetcher`, `clock` and client options are injectable for
    tests."""

    def __init__(self, pool: Any, *, fetcher: Callable = fetch, clock: Callable[[], float] = time.time,
                 client_options: Optional[dict] = None, tick_s: float = TICK_S):
        self.pool, self.fetcher, self.clock = pool, fetcher, clock
        self.client_options = dict(client_options or {})
        self.tick_s = tick_s
        self.last_tick: Optional[float] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = threading.Event()

    # -- windows --
    def _window(self, conn: Any, g: dict, now: float, force: bool) -> Optional[tuple]:
        """`(pull_start, start, end)`, or None (not due, or no direction to reconcile). The window `[start, end)` is
        `[last settled end, now - 10 min)` (first run: the last 24 h), at most MAX_WINDOW_S long (a long outage is
        caught up over several passes). The pull starts earlier, at the previous settled window's start: rows the
        gateway logged late into that window are stored and matched by the re-examination (G18), without changing
        the earlier window's verdict. So a row logged up to SETTLE_S + INTERVAL_S (25 min) late is still caught."""
        dirs = [d for d in gs.DIRECTIONS if g.get(d)]
        if not dirs:
            return None
        end = datetime.fromtimestamp(int(now) - SETTLE_S, timezone.utc)
        settled = [gs.last_window(conn, g["gateway_id"], d, settled_only=True) for d in dirs]
        tried = [gs.last_window_end(conn, g["gateway_id"], d) for d in dirs]
        latest = max((t for t in tried if t is not None), default=None)
        if not force and latest is not None and (end - latest).total_seconds() < INTERVAL_S:
            return None
        if all(w is not None for w in settled):
            start, pull_start = min(w[1] for w in settled), min(w[0] for w in settled)
        else:
            start = pull_start = end - timedelta(seconds=FIRST_RUN_S)
        end = min(end, start + timedelta(seconds=MAX_WINDOW_S))
        return (pull_start, start, end) if end > start else None

    # -- one gateway --
    def run_gateway(self, gateway_id: str, *, force: bool = True, now: Optional[float] = None) -> list:
        """Reconcile one gateway (due or `force`d). Returns the stored runs `[{direction, run_id, verdict, error}]`
        (empty when not due or unknown). Raises nothing for a pull failure (that is the `unknown` verdict)."""
        now = self.clock() if now is None else float(now)
        with self.pool.connection() as conn:
            g = gs.get_gateway(conn, gateway_id)
            win = self._window(conn, g, now, force) if g else None
            wkeys = gs.list_workspace_keys(conn, gateway_id) if g else []
            conn.rollback()
        if not g or not win:
            return []
        pull_start, start, end = win
        rows, rejected, error = [], {}, None
        try:
            if not gateway_core.core_supports_gateway():
                raise PullError("core_unavailable")
            rows, rejected = client_for(g, self.fetcher, cc_keys=cc_keys_of(g, wkeys),
                                        **(self.client_options.get(g["kind"]) or {})).pull(pull_start, end)
        except PullError as e:
            error = e.code
        except Exception as e:  # noqa: BLE001 - never a gateway text in a log or a row
            logger.warning("gateway %s: log pull failed: %s", gateway_id, type(e).__name__)
            error = "pull_unavailable"
        if error:
            logger.info("gateway %s: log pull %s", gateway_id, error)
        prices = _prices()
        out = []
        with self.pool.connection() as conn:
            try:
                cc_rows = gs.read_cc_rows(conn, gateway_id, start, end)
                lo = int(start.timestamp() * 1000)
                overlap = [r for r in rows if r["at_ms"] < lo]   # the previous window, pulled again
                window_rows = [r for r in rows if r["at_ms"] >= lo]
                late = 0
                if error is None:
                    known = gs.known_cost_rows(conn, gateway_id, [r["gw_id"] for r in overlap])
                    late = len([r for r in overlap if r["gw_id"] not in known])
                    gs.upsert_gateway_costs(conn, gateway_id, rows)
                for d, report in self._split(g, cc_rows, window_rows, prices, error).items():
                    if error is None:
                        gs.set_cost_matches(conn, gateway_id, [
                            {"gw_id": p["gw_id"], "matched_request_id": p["cc_request_id"], "class": p.get("class")}
                            for p in report.get("pairs") or []] + [
                            {"gw_id": i, "matched_request_id": None, "class": "outside_cc"}
                            for i in report.get("outside_cc_ids") or []])
                    totals = {**(report.get("totals") or {}),
                              **{k: report.get(k) for k in ("matched", "matched_by", "unmatched_cc", "unmatched_gw",
                                                             "relays_excluded", "unpriced_models")},
                              "outside_cc": int(report.get("outside_cc") or 0),
                              "inbound_cache_hits": int(report.get("inbound_cache_hits") or 0),
                              "rejected": rejected if d == self._primary(g) else {},
                              "late_rows": late if d == self._primary(g) else 0}
                    verdict = report["verdict"]
                    run_id = gs.record_reconciliation(conn, gateway_id, d, start, end, totals,
                                                      report.get("classes") or {}, _trim(report.get("discrepancies")),
                                                      verdict, report.get("error") if verdict == "unknown" else None)
                    out.append({"direction": d, "run_id": run_id, "verdict": verdict,
                                "error": report.get("error") if verdict == "unknown" else None})
                if error is None:
                    matched_late = self._reexamine(conn, gateway_id, end, prices)
                    for o in out:
                        o["late_matched"] = matched_late
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return out

    @staticmethod
    def _primary(g: dict) -> str:
        return "outbound" if g.get("outbound") or not g.get("inbound") else "inbound"

    def _split(self, g: dict, cc_rows: list, gw_rows: list, prices: dict, error: Optional[str]) -> dict:
        """One report per direction. Gateway rows go to the direction of the AQ request they match (one combined
        pass); unmatched gateway rows go to the primary direction (outbound when registered, else inbound), except an
        unmatched cache hit on a gateway registered inbound, which goes to inbound: an outbound cache hit is a reply
        AQ received and recorded (so it matches), an inbound one never reached AQ."""
        dirs = _directions(g, cc_rows)
        if error is not None:
            return {d: _report([r for r in cc_rows if r["direction"] == d], [], prices, error) for d in dirs}
        if len(dirs) == 1:
            return {dirs[0]: _report(cc_rows, gw_rows, prices, inbound=dirs[0] == "inbound")}
        combined = _report(cc_rows, gw_rows, prices)
        direction_of = {r["request_id"]: r["direction"] for r in cc_rows}
        owner = {p["gw_id"]: direction_of.get(p["cc_request_id"]) for p in combined.get("pairs") or []}
        primary = self._primary(g)
        out = {}
        for d in dirs:
            gw_d = [r for r in gw_rows
                    if owner.get(r["gw_id"], "inbound" if r.get("cache_hit") and g.get("inbound") else primary) == d]
            out[d] = _report([r for r in cc_rows if r["direction"] == d], gw_d, prices, inbound=d == "inbound")
        return out

    def _reexamine(self, conn: Any, gateway_id: str, end: datetime, prices: dict) -> int:
        """Match AQ requests and gateway rows of the last 24 h that are still unmatched (late logs, window edges);
        stores the new matches on the gateway rows. Returns how many."""
        since = end - timedelta(seconds=REEXAMINE_S)
        cc_rows = gs.read_cc_rows(conn, gateway_id, since, end, unmatched_only=True)
        gw_rows = gs.read_gateway_costs(conn, gateway_id, since - timedelta(seconds=60), end + timedelta(seconds=60),
                                        unmatched_only=True)
        if not cc_rows or not gw_rows:
            return 0
        report = _report(cc_rows, gw_rows, prices)
        pairs = report.get("pairs") or []
        gs.set_cost_matches(conn, gateway_id, [{"gw_id": p["gw_id"], "matched_request_id": p["cc_request_id"],
                                                "class": p.get("class")} for p in pairs])
        return len(pairs)

    # -- under the install's lock --
    def _locked(self, work: Callable[[Any], Any]) -> Any:
        """`work(conn)` while this session holds the install's advisory lock; `_BUSY` when another runner holds it."""
        with self.pool.connection() as conn:
            got = conn.execute(TRY_LOCK_SQL, (LOCK_KEY,)).fetchone()[0]
            conn.commit()
            if not got:
                return _BUSY
            try:
                return work(conn)
            finally:
                conn.rollback()
                conn.execute(UNLOCK_SQL, (LOCK_KEY,))
                conn.commit()

    def run_now(self, gateway_id: str) -> Optional[list]:
        """The on-demand run (`POST …/reconcile`, G18): one gateway now, under the install's lock. None when another
        run holds the lock (try again later); raises on a database failure."""
        out = self._locked(lambda conn: self.run_gateway(gateway_id, force=True))
        return None if out is _BUSY else out

    def tick(self, now: Optional[float] = None) -> Optional[dict]:
        """One pass: under the install's advisory lock, every due gateway (registered outbound or inbound) in turn.
        Returns `{gateway_id: runs}`, or None when another runner holds the lock. Never raises."""
        now = self.clock() if now is None else float(now)
        self.last_tick = now

        def work(conn: Any) -> dict:
            ids = [g["gateway_id"] for g in gs.list_gateways(conn) if g.get("outbound") or g.get("inbound")]
            conn.commit()
            done: dict = {}
            for gid in ids:
                if self._stopping.is_set():
                    break
                try:
                    done[gid] = self.run_gateway(gid, force=False, now=now)
                except Exception as e:  # noqa: BLE001 - one gateway never stops the pass; type only
                    logger.warning("gateway %s: reconciliation failed: %s", gid, type(e).__name__)
            return done
        try:
            out = self._locked(work)
            return None if out is _BUSY else out
        except Exception as e:  # noqa: BLE001 - driver text can carry the DSN
            logger.warning("gateway reconciliation: tick failed: %s", type(e).__name__)
            return {}

    async def run(self) -> None:
        from starlette.concurrency import run_in_threadpool
        await asyncio.sleep(random.uniform(0, min(self.tick_s, 30.0)))
        while not self._stopping.is_set():
            try:
                await run_in_threadpool(self.tick)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("gateway reconciliation: a tick failed: %s", type(e).__name__)
            await asyncio.sleep(self.tick_s)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stopping.clear()
        self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
