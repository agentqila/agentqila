"""The fake-provider scenario harness for the framework middleware tests (C3 R5, FM29; plan 2026-10-24 Task 3). The
Node counterpart is sdk/nodejs/test/fw-harness.js; both read the scenario scripts in tests/data/fw_scenarios.json.

One `World` is one fake control plane, one embedded runtime and one scripted provider:

    from fw_harness import World, SCENARIOS

    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:                              # control plane + runtime (an app service principal) + provider
        client = w.anthropic(require_acting=True)     # a real anthropic client over httpx.MockTransport, rt.wrap'd
        # ... hand `client` (or w.http_client(), w.openai(), w.transport()) to the framework under test, with
        #     w.tool_impl(key) as each tool's body, and run sc["prompt"] under w.binding(sc) ...
        assert w.check(sc, executed=w.executed, error=err) == []    # the scenario's expectations, every one

The world:
  - tools (bundle verdicts for every principal): `search_docs` granted (exact grant), `delete_repo` withheld
    (`no_grant`), `mcp__files__read` granted by its server `files` (a server grant);
  - `w.person`: a person's `ccwt_` token (principal `ana`; chain [ana, fin]); `w.app_sp`: the application's service
    principal credentials (`client_id` `app`, principal `fin`), which the runtime uses unless `credential="token"`
    (then `w.app_token`, a plain `ccwt_` token for `fin`);
  - CC_VAULT_KEY and the golden moderation lexicon (CC_MODERATION_LEXICON) are the R3 goldens' while the runtime is
    built, so conversation ids are stable and `cc-golden-floor-marker` is blocked by moderation.

The provider (`w.provider`, a `ScriptedProvider`) answers each request with the next scripted reply (`push` adds more;
when the script runs out it answers `{"text": "Done."}` and counts it in `extra`), rendered for the request's family
(the path: `/v1/messages` Anthropic, `.../chat/completions` OpenAI) and shape (the body's `stream` flag: JSON or SSE). It
records every request (`ProviderRequest`) and matches it to the runtime call that admitted it: `w.ungoverned()` lists the
provider requests no `begin` admitted (G1 counts these, and must find none).

Faults and changes: `w.apply_setup(sc)` (the scenario's `setup`: budget exhausted, control plane down with expired
bundles, placement off), `w.revoke(*keys)` (the grants go and the epoch moves; the runtime has refetched when it
returns), `w.bump_epoch()`.

Observations: `w.records(kind=..., direction=...)` (every record the runtime produced, uploaded or not, with its
group), `w.execute_records()`, `w.decisions()`, `w.flush()`, `w.uploaded()` (the batches the control plane accepted),
`w.sent_bytes()` (every byte sent to the control plane: bodies, decompressed, and headers) and `w.marker_hits()`.

`run_reference(w, sc, family)` plays a scenario through a minimal agent loop on a plain wrapped SDK client and the
shared glue (`embedded_frameworks`): the baseline every framework is compared with (G2, G6), and the proof that the
scripts and their expectations agree with the runtime."""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

try:    # optional: CI's minimal pip line has neither SDK; importing this module must never fail (tests skip instead)
    import anthropic
    import openai
    SDKS_MISSING = ""
except ImportError as _e:    # pragma: no cover - exercised by the blocked-import collection check
    anthropic = openai = None    # type: ignore[assignment]
    SDKS_MISSING = f"the provider SDKs (anthropic, openai) are not installed: {_e}"


def require_sdks() -> None:
    """Skip the calling test (never silently pass) when anthropic/openai are not installed."""
    if SDKS_MISSING:
        pytest.skip(SDKS_MISSING)


from fake_control_plane import FakeControlPlane

from context_compiler import embedded_clients
from context_compiler import embedded_frameworks as fw
from context_compiler.embedded import Refused, Runtime

ROOT = Path(__file__).resolve().parents[2]
GOLDENS = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD_FILE = json.loads((GOLDENS / "world.json").read_text(encoding="utf-8"))
VAULT_KEY = WORLD_FILE["config"]["vault_key"]
LEXICON = str(GOLDENS / WORLD_FILE["config"]["lexicon"])
DATA = json.loads((Path(__file__).resolve().parent / "data" / "fw_scenarios.json").read_text(encoding="utf-8"))
#: name -> scenario (the dicts of fw_scenarios.json)
SCENARIOS: dict = {s["name"]: s for s in DATA["scenarios"]}
TOOLS: dict = DATA["tools"]
MARKERS: dict = DATA["markers"]
#: The httpx flavour (httpx or httpx2) the installed provider SDKs take as `http_client=`.
HX = None if SDKS_MISSING else embedded_clients.http_module(anthropic.Anthropic(api_key="x")._client)

WORKSPACE = "ws_fin"
ANTH_URL = "https://api.anthropic.test"
OPENAI_URL = "https://api.openai.test/v1"
ANTH_MODEL = "claude-haiku-4-5"
OPENAI_MODEL = "gpt-4o"
SP_ID, SP_SECRET = "app", "app-secret-value"
DEFAULT_REPLY = {"text": "Done."}


def tool_digest(workspace: str, name: str) -> str:
    """The bundle's key for a tool or server name (cc-embed `tool_digest`)."""
    return hashlib.sha256(b"cc-embed/tool/v1\0" + workspace.encode() + b"\0" + name.encode()).hexdigest()[:32]


def bundle_tools(withheld: tuple = ()) -> dict:
    """The bundle `tools` section of the world: `search_docs` granted, `delete_repo` withheld, server `files` granted;
    every key in `withheld` (a revoke) withheld `no_grant` instead."""
    no = {"reason": "no_grant", "chain_failed": 0}
    exact = {tool_digest(WORKSPACE, "search_docs"): {"allowed": True, "reason": "grant"},
             tool_digest(WORKSPACE, "delete_repo"): dict(no)}
    servers = {tool_digest(WORKSPACE, "files"): {"allowed": True, "reason": "grant"}}
    for key in withheld:
        if key.startswith("mcp__"):
            server = key.split("__")[1]
            servers[tool_digest(WORKSPACE, server)] = dict(no)
        exact[tool_digest(WORKSPACE, key)] = dict(no)
    return {"in_force": True, "policy": "allow", "exact": exact, "servers": servers, "whole": {}}


def tool_specs(names: list, family: str) -> list:
    """The SDK `tools=` list for the scenario's tool keys, in `family`'s shape (the model sees the key)."""
    out = []
    for key in names:
        t = TOOLS[key]
        if family == "anthropic":
            out.append({"name": t["key"], "description": t["description"], "input_schema": t["parameters"]})
        else:
            out.append({"type": "function", "function": {"name": t["key"], "description": t["description"],
                                                         "parameters": t["parameters"]}})
    return out


# ---- reply rendering ----

def _usage(reply: dict) -> tuple:
    u = reply.get("usage") or {}
    return int(u.get("input", 40)), int(u.get("output", 12))


def anthropic_message(reply: dict, n: int, model: str = ANTH_MODEL) -> dict:
    """A scripted reply (`{text?, tool_calls?: [{id, name, args}], usage?}`) as an Anthropic messages reply."""
    content = []
    if reply.get("text"):
        content.append({"type": "text", "text": reply["text"]})
    for c in reply.get("tool_calls") or ():
        content.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c.get("args") or {}})
    i, o = _usage(reply)
    return {"id": f"msg_fw_{n:04d}", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": "tool_use" if reply.get("tool_calls") else "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": i, "output_tokens": o}}


def anthropic_frames(reply: dict, n: int, model: str = ANTH_MODEL) -> list:
    """The same reply as Anthropic SSE frames `[{event, data}]`."""
    msg = anthropic_message(reply, n, model)
    i, o = _usage(reply)
    start = {**msg, "content": [], "stop_reason": None, "usage": {"input_tokens": i, "output_tokens": 1}}
    frames = [{"event": "message_start", "data": {"type": "message_start", "message": start}}]
    for idx, block in enumerate(msg["content"]):
        if block["type"] == "text":
            first, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        else:
            first = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        frames += [{"event": "content_block_start", "data": {"type": "content_block_start", "index": idx,
                                                             "content_block": first}},
                   {"event": "content_block_delta", "data": {"type": "content_block_delta", "index": idx,
                                                             "delta": delta}},
                   {"event": "content_block_stop", "data": {"type": "content_block_stop", "index": idx}}]
    frames += [{"event": "message_delta", "data": {"type": "message_delta", "delta": {
                    "stop_reason": msg["stop_reason"], "stop_sequence": None}, "usage": {"output_tokens": o}}},
               {"event": "message_stop", "data": {"type": "message_stop"}}]
    return frames


def openai_completion(reply: dict, n: int, model: str = OPENAI_MODEL) -> dict:
    """A scripted reply as an OpenAI chat completion."""
    i, o = _usage(reply)
    message: dict = {"role": "assistant", "content": reply.get("text") or None}
    calls = reply.get("tool_calls") or ()
    if calls:
        message["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
            "name": c["name"], "arguments": json.dumps(c.get("args") or {})}} for c in calls]
    return {"id": f"chatcmpl-fw{n:04d}", "object": "chat.completion", "created": 1767225600, "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o}}


def openai_frames(reply: dict, n: int, include_usage: bool, model: str = OPENAI_MODEL) -> list:
    """The same reply as OpenAI SSE frames (`data` only; a usage chunk when asked; `[DONE]` last)."""
    i, o = _usage(reply)
    base = {"id": f"chatcmpl-fw{n:04d}", "object": "chat.completion.chunk", "created": 1767225600, "model": model}

    def chunk(delta: dict, finish: Optional[str] = None) -> dict:
        return {"data": {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}}

    frames = [chunk({"role": "assistant", "content": ""})]
    if reply.get("text"):
        frames.append(chunk({"content": reply["text"]}))
    calls = reply.get("tool_calls") or ()
    for j, c in enumerate(calls):
        frames.append(chunk({"tool_calls": [{"index": j, "id": c["id"], "type": "function",
                                             "function": {"name": c["name"], "arguments": ""}}]}))
        frames.append(chunk({"tool_calls": [{"index": j, "function": {"arguments": json.dumps(c.get("args") or {})}}]}))
    frames.append(chunk({}, "tool_calls" if calls else "stop"))
    if include_usage:
        frames.append({"data": {**base, "choices": [], "usage": {"prompt_tokens": i, "completion_tokens": o,
                                                                  "total_tokens": i + o}}})
    frames.append({"data": "[DONE]"})
    return frames


def sse(frames: list) -> bytes:
    """SSE bytes of `[{event?, data}]` (a str data is sent as is, anything else as JSON)."""
    out = []
    for f in frames:
        data = f["data"] if isinstance(f["data"], str) else json.dumps(f["data"])
        out.append((f"event: {f['event']}\n" if f.get("event") else "") + f"data: {data}\n\n")
    return "".join(out).encode()


# ---- the provider ----

@dataclass
class ProviderRequest:
    """One request that reached the provider: `family`, `path`, `headers` (lower-case), `body` (parsed), `raw` bytes,
    `stream` (asked for SSE), `request_id` (the runtime call that admitted these exact bytes; None: ungoverned) and
    `reply` (the scripted reply it got)."""
    family: str
    path: str
    headers: dict
    body: Any
    raw: bytes
    stream: bool
    request_id: Optional[str]
    reply: dict


class ScriptedProvider:
    """The provider: answers each request with the next scripted reply, rendered for its family and shape. `handler`
    is a `MockTransport` handler (sync; httpx's async transport accepts it too)."""

    def __init__(self, replies: Any = (), match: Optional[Callable[[bytes], Optional[str]]] = None):
        self.script: list = list(replies)
        self.requests: list = []
        self.extra = 0  # requests answered after the script ran out
        self.status = 200  # every answer's status (a 5xx / 4xx to test provider failures)
        self._match = match or (lambda raw: None)
        self._lock = threading.Lock()

    def push(self, *replies: dict) -> None:
        with self._lock:
            self.script.extend(replies)

    def handler(self, request: Any) -> Any:
        raw = request.read() if hasattr(request, "read") else bytes(request.content)
        path = request.url.path
        family = "anthropic" if path.endswith("/messages") else "openai" if path.endswith("/chat/completions") else "?"
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            body = None
        stream = isinstance(body, dict) and body.get("stream") is True
        with self._lock:
            if self.script:
                reply = self.script.pop(0)
            else:
                reply, self.extra = DEFAULT_REPLY, self.extra + 1
            n = len(self.requests) + 1
            self.requests.append(ProviderRequest(family, path, {k.lower(): v for k, v in request.headers.items()},
                                                 body, raw, stream, self._match(raw), reply))
        if self.status != 200:
            return HX.Response(self.status, json={"type": "error", "error": {"type": "api_error", "message": "x"}})
        if family == "anthropic":
            if stream:
                return HX.Response(200, headers={"content-type": "text/event-stream"},
                                   content=sse(anthropic_frames(reply, n)))
            return HX.Response(200, json=anthropic_message(reply, n))
        if family == "openai":
            if stream:
                usage = bool(((body or {}).get("stream_options") or {}).get("include_usage"))
                return HX.Response(200, headers={"content-type": "text/event-stream"},
                                   content=sse(openai_frames(reply, n, usage)))
            return HX.Response(200, json=openai_completion(reply, n))
        return HX.Response(404, json={"error": {"message": "not a provider path"}})

    def transport(self) -> Any:
        return HX.MockTransport(self.handler)


# ---- the control plane ----

class FwControlPlane(FakeControlPlane):
    """The fake control plane with a URL of its own (so its epoch poll is its own: polls are shared per URL and
    credential in a process) and a copy of every byte sent to it."""

    def __init__(self, **kw: Any):
        super().__init__(**kw)
        self.url = f"https://cc-{uuid.uuid4().hex[:12]}.example.test"
        self.sent: list = []  # (path, headers, body bytes decompressed)

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
        h = {str(k).lower(): str(v) for k, v in headers.items()}
        raw = body or b""
        if raw and h.get("content-encoding") == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        self.sent.append((url, h, bytes(raw)))
        return super().__call__(method, url, headers, body)


# ---- the world ----

@dataclass
class Outcome:
    """What one scenario run did: tools `executed` (keys whose body ran, in order), `refused` ([key, code] of tool
    checks that refused), `error` (the exception that ended the run, None if it finished), `text` (the final text)."""
    executed: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    error: Optional[BaseException] = None
    text: str = ""


class World:
    """One fake control plane, one embedded runtime and one scripted provider; a context manager (closes the runtime).

    `scenario`: its replies are the provider's script (else `replies`). `credential`: `"sp"` (the app's service
    principal, the default) or `"token"`. `**runtime_kw` go to `Runtime` (e.g. `ttl_cap`)."""

    def __init__(self, scenario: Optional[dict] = None, *, replies: Any = None, credential: str = "sp",
                 **runtime_kw: Any):
        require_sdks()
        self.scenario = scenario
        self.cp = FwControlPlane()
        self.cp.bundle_body = {"workspace_name": "Finance", "tools": bundle_tools()}
        self.withheld: tuple = ()
        self.person = self.cp.token("ana")
        self.app_token = self.cp.token("fin")
        self.cp.sp[SP_ID] = (SP_SECRET, "fin", WORKSPACE)
        self.app_sp = {"client_id": SP_ID, "client_secret": SP_SECRET, "workspace": WORKSPACE}
        cred = self.app_sp if credential == "sp" else self.app_token
        saved = {k: os.environ.get(k) for k in ("CC_VAULT_KEY", "CC_MODERATION_LEXICON")}
        os.environ["CC_VAULT_KEY"], os.environ["CC_MODERATION_LEXICON"] = VAULT_KEY, LEXICON
        try:
            runtime_kw.setdefault("background", False)
            self.rt = Runtime(self.cp.url, cred, WORKSPACE, transport=self.cp, **runtime_kw)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self._lock = threading.Lock()
        self.admitted: list = []      # [request_id, body bytes] of every call `begin` admitted
        self._matched: set = set()
        self.seen: list = []          # [(group, record)] every record the runtime produced (uploaded or not)
        self.executed: list = []      # tool keys whose body ran (w.tool_impl / w.run_tool)
        self._observe()
        self.provider = ScriptedProvider(scenario["replies"] if scenario and replies is None else replies or (),
                                         match=self._match)

    # -- plumbing --

    def _observe(self) -> None:
        rt, begin, finished = self.rt, self.rt.begin, self.rt._finished

        def observed_begin(path: str, headers: Any, body: Any, target: Optional[str] = None, **kw: Any) -> Any:
            call = begin(path, headers, body, target, **kw)
            with self._lock:
                self.admitted.append([call.request_id, bytes(call.body)])
            return call

        def observed_finished(held: Any, group: tuple, records: list, *a: Any, **kw: Any) -> Any:
            with self._lock:
                self.seen.extend((group, r) for r in records if isinstance(r, dict))
            return finished(held, group, records, *a, **kw)

        rt.begin = observed_begin
        rt._finished = observed_finished

    def _match(self, raw: bytes) -> Optional[str]:
        with self._lock:
            for rid, body in self.admitted:
                if rid not in self._matched and body == raw:
                    self._matched.add(rid)
                    return rid
        return None

    def close(self) -> None:
        """Close the runtime (its drain uploads what is queued); a control plane a scenario took down comes back first,
        so the drain does not wait out its bound."""
        self.cp.down = False
        self.rt.close()

    def __enter__(self) -> "World":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- clients --

    def transport(self) -> Any:
        """A `MockTransport` onto the scripted provider (for frameworks that build their own httpx client)."""
        return self.provider.transport()

    def http_client(self, aio: bool = False, **kw: Any) -> Any:
        """A plain (ungoverned) httpx client of the SDKs' flavour onto the scripted provider."""
        return (HX.AsyncClient if aio else HX.Client)(transport=self.provider.transport(), **kw)

    def anthropic(self, aio: bool = False, *, wrap: bool = True, require_acting: bool = False, **kw: Any) -> Any:
        """A real `anthropic.Anthropic` (`AsyncAnthropic` with `aio`) onto the scripted provider; `rt.wrap`'d unless
        `wrap=False` (an ungoverned client, for the swap scenarios). `kw` go to the constructor."""
        cls = anthropic.AsyncAnthropic if aio else anthropic.Anthropic
        kw.setdefault("max_retries", 0)
        client = cls(api_key="sk-ant-fw", base_url=ANTH_URL, http_client=self.http_client(aio), **kw)
        return self.rt.wrap(client, require_acting=require_acting) if wrap else client

    def openai(self, aio: bool = False, *, wrap: bool = True, require_acting: bool = False, **kw: Any) -> Any:
        """A real `openai.OpenAI` (`AsyncOpenAI` with `aio`) onto the scripted provider; as `anthropic`."""
        cls = openai.AsyncOpenAI if aio else openai.OpenAI
        kw.setdefault("max_retries", 0)
        client = cls(api_key="sk-fw", base_url=OPENAI_URL, http_client=self.http_client(aio), **kw)
        return self.rt.wrap(client, require_acting=require_acting) if wrap else client

    def client(self, family: str, aio: bool = False, **kw: Any) -> Any:
        return (self.anthropic if family == "anthropic" else self.openai)(aio, **kw)

    # -- scenario plumbing --

    def binding(self, scenario: Optional[dict] = None, **over: Any) -> fw.Binding:
        """The scenario's binding: the person when `person` is true, the scenario's `thread`; `over` replaces fields."""
        sc = scenario or self.scenario or {}
        args = {"user_token": self.person if sc.get("person") else None, "thread": sc.get("thread")}
        args.update(over)
        return fw.Binding(**args)

    def tool_output(self, key: str, scenario: Optional[dict] = None) -> str:
        sc = scenario or self.scenario or {}
        return (sc.get("tool_outputs") or {}).get(key, TOOLS[key]["output"])

    def run_tool(self, key: str, args: Any = None, scenario: Optional[dict] = None) -> str:
        """The body of tool `key`: records that it ran (`executed`) and answers its scripted output."""
        with self._lock:
            self.executed.append(key)
        return self.tool_output(key, scenario)

    def tool_impl(self, key: str, scenario: Optional[dict] = None) -> Callable[..., str]:
        """A plain function to use as tool `key`'s body (keyword arguments: the tool's parameters)."""
        def body(**kwargs: Any) -> str:
            return self.run_tool(key, kwargs, scenario)
        body.__name__ = TOOLS[key].get("name", key)
        body.__doc__ = TOOLS[key]["description"]
        return body

    def apply_setup(self, scenario: Optional[dict] = None) -> None:
        """The scenario's `setup`, applied now (held bundles are dropped or expired so the next call sees it)."""
        setup = (scenario or self.scenario or {}).get("setup") or {}
        if setup.get("budget") == "exhausted":
            self.cp.budget = {"limit_micros": 10_000_000, "warn_pct": 80, "enforce": "block"}
            self.cp.spent_micros = 10_000_000
            self.drop_bundles()
        if setup.get("placement"):
            self.cp.placement = setup["placement"]
            self.drop_bundles()
        if setup.get("bundles") == "expired":
            self.warm_bundles()  # held first (the runtime's own and the person's), so expiry is what refuses
            self.expire_bundles()
        if setup.get("control_plane") == "down":
            self.cp.down = True

    def warm_bundles(self) -> None:
        """Fetch and hold the bundles of the runtime's own principal and of the person (no records)."""
        self.rt.proxy_urls()
        with self.rt.acting_as(user_token=self.person):
            self.rt.proxy_urls()

    def drop_bundles(self) -> None:
        """Forget every held bundle (the next call fetches)."""
        with self.rt._lock:
            self.rt._held.clear()

    def expire_bundles(self) -> None:
        """Every held bundle is past its life (on the runtime's monotonic clock)."""
        with self.rt._lock:
            for h in self.rt._held.values():
                h.expires = self.rt._clock() - 1

    def bump_epoch(self) -> None:
        """Move the auth epoch and policy version, and have the runtime poll now: every held bundle is refetched."""
        self.cp.auth_epoch += 1
        self.cp.policy_version += 1
        self.rt._poll.next_at = 0.0
        self.rt.tick()

    def revoke(self, *keys: str) -> None:
        """Withdraw the grants of `keys` (exact keys, or `mcp__<server>__<tool>`: the server grant goes too) and move
        the epoch; the runtime holds the new bundles when this returns."""
        self.withheld = tuple(dict.fromkeys(self.withheld + keys))
        self.cp.bundle_body = {**self.cp.bundle_body, "tools": bundle_tools(self.withheld)}
        self.bump_epoch()

    # -- observations --

    def ungoverned(self) -> list:
        """Provider requests that no runtime call admitted (G1: must be [])."""
        return [r for r in self.provider.requests if r.request_id is None]

    def records(self, kind: Optional[str] = None, direction: Optional[str] = None,
                person: Optional[bool] = None) -> list:
        """Records the runtime produced (uploaded or not): `kind`, tool decision `direction` and whether the group is
        a person's (`person`) filter them. Each is the record dict."""
        with self._lock:
            seen = list(self.seen)
        return [r for g, r in seen if (kind is None or r.get("kind") == kind)
                and (direction is None or r.get("direction") == direction)
                and (person is None or (g[0] is not None) == person)]

    def execute_records(self) -> list:
        """`[key, outcome]` of every `execute` tool decision, in order."""
        return [[r["key"], r["outcome"]] for r in self.records("tool_decision", "execute")]

    def decisions(self) -> list:
        """The decision summaries of the model calls (parsed)."""
        out = []
        for r in self.records("decision"):
            s = r.get("summary")
            out.append(json.loads(s) if isinstance(s, str) else s)
        return out

    def flush(self) -> None:
        """Upload every queued record now."""
        self.rt._upload(self.rt._clock(), force=True)

    def uploaded(self) -> list:
        """The record batches the control plane accepted: `[{key, host, user, records}]`."""
        return list(self.cp.batches)

    def sent_bytes(self) -> bytes:
        """Every byte sent to the control plane so far: URLs, header values and (decompressed) bodies."""
        out = []
        for url, h, body in self.cp.sent:
            out.append(url.encode())
            out += [f"{k}: {v}".encode() for k, v in h.items()]
            out.append(body)
        return b"\n".join(out)

    def marker_hits(self, markers: Optional[dict] = None) -> dict:
        """`{name: occurrences}` of each marker (`{name: marker}`, default the scenario markers: prompt, tool_args,
        tool_output, thread) in `sent_bytes()` after a flush (G8: every count must be 0)."""
        self.flush()
        blob = self.sent_bytes()
        return {name: blob.count(m.encode()) for name, m in (markers or MARKERS).items()}

    # -- expectations --

    def check(self, scenario: dict, *, executed: list, error: Optional[BaseException] = None,
              exact_requests: bool = True, family: Optional[str] = None) -> list:
        """The scenario's `expect` against what happened: a list of problems ([] when all hold). Always: no ungoverned
        provider request. `executed`: the tool keys whose body ran; `error`: what ended the run (a `Refused` for a
        refused model call). `exact_requests=False`: the provider request count is not compared (a framework that adds
        or skips a call: its test asserts its own count). `family`: the provider family the run used (default: that of
        the first provider request), for family-specific expectations (`reply_blocked`)."""
        exp = scenario.get("expect") or {}
        bad: list = []
        if self.ungoverned():
            bad.append(f"ungoverned provider requests: {len(self.ungoverned())}")
        n = len(self.provider.requests)
        if exact_requests and "provider_requests" in exp and n != exp["provider_requests"]:
            bad.append(f"provider requests {n} != {exp['provider_requests']}")
        if exp.get("provider_requests") == 0 and n:
            bad.append(f"provider requests {n}, expected none")
        if sorted(executed) != sorted(exp.get("executed") or []):
            bad.append(f"executed {executed} != {exp.get('executed')}")
        for key in exp.get("never_executed") or ():
            if key in executed:
                bad.append(f"{key} executed")
        got = self.execute_records()
        if sorted(got) != sorted(exp.get("execute_records") or []):
            bad.append(f"execute records {got} != {exp.get('execute_records')}")
        code = exp.get("tool_refusal_code")
        if code and not any(r.get("reason") == code for r in self.records("tool_decision", "execute")):
            bad.append(f"no execute record with reason {code}")
        refusal = exp.get("model_refusal")
        if refusal:
            if not isinstance(error, Refused):
                bad.append(f"expected a refusal {refusal}, got {type(error).__name__ if error else 'none'}")
            else:
                if error.code != refusal["code"]:
                    bad.append(f"refusal code {error.code} != {refusal['code']}")
                if "status" in refusal and error.status != refusal["status"]:
                    bad.append(f"refusal status {error.status} != {refusal['status']}")
        elif error is not None:
            bad.append(f"unexpected error {type(error).__name__}: {error}")
        if exp.get("forwarded_tools") is not None and self.provider.requests:
            first = self.provider.requests[0].body or {}
            names = [t.get("name") or (t.get("function") or {}).get("name") for t in first.get("tools") or ()]
            if names != exp["forwarded_tools"]:
                bad.append(f"forwarded tools {names} != {exp['forwarded_tools']}")
        for key in exp.get("reply_withheld") or ():  # the reply gate replaces a withheld call with a text block
            # (a whole reply records direction `reply`, a streamed one `stream`)
            if not any(r["key"] == key and r["outcome"] in ("replaced", "withheld")
                       and r.get("direction") in ("reply", "stream") for r in self.records("tool_decision")):
                bad.append(f"no reply-gate record withholding {key}")
        fam = family or (self.provider.requests[0].family if self.provider.requests else None)
        if fam in (exp.get("reply_blocked") or ()):
            if not any(r.get("component") == "reply_moderation" and r.get("action") == "blocked"
                       for r in self.records("step")):
                bad.append("reply moderation did not block")
        if "app_only_records" in exp:
            app = [r for r in self.records(person=False) if r.get("kind") in ("decision", "usage", "tool_decision")]
            if len(app) != exp["app_only_records"]:
                bad.append(f"records under the application alone: {len(app)}")
        if exp.get("markers_uploaded") == 0:
            hits = {m: c for m, c in self.marker_hits().items() if c}
            if hits:
                bad.append(f"markers uploaded: {hits}")
        return bad


# ---- the reference agent loop ----

def _assistant_turn(family: str, reply: dict) -> tuple:
    """(the assistant message to append, the tool calls [{id, name, args}], the text) from a parsed reply."""
    if family == "anthropic":
        blocks = reply.get("content") or []
        calls = [{"id": b["id"], "name": b["name"], "args": b.get("input") or {}} for b in blocks
                 if b.get("type") == "tool_use"]
        text = "".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
        content = [{"type": "text", "text": b["text"]} if b.get("type") == "text" else
                   {"type": "tool_use", "id": b["id"], "name": b["name"], "input": b.get("input") or {}}
                   for b in blocks if b.get("type") in ("text", "tool_use")]
        return {"role": "assistant", "content": content}, calls, text
    msg = ((reply.get("choices") or [{}])[0]).get("message") or {}
    calls = [{"id": c["id"], "name": c["function"]["name"], "args": json.loads(c["function"]["arguments"] or "{}")}
             for c in msg.get("tool_calls") or ()]
    out = {"role": "assistant", "content": msg.get("content")}
    if msg.get("tool_calls"):
        out["tool_calls"] = msg["tool_calls"]
    return out, calls, msg.get("content") or ""


def _tool_results(family: str, results: list) -> list:
    if family == "anthropic":
        return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "content": text,
                                              "is_error": not ok} for cid, text, ok in results]}]
    return [{"role": "tool", "tool_call_id": cid, "content": text} for cid, text, _ in results]


def _accumulate_anthropic(events: Any) -> dict:
    content: list = []
    partial: dict = {}
    for ev in events:
        e = ev.model_dump() if hasattr(ev, "model_dump") else ev
        t = e.get("type")
        if t == "content_block_start":
            content.append(dict(e["content_block"]))
        elif t == "content_block_delta":
            d = e["delta"]
            if d.get("type") == "text_delta":
                content[e["index"]]["text"] = content[e["index"]].get("text", "") + d["text"]
            elif d.get("type") == "input_json_delta":
                partial[e["index"]] = partial.get(e["index"], "") + d["partial_json"]
    for i, raw in partial.items():
        content[i]["input"] = json.loads(raw or "{}")
    return {"content": content}


def _accumulate_openai(chunks: Any) -> dict:
    text, calls = "", {}
    for ch in chunks:
        c = ch.model_dump() if hasattr(ch, "model_dump") else ch
        for choice in c.get("choices") or ():
            d = choice.get("delta") or {}
            text += d.get("content") or ""
            for tc in d.get("tool_calls") or ():
                slot = calls.setdefault(tc["index"], {"id": None, "type": "function",
                                                      "function": {"name": "", "arguments": ""}})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
    msg: dict = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {"choices": [{"message": msg}]}


def _model_call(family: str, client: Any, messages: list, tools: list, stream: bool) -> dict:
    if family == "anthropic":
        kw = {"model": ANTH_MODEL, "max_tokens": 256, "messages": messages}
        if tools:
            kw["tools"] = tools
        if stream:
            return _accumulate_anthropic(client.messages.create(stream=True, **kw))
        return client.messages.create(**kw).model_dump()
    kw = {"model": OPENAI_MODEL, "messages": messages}
    if tools:
        kw["tools"] = tools
    if stream:
        return _accumulate_openai(client.chat.completions.create(stream=True, **kw))
    return client.chat.completions.create(**kw).model_dump()


def run_reference(w: World, scenario: dict, family: str = "anthropic", *, max_turns: int = 6) -> Outcome:
    """Play `scenario` through a minimal agent loop on a plain `rt.wrap`'d SDK client (sync) with the shared glue: the
    binding scope (FM11), `require_acting` when a person is bound (FM12), `ensure_governed` before each model call
    (FM3), `check_tool` before each tool body (FM5, FM7, FM8). The scenario's `setup` and `during` directives are
    applied. Answers the `Outcome` (an exception that ends the run is in `error`, not raised)."""
    out = Outcome()
    binding = w.binding(scenario)
    during = scenario.get("during") or {}
    tools = tool_specs(scenario.get("tools") or [], family)
    governed = fw.wrap_client(w.rt, w.client(family, wrap=False), require_acting=binding.requires_person)
    w.apply_setup(scenario)
    framework = "reference"
    try:
        with binding.scope(w.rt, framework, fw.new_run_id()):
            for call in scenario.get("direct_tools") or ():
                _execute(w, scenario, call, binding, out)
            if scenario.get("direct_tools") and not scenario.get("replies"):
                return out
            messages: list = [{"role": "user", "content": scenario["prompt"]}]
            for turn in range(max_turns):
                client = governed
                if during.get("swap_model") and turn == 0:
                    client = w.client(family, wrap=False)
                fw.ensure_governed(w.rt, client)
                if during.get("model_call_in") == "bare_thread":
                    box: dict = {}

                    def worker() -> None:  # a framework worker thread that did not copy the context
                        try:
                            box["reply"] = _model_call(family, client, messages, tools, bool(scenario.get("stream")))
                        except BaseException as e:  # noqa: BLE001
                            box["error"] = e

                    t = threading.Thread(target=worker)
                    t.start()
                    t.join()
                    if "error" in box:
                        raise box["error"]
                    reply = box["reply"]
                else:
                    reply = _model_call(family, client, messages, tools, bool(scenario.get("stream")))
                assistant, calls, text = _assistant_turn(family, reply)
                out.text = text
                if not calls:
                    break
                messages.append(assistant)
                if during.get("revoke_before_execute"):
                    w.revoke(*during["revoke_before_execute"])
                results = [_execute(w, scenario, c, binding, out) for c in calls]
                messages += _tool_results(family, results)
    except Exception as e:  # noqa: BLE001 - the outcome carries it
        out.error = e
    return out


def _execute(w: World, scenario: dict, call: dict, binding: fw.Binding, out: Outcome) -> tuple:
    key = call["name"]
    check = fw.check_tool(w.rt, key, require_acting=binding.requires_person)
    if not check.allowed:
        out.refused.append([key, check.code])
        return call["id"], check.text, False
    text = w.run_tool(key, call.get("args"), scenario)
    out.executed.append(key)
    return call["id"], text, True


@contextlib.contextmanager
def fw_switches(**switches: str):
    """Set the G11 test-only switches for the block (`fw_switches(CC_FW_TOOL_HOOKS="0")`); restored after."""
    names = {"CC_FW_TEST_SWITCHES": "1", **switches}
    saved = {k: os.environ.get(k) for k in names}
    os.environ.update(names)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
