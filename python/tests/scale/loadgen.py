"""The seeded load generator of the scaling test (C3 R3 Task 13).

**The decision corpus (G1).** `plan_corpus(seed)` is a pure function of the seed: `total` requests (3,000) over
`lanes` (40) lanes. A lane is one client: it runs Claude-Code-shaped conversations of 8-30 turns one after another,
each turn sent only after the previous reply has been read (sequential per conversation, SO17's client); the lanes
run concurrently and the whole run is paced to at most `rate` (100) requests/s. "40 conversations of 8-30 turns" is
read as 40 concurrent conversations: 3,000 requests need ~160 conversations of that length, so each lane runs about
four in a row. Every conversation is one identity (a workspace member's token, or the ws_default member's) and one
archetype:
- `plain`: prose turns and small tool loops (Bash / Read / Grep, unregistered: passed through);
- `tools`: as plain, with the workspace's three registered tools declared: two granted, one withheld (tool-filtered);
- `oversized`: a 40-60 KB tool output early (> 6,000 tokens: the compiler's query-focused selection), then the task
  changes (the case whose bytes differ across replicas without the checkpoint sync: Task 7's honesty check);
- `pii`: names, e-mails, phones and card numbers in user turns and a tool output (the vault tokenizes them);
and ~30 % of conversations stream every other turn. Single refused requests are interleaved at seeded positions
(not part of any history): `revoked` (a revoked token: 401 token_revoked), `unknown` (a well-formed unknown token:
401 invalid_credential), `foreign_project` (X-CC-Project of another workspace: 403 project_not_permitted) and
`forced_withheld` (tool_choice forcing the withheld tool: 403 tool_not_permitted). Credential failures (revoked +
unknown) are kept to CREDENTIAL_FAILURES_MAX in the whole corpus: the proxy's auth failure limiter (20 per minute per
key, shared by every replica) must never trip, or k = 1 and k = 3 would refuse differently for that reason alone.

Bodies are built turn by turn from per-conversation seeded generators (`iter_lane`), so a plan holds no bodies in
memory. Each request carries `x-scale-req: <id>` (the fake provider's key) and a session id per conversation.

**The client.** `send` is a minimal asyncio HTTP/1.1 client (one connection per request) that times the request:
`ttfb` = response head received - request write started, `total` = body read. `run_lanes` drives a plan;
`open_loop` sends independent requests from a factory at a fixed rate for a duration (budgets, quotas, the outage),
counting the most requests ever in flight. `reason_of` reads the refusal code out of a reply body."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import random
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from . import _http1

ROOT = Path(__file__).resolve().parents[3]
UA = "claude-cli/2.1.291 (external, cli)"
SESSION_HEADER = "x-claude-code-session-id"
REQ_HEADER = "x-scale-req"
MODEL = "claude-sonnet-4-5"
KB = 1024
TOTAL, LANES, RATE = 3000, 40, 100.0
TURNS = (8, 30)
#: Corpus identities: two members of each of the four corpus workspaces, and the ws_default member (G9's ws_default
#: session; ws_default's run families are the ones the RLS helpers scan for on every statement, Task 12b).
IDENTITIES = ("w1_u1", "w1_u2", "w2_u1", "w2_u2", "w4_u1", "w4_u2", "w5_u1", "w5_u2", "def_u1")
CORPUS_WORKSPACES = ("w1", "w2", "w4", "w5")
REFUSALS = {"revoked": 4, "unknown": 4, "foreign_project": 40, "forced_withheld": 60}
CREDENTIAL_FAILURES_MAX = 8
KINDS = ("plain", "tools", "oversized", "pii")
_WEIGHTS = {"ws": (25, 35, 20, 20), "default": (40, 0, 30, 30)}


def workspace_of(identity: str) -> Optional[str]:
    """`w1` for `w1_u2`; None for the ws_default member."""
    return None if identity.startswith("def_") else identity.split("_", 1)[0]


def tool_names(ws: str) -> tuple:
    """(granted, granted, withheld) tool names of a corpus workspace (world.py registers them)."""
    return (f"{ws}_tool_a", f"{ws}_tool_b", f"{ws}_tool_x")


def _gen_module():
    path = ROOT / "scripts" / "gen_restart_corpus.py"
    spec = importlib.util.spec_from_file_location("gen_restart_corpus_scale", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_GEN = None


def _gen():
    global _GEN
    if _GEN is None:
        _GEN = _gen_module()
    return _GEN


# ── the plan ──────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ConvSpec:
    lane: int
    index: int
    seed: int
    kind: str
    turns: int
    identity: str
    stream: bool


@dataclass(frozen=True)
class Refusal:
    lane: int
    kind: str
    identity: str
    seed: int


@dataclass
class Req:
    id: str
    lane: int
    conv: str
    turn: int
    kind: str          # a conversation archetype, or a refusal kind
    identity: str      # who sends it (a label world.py resolves to a credential), or revoked / unknown
    body: bytes
    stream: bool
    headers: dict = field(default_factory=dict)  # beyond the credential: session, request id, project
    path: str = "/v1/messages"

    @property
    def refusal(self) -> bool:
        return self.kind in REFUSALS


@dataclass
class Plan:
    seed: int
    lanes: list  # per lane: [ConvSpec | Refusal] in send order
    total: int

    def iter_lane(self, lane: int) -> Iterator[Req]:
        seq = 0
        for item in self.lanes[lane]:
            if isinstance(item, Refusal):
                seq += 1
                yield _refusal_req(item, f"r{lane:02d}-{seq:05d}")
            else:
                for req in _conversation(item, lane, seq):
                    seq += 1
                    yield req

    def requests(self) -> Iterator[Req]:
        for lane in range(len(self.lanes)):
            yield from self.iter_lane(lane)

    def summary(self) -> dict:
        kinds: dict = {}
        convs = turns = streamed = 0
        for items in self.lanes:
            for it in items:
                if isinstance(it, Refusal):
                    kinds[it.kind] = kinds.get(it.kind, 0) + 1
                else:
                    convs += 1
                    turns += it.turns
                    kinds[it.kind] = kinds.get(it.kind, 0) + it.turns
                    streamed += it.turns // 2 if it.stream else 0
        return {"seed": self.seed, "lanes": len(self.lanes), "requests": self.total, "conversations": convs,
                "turns": turns, "streamed": streamed, "by_kind": dict(sorted(kinds.items()))}


def _lengths(rng: random.Random, rem: int, lo: int, hi: int) -> list:
    """Conversation lengths in [lo, hi] summing to `rem` (rem >= lo)."""
    out = []
    while rem > 0:
        n = rem if rem <= hi else rng.randint(lo, min(hi, rem - lo))
        out.append(n)
        rem -= n
    return out


def plan_corpus(seed: int = 20261025, total: int = TOTAL, lanes: int = LANES, turns: tuple = TURNS,
                refusals: Optional[dict] = None, identities: tuple = IDENTITIES) -> Plan:
    refusals = dict(REFUSALS if refusals is None else refusals)
    if refusals.get("revoked", 0) + refusals.get("unknown", 0) > CREDENTIAL_FAILURES_MAX:
        raise ValueError("too many credential failures: the auth failure limiter would trip")
    rng = random.Random(seed)
    quota = [total // lanes + (1 if i < total % lanes else 0) for i in range(lanes)]
    ident = [identities[i % len(identities)] for i in range(lanes)]
    placed: list = [[] for _ in range(lanes)]
    for kind in sorted(refusals):  # sorted: the same order for the same seed
        for _ in range(refusals[kind]):
            pool = [i for i in range(lanes) if not (kind == "forced_withheld" and workspace_of(ident[i]) is None)]
            lane = rng.choice(pool)
            who = kind if kind in ("revoked", "unknown") else ident[lane]
            placed[lane].append(Refusal(lane, kind, who, rng.randrange(2 ** 31)))
    out = []
    for i in range(lanes):
        left = quota[i] - len(placed[i])
        if left < turns[0]:
            raise ValueError("a lane has no room for one conversation")
        lens = _lengths(rng, left, *turns)
        weights = _WEIGHTS["default" if workspace_of(ident[i]) is None else "ws"]
        convs = [ConvSpec(i, j, rng.randrange(2 ** 31), rng.choices(KINDS, weights)[0], n, ident[i],
                          rng.random() < 0.3) for j, n in enumerate(lens)]
        items: list = list(convs)
        for r in placed[i]:  # between conversations or at a lane's ends (never inside one: the history stays whole)
            items.insert(rng.randint(0, len(items)), r)
        out.append(items)
    return Plan(seed, out, total)


# ── bodies ────────────────────────────────────────────────────────────────────────────────────────────────────────

_SMALL_TOOLS = [
    {"name": "Bash", "description": "Run a shell command.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "Read", "description": "Read a file.",
     "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}, "required": ["file_path"]}},
    {"name": "Grep", "description": "Search files.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"]}},
]


def _ws_tools(ws: str) -> list:
    return [{"name": n, "description": f"The {n} tool.", "input_schema": {"type": "object", "properties": {}}}
            for n in tool_names(ws)]


def _payload(system, tools, messages, stream, **extra) -> bytes:
    body = {"model": MODEL, "max_tokens": 1024, "system": system, "tools": tools, "messages": messages}
    if stream:
        body["stream"] = True
    body.update(extra)
    return json.dumps(body, ensure_ascii=False).encode()


def _headers(req_id: str, session: str) -> dict:
    return {"Content-Type": "application/json", "anthropic-version": "2023-06-01", "User-Agent": UA,
            SESSION_HEADER: session, REQ_HEADER: req_id}


def _conversation(spec: ConvSpec, lane: int, seq0: int) -> Iterator[Req]:
    mod = _gen()
    rng = random.Random(spec.seed)
    g = mod.Gen(rng)
    topics = list(mod.TASKS)
    t1, t2 = rng.sample(topics, 2)
    session = str(uuid.UUID(int=rng.getrandbits(128)))
    system = [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
              {"type": "text", "text": g.prose(2 * KB)}]
    ws = workspace_of(spec.identity)
    tools = list(_SMALL_TOOLS) + (_ws_tools(ws) if spec.kind == "tools" and ws else [])
    if spec.kind == "pii":
        p = g.person()
        first = g.first_user(f"Customer {p['name']} ({p['email']}, {p['phone']}) says their refund for card "
                             f"{p['card']} never arrived. " + mod.TASKS["billing"])
    else:
        first = g.first_user(mod.TASKS[t1])
    messages = [first]
    conv = f"c{lane:02d}-{spec.index:03d}"
    for turn in range(spec.turns):
        req_id = f"r{lane:02d}-{seq0 + turn + 1:05d}"
        stream = spec.stream and turn % 2 == 1
        yield Req(req_id, lane, conv, turn, spec.kind, spec.identity, _payload(system, tools, messages, stream),
                  stream, _headers(req_id, session))
        # the next turn's history: what the client would append after this reply
        if spec.kind == "oversized" and turn == 0:
            messages = messages + g.tool_step([(rng.choice(["doc", "log"]), rng.randint(40, 60) * KB, t1)])
        elif spec.kind == "oversized" and turn == 1:
            messages = messages + g.user_turn(mod.TASKS[t2])  # the task changes after the output
        elif spec.kind == "pii" and turn == 1:
            messages = messages + g.tool_step([("pii", 3 * KB, None)])
        elif turn % 3 == 2:
            messages = messages + g.tool_step([(rng.choice(["grep", "code", "log"]), int(1.5 * KB), t1)])
        else:
            messages = messages + g.user_turn(g.sentence(t1) + " " + g.sentence(t1))


def _refusal_req(r: Refusal, req_id: str) -> Req:
    rng = random.Random(r.seed)
    session = str(uuid.UUID(int=rng.getrandbits(128)))
    text = f"Quick question {rng.randrange(10 ** 9)}: what does the retry backoff do?"
    msgs = [{"role": "user", "content": text}]
    headers = _headers(req_id, session)
    tools = list(_SMALL_TOOLS)
    extra: dict = {}
    if r.kind == "forced_withheld":
        ws = workspace_of(r.identity)
        tools += _ws_tools(ws)
        extra["tool_choice"] = {"type": "tool", "name": tool_names(ws)[2]}
    if r.kind == "foreign_project":
        headers["x-cc-project"] = "@foreign"  # world.py resolves it to another workspace's project id
    return Req(req_id, r.lane, f"x{r.lane:02d}", 0, r.kind, r.identity,
               _payload([{"type": "text", "text": "You are Claude Code."}], tools, msgs, False, **extra), False,
               headers)


def single(req_id: str, identity: str, text: str, *, stream: bool = False, model: str = "claude-opus-5-5",
           headers: Optional[dict] = None, **extra) -> Req:
    """One independent single-turn request (budgets, quotas, probes, the outage)."""
    body = {"model": model, "max_tokens": 64, "messages": [{"role": "user", "content": text}], **extra}
    if stream:
        body["stream"] = True
    h = _headers(req_id, str(uuid.uuid5(uuid.NAMESPACE_URL, "scale:" + req_id)))
    h.update(headers or {})
    return Req(req_id, -1, req_id, 0, "single", identity, json.dumps(body).encode(), stream, h)


def digest(plan: Plan) -> str:
    """SHA-256 over every request's id, identity, kind, headers and body (two plans are equal when this is)."""
    h = hashlib.sha256()
    for r in plan.requests():
        h.update(json.dumps([r.id, r.identity, r.kind, sorted(r.headers.items()), r.path]).encode())
        h.update(hashlib.sha256(r.body).digest())
    return h.hexdigest()


# ── the client ────────────────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class Result:
    id: str
    lane: int
    kind: str
    identity: str
    status: int
    reason: str
    replica: str
    sent_wall: float
    sent: float      # perf_counter at the request's first byte
    ttfb: float      # seconds to the response head
    total: float     # seconds to the end of the body
    stream: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200


def reason_of(status: int, body: bytes) -> str:
    """The refusal code of a reply: "" for 2xx; the code in "AgentQila: <code>"; an OpenAI `code`; the
    budget refusals by status and wording; a 429 rate_limit_error is the workspace quota; else `<status>:<error type>`."""
    if 200 <= status < 300:
        return ""
    try:
        obj = json.loads(body)
    except ValueError:
        return f"{status}:unparsed"
    err = obj.get("error") if isinstance(obj, dict) else None
    if not isinstance(err, dict):
        return f"{status}:unknown"
    msg = str(err.get("message") or "")
    prefix = "AgentQila: "
    if msg.startswith(prefix):
        code = msg[len(prefix):].strip().split()
        return code[0].rstrip(".,:;") if code else f"{status}:empty"
    if isinstance(err.get("code"), str) and err["code"]:
        return err["code"]
    if "budget" in msg.lower():
        return "budget_exhausted" if status == 400 else "budget_unavailable"
    if status == 429 and err.get("type") == "rate_limit_error":
        return "workspace_quota"  # the quota refusal carries the rule's own text (the 429 limiter's are prefixed)
    return f"{status}:{err.get('type')}"


async def send(host: str, port: int, req: Req, creds: dict, timeout: float = 60.0) -> tuple:
    """(status, head, body bytes, ttfb, total, sent perf, sent wall) for one request on a new connection; raises
    OSError / asyncio.TimeoutError / FramingError on a transport failure."""
    headers = {**req.headers, **creds, "Host": f"{host}:{port}", "Content-Length": str(len(req.body))}
    head = f"POST {req.path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, limit=_http1.MAX_HEAD), timeout)
    try:
        sent, sent_wall = time.perf_counter(), time.time()
        writer.write(head.encode("latin-1") + req.body)
        await writer.drain()
        resp = await asyncio.wait_for(_http1.read_head(reader), timeout)
        ttfb = time.perf_counter() - sent
        if resp is None:
            raise _http1.FramingError("no response")
        kind = _http1.body_kind(resp, response=True, request_method="POST")
        raw = bytearray()

        async def read_all():
            async for piece in _http1.raw_body(reader, resp, kind):
                raw.extend(piece)
        await asyncio.wait_for(read_all(), timeout)
        body = _http1.dechunk(bytes(raw)) if kind == "chunked" else bytes(raw)
        return resp.status, resp, body, ttfb, time.perf_counter() - sent, sent, sent_wall
    finally:
        writer.close()


class Pacer:
    """At most `rate` request starts per second across every caller (one slot per 1/rate s)."""

    def __init__(self, rate: float):
        self.step = 1.0 / rate if rate and rate > 0 else 0.0
        self._next = time.perf_counter()
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        if not self.step:
            return
        async with self._lock:
            now = time.perf_counter()
            at = max(now, self._next)
            self._next = at + self.step
        delay = at - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)


class Driver:
    """Sends requests and keeps the results; counts the requests in flight (now and the most ever)."""

    def __init__(self, host: str, port: int, creds: Callable[[Req], dict], timeout: float = 60.0):
        self.host, self.port, self.creds, self.timeout = host, port, creds, timeout
        self.results: list = []
        self.in_flight = 0
        self.in_flight_max = 0

    async def one(self, req: Req) -> Result:
        self.in_flight += 1
        self.in_flight_max = max(self.in_flight_max, self.in_flight)
        sent_wall, sent = time.time(), time.perf_counter()
        try:
            status, head, body, ttfb, total, sent, sent_wall = await send(self.host, self.port, req,
                                                                          self.creds(req), self.timeout)
            res = Result(req.id, req.lane, req.kind, req.identity, status, reason_of(status, body),
                         head.get("x-scale-replica") or "", sent_wall, sent, ttfb, total, req.stream)
        except Exception as e:  # noqa: BLE001 - a transport failure is a result too (status 0)
            res = Result(req.id, req.lane, req.kind, req.identity, 0, f"transport:{type(e).__name__}", "",
                         sent_wall, sent, 0.0, time.perf_counter() - sent, req.stream, type(e).__name__)
        finally:
            self.in_flight -= 1
        self.results.append(res)
        return res


async def run_lanes(plan: Plan, host: str, port: int, creds: Callable[[Req], dict], rate: float = RATE,
                    timeout: float = 120.0, decorate: Optional[Callable[[Req], Req]] = None) -> Driver:
    """Every lane of `plan` concurrently, each sequentially, all paced to `rate`; returns the Driver (results in
    completion order). `decorate` may change each request before it is sent (e.g. pin it to a replica)."""
    drv, pacer = Driver(host, port, creds, timeout), Pacer(rate)

    async def lane(i):
        for req in plan.iter_lane(i):
            if decorate is not None:
                req = decorate(req)
            await pacer.wait()
            await drv.one(req)
    await asyncio.gather(*(lane(i) for i in range(len(plan.lanes))))
    return drv


async def open_loop(factory: Callable[[int], Optional[Req]], host: str, port: int, creds: Callable[[Req], dict],
                    rate: float, duration_s: float, timeout: float = 60.0,
                    stop: Optional[Callable[[], bool]] = None) -> Driver:
    """Request i = factory(i) started at i / rate s for `duration_s` (open loop: a slow reply never delays the next
    start). `factory` may answer None to skip a slot; `stop()` true ends the run early."""
    drv = Driver(host, port, creds, timeout)
    t0 = time.perf_counter()
    tasks = []
    i = 0
    while True:
        at = t0 + i / rate
        if at - t0 >= duration_s or (stop is not None and stop()):
            break
        delay = at - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        req = factory(i)
        if req is not None:
            tasks.append(asyncio.ensure_future(drv.one(req)))
        i += 1
    if tasks:
        await asyncio.gather(*tasks)
    return drv


def run(coro) -> Any:
    """Run a coroutine to completion on a fresh event loop (from synchronous harness code)."""
    return asyncio.run(coro)


def percentile(values: list, p: float) -> Optional[float]:
    """The p-th percentile (0-100) by nearest rank; None for no values."""
    if not values:
        return None
    s = sorted(values)
    import math
    k = max(0, min(len(s) - 1, math.ceil(p / 100.0 * len(s)) - 1))
    return s[k]
