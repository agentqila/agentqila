"""The Connect page's backend (plan 2026-11-05-operate-and-connect, slice OC3): the snippet catalogue, the proxy URL an
operator should hand to clients, the content-free "recent clients" ring the proxy keeps, and the optional one-request
test.

- `load_catalogue()` / `fill()`: the snippets are DATA (`connect_catalogue.json`), one source for the dashboard, the docs
  and the CI tests. Placeholders `{{PROXY_URL}}`, `{{DASHBOARD_URL}}` and `{{WORKSPACE_TOKEN}}` are filled here and in
  dashboard/src/ds/connect.js with the same rule. A token is never filled in: it is always the literal placeholder.
- `proxy_url_info()`: the address agents should use. Known only from `CC_PROXY_URL` (the proxy's address as this install
  was told it). In local mode, when it is unset, the loopback default is offered and labelled as a default; in shared mode
  it is never guessed (`url: None`, guidance to set CC_PROXY_URL). The page lets the operator edit it.
- `SeenRing`: the proxy records, per request it served, time, route shape, model name, client name (User-Agent, cut),
  status, workspace and the public token id. No body, header value other than the client name, key or content. Bounded
  (200 entries) and per replica; the proxy reports it in /__cc_status `recent_clients`.
- `last_seen()`: the dashboard's answer to "did a request from my agent arrive since T?" for one workspace.
- `send_test()`: ONE tiny request (max_tokens 1) through the proxy with a token the operator typed for this call; the
  token is never stored, logged or audited. The transport is injectable so tests never reach a provider.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

CATALOGUE_PATH = Path(__file__).with_name("connect_catalogue.json")
PLACEHOLDER = re.compile(r"\{\{([A-Z_]+)\}\}")
SEEN_MAX = 200
LOCAL_PROXY_DEFAULT = "http://" + ".".join(["127", "0", "0", "1"]) + ":8760"
TEST_MARK = "context-compiler-connect-test"  # the User-Agent of the optional test request

_cache: dict = {}


def load_catalogue() -> dict:
    """The catalogue (cached; a copy is not made, callers must not mutate it)."""
    if "cat" not in _cache:
        _cache["cat"] = json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))
    return _cache["cat"]


def fill(template: str, values: Mapping[str, str]) -> str:
    """Replace every {{NAME}} with values[NAME]; an unknown name stays as written. WORKSPACE_TOKEN is not special here
    (callers pass the catalogue's literal placeholder), so a real token can only get in if a caller puts it there."""
    return PLACEHOLDER.sub(lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), template)


def placeholder_values(proxy_url: Optional[str] = None, dashboard_url: Optional[str] = None) -> dict:
    cat = load_catalogue()["placeholders"]
    out = dict(cat)
    if proxy_url:
        out["PROXY_URL"] = proxy_url.rstrip("/")
    if dashboard_url:
        out["DASHBOARD_URL"] = dashboard_url.rstrip("/")
    return out


def snippets() -> list:
    return list(load_catalogue()["snippets"])


# -- the proxy address ------------------------------------------------------------------------------------------------

def _clean_url(raw: Any) -> Optional[str]:
    raw = str(raw or "").strip().rstrip("/")
    if not raw:
        return None
    p = urllib.parse.urlsplit(raw)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment:
        return None
    return raw


def proxy_url_info(env: Mapping[str, str], mode: str) -> dict:
    """`{url, source, editable, guidance}`: source is `CC_PROXY_URL` (set by the operator), `default` (local mode, the
    loopback default, offered as a starting point) or `unknown` (shared mode with nothing set: url None)."""
    url = _clean_url(env.get("CC_PROXY_URL"))
    if url:
        return {"url": url, "source": "CC_PROXY_URL", "editable": True,
                "guidance": "From CC_PROXY_URL. Edit it here if agents reach the proxy by another address."}
    if str(env.get("CC_PROXY_URL") or "").strip():
        return {"url": None, "source": "unknown", "editable": True,
                "guidance": "CC_PROXY_URL is set but is not a valid http(s) address; set it to the address agents use, "
                            "for example https://cc.example.com:8760."}
    if mode != "shared":
        return {"url": LOCAL_PROXY_DEFAULT, "source": "default", "editable": True,
                "guidance": "The local default. Agents on this machine can use it; for another machine set CC_PROXY_URL."}
    return {"url": None, "source": "unknown", "editable": True,
            "guidance": "This install does not know the address agents use for the proxy. Set CC_PROXY_URL on the "
                        "dashboard (for example https://cc.example.com:8760), or type it here."}


# -- recent clients (the proxy's ring) --------------------------------------------------------------------------------

_ID_SEGMENT = re.compile(r"^[A-Za-z0-9_.:-]{24,}$")
_SAFE = re.compile(r"[^\x20-\x7e]")


def route_shape(path: Any) -> str:
    """The path without its query, a long identifier segment replaced by `:id`, at most 80 characters."""
    p = urllib.parse.urlsplit(str(path or "")).path or "/"
    parts = [":id" if _ID_SEGMENT.match(s) else s for s in p.split("/")]
    return "/".join(parts)[:80]


def client_name(user_agent: Any) -> str:
    """The User-Agent, printable ASCII only, cut at 60 characters (a client name and version, e.g. `Anthropic/Python
    0.86.0`); empty when absent."""
    return _SAFE.sub("", str(user_agent or "")).strip()[:60]


class SeenRing:
    """A bounded, thread-safe ring of the most recent requests, content-free."""

    def __init__(self, maxlen: int = SEEN_MAX):
        self._d: deque = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._seq = 0

    def note(self, *, path: Any, status: Any, user_agent: Any = "", model: Any = "", workspace: Any = "",
             token_id: Any = "", now: Optional[float] = None) -> None:
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = 0
        entry = {"ts": round(float(now if now is not None else time.time()), 3), "route": route_shape(path),
                 "status": code, "client": client_name(user_agent), "model": _SAFE.sub("", str(model or ""))[:64],
                 "workspace": str(workspace or "")[:64], "token_id": str(token_id or "")[:40]}
        with self._lock:
            self._seq += 1
            entry["seq"] = self._seq
            self._d.append(entry)

    def snapshot(self, limit: int = SEEN_MAX) -> list:
        with self._lock:
            return list(self._d)[-limit:]


def last_seen(entries: Any, workspace: str, since: float = 0.0, mode: str = "local", reachable: bool = True) -> dict:
    """The dashboard's answer: the newest entry of `workspace` (newer than `since` for `seen`), and a count of the
    workspace's entries in the ring. Local mode has one workspace (ws_default) and also counts requests the proxy could
    not attribute. A ring entry holds no content, so the answer is safe to show to any member."""
    rows = [e for e in (entries or []) if isinstance(e, dict)]
    if mode != "shared":
        mine = rows
    else:
        mine = [e for e in rows if e.get("workspace") == workspace]
    mine.sort(key=lambda e: float(e.get("ts") or 0))
    latest = mine[-1] if mine else None
    fresh = [e for e in mine if float(e.get("ts") or 0) > since]
    out = {"reachable": bool(reachable), "since": since, "seen": bool(fresh), "count": len(mine),
           "latest": _public(latest) if latest else None, "first_after": _public(fresh[0]) if fresh else None,
           "server_time": round(time.time(), 3)}
    return out


def _public(e: dict) -> dict:
    return {k: e.get(k) for k in ("ts", "route", "status", "client", "model", "token_id")}


# -- the optional one-request test ------------------------------------------------------------------------------------

FAMILIES = {
    "anthropic": ("/v1/messages", "claude-haiku-4-5"),
    "openai": ("/v1/chat/completions", "gpt-4o-mini"),
}

Transport = Callable[[str, dict, bytes, float], tuple]  # (url, headers, body, timeout) -> (status, reply bytes)


def _http_post(url: str, headers: dict, body: bytes, timeout: float) -> tuple:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the operator's own proxy URL
            return r.status, r.read(65536)
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536)


def _reply_code(raw: bytes) -> str:
    """A fixed error code from an error reply (`{"error": "code"}` or `{"error": {"type": ...}}`), else ''. Never the
    message text, which could echo input."""
    try:
        d = json.loads(raw)
    except ValueError:
        return ""
    e = d.get("error") if isinstance(d, dict) else None
    if isinstance(e, str):
        return re.sub(r"[^a-z0-9_]", "", e.lower())[:48]
    if isinstance(e, dict):
        return re.sub(r"[^a-z0-9_]", "", str(e.get("type") or e.get("code") or "").lower())[:48]
    return ""


def send_test(proxy_url: str, token: str, family: str = "anthropic", model: Optional[str] = None,
              transport: Optional[Transport] = None, timeout: float = 20.0) -> dict:
    """One request of 1 output token through the proxy. `token` is the operator's own workspace token (or empty in
    local mode); it is sent as X-CC-Token and appears nowhere in the result. Returns {ok, status, code, ms, family,
    route}; a transport failure is {ok: False, status: 0, code: 'unreachable'}."""
    if family not in FAMILIES:
        raise ValueError("unknown_family")
    route, default_model = FAMILIES[family]
    base = _clean_url(proxy_url)
    if base is None:
        raise ValueError("invalid_proxy_url")
    body = json.dumps({"model": model or default_model, "max_tokens": 1,
                       "messages": [{"role": "user", "content": "ping"}]}).encode()
    headers = {"content-type": "application/json", "user-agent": TEST_MARK, "anthropic-version": "2023-06-01"}
    if token:
        headers["X-CC-Token"] = token
    t0 = time.monotonic()
    try:
        status, raw = (transport or _http_post)(base + route, headers, body, timeout)
    except Exception:  # noqa: BLE001 - never the driver's text (it can carry the URL)
        return {"ok": False, "status": 0, "code": "unreachable", "ms": int((time.monotonic() - t0) * 1000),
                "family": family, "route": route}
    return {"ok": 200 <= status < 300, "status": int(status), "code": "" if 200 <= status < 300 else _reply_code(raw),
            "ms": int((time.monotonic() - t0) * 1000), "family": family, "route": route}


# -- the page's one payload -------------------------------------------------------------------------------------------

def status_strip(proxy: Optional[Mapping[str, Any]], mode: str, placement: Optional[str],
                 placement_known: bool) -> dict:
    """What the status strip shows: proxy reachable, mode, the workspace's embedded placement (shared mode)."""
    p = proxy if isinstance(proxy, Mapping) else {}
    return {"proxy_reachable": bool(p.get("reachable")), "mode": mode,
            "placement": placement if mode == "shared" else None,
            "placement_known": bool(placement_known) if mode == "shared" else None,
            "proxy_version": (p.get("version") or {}).get("application") if isinstance(p.get("version"), Mapping) else None}


def page_payload(env: Mapping[str, str], mode: str, proxy: Optional[Mapping[str, Any]], placement: Optional[str],
                 placement_known: bool, dashboard_url: Optional[str], workspace: str) -> dict:
    cat = load_catalogue()
    return {"workspace": workspace, "mode": mode, "proxy_url": proxy_url_info(env, mode),
            "dashboard_url": dashboard_url,
            "status": status_strip(proxy, mode, placement, placement_known),
            "catalogue": {"version": cat["version"], "placeholders": cat["placeholders"], "paths": cat["paths"],
                          "snippets": cat["snippets"], "not_covered": cat["not_covered"],
                          "tested_with": cat["tested_with"]}}
