"""The embedded runtime's middleware primitives (C3 R5, Task 2): the run / conversation binding of `acting_as`,
`Runtime.tool_call`, `require_acting` on wrapped clients and `Runtime.governed_http`.

Security properties pinned here (each refusal is also "0 provider requests"):
  - the inner `acting_as` scope wins field by field, and a user token and its id never mix;
  - a client that requires a person refuses `acting_required` (403) with no person in scope on the calling thread or
    task, in a pool worker and in a bare thread (the context is not copied there), before any bundle is fetched;
  - `tool_call` is the core's verdict from the bundle held now, fails closed (`Refused`) when it cannot be had, and its
    record is content-free;
  - `governed_http` decides exactly as a wrapped SDK client does;
  - the conversation id is keyed by a key derived from the vault key (never the vault key itself)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import hashlib
import json
import sys
import threading
from pathlib import Path

import pytest

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from embedded_golden import named_request_id  # noqa: E402

from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded, embedded_clients  # noqa: E402
from context_compiler.embedded import Refused, Runtime, ToolVerdict  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
GOLDENS = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD = json.loads((GOLDENS / "world.json").read_text(encoding="utf-8"))
HX = embedded_clients.http_module(anthropic.Anthropic(api_key="x")._client)
ANTH_URL = "https://api.anthropic.test"
OPENAI_URL = "https://api.openai.test/v1"
PROXY_URL = "https://cc-proxy.example.test"
VAULT = WORLD["config"]["vault_key"]
#: Independent of the crate: fw + BLAKE3-keyed(derive_key("context-compiler conversation-id v1", vault), "langgraph\0t-1")
CONVERSATION_VECTOR = "fwe1849dab70e65b260410c6df342ff8"  # asserted below against the `blake3` package

ANTH_KW = {"model", "messages", "max_tokens", "stream", "tools", "tool_choice", "metadata", "system"}
OPENAI_KW = {"model", "messages", "stream", "tools", "tool_choice", "metadata", "user", "stream_options"}

PATH = "/v1/messages"
HEADERS = {"content-type": "application/json"}
BODY = json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 10,
                   "messages": [{"role": "user", "content": "hello there"}]})
REPLY = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
         "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
         "usage": {"input_tokens": 50, "output_tokens": 20}}


def tool_digest(workspace: str, name: str) -> str:
    return hashlib.sha256(b"cc-embed/tool/v1\0" + workspace.encode() + b"\0" + name.encode()).hexdigest()[:32]


def golden(gid: str) -> dict:
    return json.loads((GOLDENS / f"{gid}.json").read_text(encoding="utf-8"))


def sse(frames: list) -> bytes:
    out = []
    for f in frames:
        data = f["data"] if isinstance(f["data"], str) else json.dumps(f["data"])
        out.append((f"event: {f['event']}\n" if f.get("event") else "") + f"data: {data}\n\n")
    return "".join(out).encode()


class Provider:
    """The provider: answers every request with `reply` ({status, body}; a list body is an SSE stream)."""

    def __init__(self, reply=None):
        self.reply = reply or {"status": 200, "body": REPLY}
        self.requests: list = []

    def _response(self, request):
        self.requests.append({"path": request.url.path, "headers": dict(request.headers),
                              "body": json.loads(request.content or b"null")})
        body = self.reply["body"]
        if isinstance(body, list):
            return HX.Response(self.reply["status"], headers={"content-type": "text/event-stream"}, content=sse(body))
        return HX.Response(self.reply["status"], json=body)

    def __call__(self, request):
        return self._response(request)


class AsyncProvider(Provider):
    async def __call__(self, request):
        return self._response(request)


class PersonCP(FakeControlPlane):
    """Ana's bundle (chain [ana, fin]) withholds `search_docs`; the runtime's own bundle grants it."""

    def _policy(self, caller):
        base = dict(self.bundle_body)
        if caller["person"] == "ana":
            tools = {"in_force": True, "policy": "allow", "servers": {}, "whole": {},
                     "exact": {tool_digest("ws_fin", "search_docs"): {"reason": "no_grant", "chain_failed": 0}}}
            self.bundle_body = {**base, "tools": tools}
        try:
            return super()._policy(caller)
        finally:
            self.bundle_body = base


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("CC_VAULT_KEY", VAULT)
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(GOLDENS / WORLD["config"]["lexicon"]))
    cp = PersonCP()
    cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    yield cp, rt
    rt.close()


def anth(rt, prov, *, aio=False, **kw):
    cls, hcls = (anthropic.AsyncAnthropic, HX.AsyncClient) if aio else (anthropic.Anthropic, HX.Client)
    return cls(api_key="sk-ant-test", base_url=ANTH_URL, http_client=hcls(transport=HX.MockTransport(prov)), **kw)


def oai(rt, prov, *, aio=False, **kw):
    cls, hcls = (openai.AsyncOpenAI, HX.AsyncClient) if aio else (openai.OpenAI, HX.Client)
    return cls(api_key="sk-test", base_url=OPENAI_URL, http_client=hcls(transport=HX.MockTransport(prov)), **kw)


def send(client, **extra):
    return client.messages.create(model="claude-sonnet-4-5", max_tokens=5,
                                  messages=[{"role": "user", "content": "hi"}], **extra)


def decisions(rt) -> list:
    return [r["summary"] for _, r in rt._telemetry if r.get("kind") == "decision"]


def one_call(rt, body=BODY):
    call = rt.begin(PATH, HEADERS, body)
    out = call.reply(200, json.dumps(REPLY))
    assert out["ok"] and out["refuse"] is None, out
    call.close()
    return call


# ---- acting_as: nesting and validation ----

def test_the_inner_scope_wins_field_by_field(world):
    cp, rt = world
    ana, bo = cp.token("ana"), cp.token("bo")
    now = embedded._ACTING.get
    with rt.acting_as(user_token=ana, project="prj_a", run="run_1", conversation="conv_1"):
        outer = now()
        assert (outer.user_token, outer.project, outer.run, outer.conversation) == (ana, "prj_a", "run_1", "conv_1")
        with rt.acting_as(run="run_2"):
            inner = now()
            assert (inner.user_token, inner.user_token_id) == (ana, outer.user_token_id)
            assert (inner.project, inner.run, inner.conversation) == ("prj_a", "run_2", "conv_1")
        with rt.acting_as(user_token=bo, conversation="conv_2"):
            inner = now()
            # the token and its id are replaced together, never mixed
            assert inner.user_token_id == embedded.ctl.token_id(bo) != outer.user_token_id
            assert (inner.project, inner.run, inner.conversation) == ("prj_a", "run_1", "conv_2")
        assert now() == outer
    assert now().user_token is None and now().run is None and now().conversation is None


@pytest.mark.parametrize("kw", [{"run": ""}, {"run": "a b"}, {"run": "x" * 129}, {"run": 7}, {"run": "a/b"},
                                {"run": "é"}, {"conversation": ""}, {"conversation": "c" * 65},
                                {"conversation": "a b"}, {"conversation": 7}, {"conversation": "a\n"}])
def test_bad_run_and_conversation_ids_are_value_errors(world, kw):
    cp, rt = world
    with pytest.raises(ValueError):
        rt.acting_as(**kw)


def test_edge_ids_are_accepted(world):
    cp, rt = world
    with rt.acting_as(run="r" * 128, conversation="c" * 64):
        assert len(embedded._ACTING.get().run) == 128


EDGE = ["", "a", "A-z_0.9:x", "a b", "a/b", "é", "a\n", "x" * 63, "x" * 64, "x" * 65, "x" * 128, "x" * 129,
        "ünï", "a\x00b", "a@b", "-", "..", "::"]


def test_the_glue_id_checks_agree_with_the_core(world):
    """`acting_as` checks early, in text; the core re-checks every id and header. They must never disagree."""
    cp, rt = world
    one_call(rt)
    held = rt._bundle(embedded._ACTING.get())
    for s in EDGE:
        c = held.runtime.call("req_1", 1.0, s)
        assert (c._code is None) == embedded.ok_id(s), repr(s)
        native = held.runtime.call("req_2", 1.0)
        out = native.pre(PATH, [("X-CC-Conversation", s)] if s else [], BODY)
        core_ok = out.get("ok") and out.get("action") == "forward"
        # (the core trims header values as HTTP does, so a trailing newline is invisible to it; the glue is stricter there, never looser)
        assert bool(core_ok) == (embedded.conversation_valid(s.strip()) or s.strip() == ""), repr(s)
        if embedded.conversation_valid(s):
            assert core_ok, repr(s)
        native.close()


# ---- the run binding ----

def guard_two_turns(cp):
    rule = {"id": "second_turn", "on": "before_request", "scope": "session",
            "when": {"all": [{"metric": "session.turns", "op": ">=", "value": 2}]}, "then": [{"action": "block"}]}
    cp.bundle_body["guard"] = {"rules": json.dumps([rule]), "fail": "open"}


def attempt(rt, **scope):
    with rt.acting_as(**scope):
        try:
            one_call(rt)
        except Refused as r:
            return r
    return None


def test_one_run_spans_calls_and_two_runs_do_not(world):
    cp, rt = world
    guard_two_turns(cp)
    # the second call of one run is that run's turn 2: the rule blocks it before the provider
    assert attempt(rt, run="run_a") is None
    blocked = attempt(rt, run="run_a")
    assert blocked is not None and blocked.status == 400 and blocked.component == "runaway_guard"
    # a different run starts at turn 1 (twice, in different runs, neither is blocked)
    assert attempt(rt, run="run_b") is None
    assert attempt(rt, run="run_c") is None
    # no run bound: every call is its own run, as before
    assert attempt(rt) is None and attempt(rt) is None
    runs = {r["run_id"] for _, r in rt._telemetry if r.get("kind") == "decision"}
    assert {"run_a", "run_b", "run_c"} <= runs


def test_a_runs_turn_count_survives_bundle_refreshes(world):
    cp, rt = world
    guard_two_turns(cp)
    assert attempt(rt, run="run_r") is None
    rt._held.clear()  # every bundle (and its core runtime) is replaced: a refresh, an epoch move, an expiry
    cp.policy_version += 1
    blocked = attempt(rt, run="run_r")
    assert blocked is not None and blocked.component == "runaway_guard"  # still turn 2, not turn 1 again
    assert cp.calls["/api/runtime/policy"] >= 2
    assert attempt(rt, run="run_s") is None  # another run is unaffected


def test_two_principals_in_one_run_share_the_count(world):
    cp, rt = world
    guard_two_turns(cp)
    ana, bo = cp.token("ana"), cp.token("bo")
    assert attempt(rt, run="run_p", user_token=ana) is None
    blocked = attempt(rt, run="run_p", user_token=bo)  # a different person's bundle, the same run: turn 2
    assert blocked is not None and blocked.component == "runaway_guard"
    assert attempt(rt, run="run_p") is not None  # and the runtime's own principal too
    assert attempt(rt, run="run_q", user_token=bo) is None


def test_unbound_calls_never_fill_the_turn_book(world):
    cp, rt = world
    guard_two_turns(cp)
    rt._turns = embedded.ec.new_turns(4)  # a book of 4 live runs
    for _ in range(25):  # far more unbound calls than the book holds: each is its own run, none is booked
        assert attempt(rt) is None
    assert attempt(rt, run="run_a") is None
    blocked = attempt(rt, run="run_a")  # a bound run is still counted correctly afterwards (turn 2)
    assert blocked is not None and blocked.component == "runaway_guard"
    for i in range(3):  # fills the book with bound runs: the next unseen bound run is refused, not restarted at 1
        assert attempt(rt, run=f"run_f{i}") is None
    full = attempt(rt, run="run_new")
    assert full is not None and full.component == "runaway_guard"
    assert attempt(rt) is None  # unbound calls are still admitted


def test_an_older_runtime_keeps_counting_with_hundreds_of_runtimes_alive(world):
    cp, rt = world
    guard_two_turns(cp)
    assert attempt(rt, run="run_old") is None
    others = []
    for _ in range(300):  # more than the old process-wide registry held
        other = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
        other.tool_call("search_docs")  # opens its own bundle (and its own book)
        others.append(other)
    try:
        rt._held.clear()  # the old runtime refreshes its bundle
        blocked = attempt(rt, run="run_old")
        assert blocked is not None and blocked.component == "runaway_guard"  # still turn 2
    finally:
        for o in others:
            o.close()


def test_two_runtime_objects_do_not_share_turn_books(world, monkeypatch):
    cp, rt = world
    guard_two_turns(cp)
    other = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    try:
        assert attempt(rt, run="run_x") is None
        assert attempt(other, run="run_x") is None  # (its own book)
    finally:
        other.close()


def test_the_run_is_in_the_records_of_the_calls_in_scope(world):
    cp, rt = world
    with rt.acting_as(run="run_z"):
        one_call(rt)
        rt.tool_call("search_docs")
    assert {r["run_id"] for _, r in rt._telemetry} == {"run_z"}


def test_conversation_header_rules(world):
    cp, rt = world
    # the scope's conversation reaches the core as X-CC-Conversation
    with rt.acting_as(conversation="conv-1"):
        assert ("X-CC-Conversation", "conv-1") in rt._headers({}, embedded._ACTING.get())
        one_call(rt)
        # an application header equal to the scope's is kept (and not sent twice)
        hdrs = rt._headers({"x-cc-conversation": "conv-1"}, embedded._ACTING.get())
        assert [h for h in hdrs if h[0].lower() == "x-cc-conversation"] == [("x-cc-conversation", "conv-1")]
        call = rt.begin(PATH, {"x-cc-conversation": "conv-1", **HEADERS}, BODY)
        call.close()
        # a different application header is never overridden: the core refuses invalid_conversation
        with pytest.raises(Refused) as e:
            rt.begin(PATH, {"x-cc-conversation": "other", **HEADERS}, BODY)
        assert e.value.code == "invalid_conversation" and e.value.status == 400
    # no scope conversation: the application's header stands alone
    one_call(rt)
    call = rt.begin(PATH, {"x-cc-conversation": "app-conv", **HEADERS}, BODY)
    call.close()


# ---- tool_call ----

def test_tool_call_on_the_warm_path_makes_no_requests(world):
    cp, rt = world
    one_call(rt)
    before = cp.requests()
    ok, no = rt.tool_call("search_docs"), rt.tool_call("delete_repo")
    assert cp.requests() == before
    assert isinstance(ok, ToolVerdict) and (ok.allowed, ok.code, ok.outcome) == (True, "grant", "allowed")
    assert (no.allowed, no.code, no.outcome) == (False, "no_grant", "withheld")
    mcp = rt.tool_call("read", server="files")
    assert mcp.allowed and mcp.code == "unregistered"
    recs = [r for _, r in rt._telemetry if r.get("kind") == "tool_decision"]
    assert [(r["key"], r["outcome"], r["direction"]) for r in recs] == [
        ("search_docs", "allowed", "execute"), ("delete_repo", "withheld", "execute"),
        ("mcp__files__read", "allowed", "execute")]
    # content-free: the key and the verdict, the ids, nothing else
    assert set(recs[0]) <= {"kind", "request_id", "key", "outcome", "reason", "direction", "policy_version", "run_id",
                            "ts", "chain", "asset_id", "chain_failed"}
    assert [r["request_id"] for r in recs] == [ok.request_id, no.request_id, mcp.request_id]


def test_a_cold_tool_call_fetches_the_bundle_once(world):
    cp, rt = world
    assert cp.calls["/api/runtime/policy"] == 0
    assert rt.tool_call("search_docs").allowed
    assert cp.calls["/api/runtime/policy"] == 1
    rt.tool_call("search_docs")
    assert cp.calls["/api/runtime/policy"] == 1


def test_an_invalid_tool_key_is_withheld_and_a_non_string_is_a_type_error(world):
    cp, rt = world
    v = rt.tool_call("not a valid key!")
    assert (v.allowed, v.code) == (False, "invalid_tool")
    with pytest.raises(TypeError):
        rt.tool_call(None)
    with pytest.raises(TypeError):
        rt.tool_call("x", server=3)


def test_tool_call_under_acting_as_uses_that_persons_bundle(world):
    cp, rt = world
    ana, bob = cp.token("ana"), cp.token("bob")
    assert rt.tool_call("search_docs").allowed  # the runtime's own principal
    with rt.acting_as(user_token=ana):
        v = rt.tool_call("search_docs")
        assert (v.allowed, v.code) == (False, "no_grant")
    with rt.acting_as(user_token=bob):
        assert rt.tool_call("search_docs").allowed
    users = {g[0] for g, _ in rt._telemetry if _["kind"] == "tool_decision"}
    assert users == {None, ana, bob}  # each record under its own person's group
    assert cp.calls["/api/runtime/policy"] == 3


def test_tool_call_can_require_a_person(world):
    cp, rt = world
    with pytest.raises(Refused) as e:
        rt.tool_call("search_docs", require_acting=True)
    assert (e.value.code, e.value.status) == ("acting_required", 403)
    assert cp.calls["/api/runtime/policy"] == 0 and not rt._telemetry  # no bundle fetched, nothing decided
    with rt.acting_as(run="run_1"), pytest.raises(Refused):  # a run alone is not a person
        rt.tool_call("search_docs", require_acting=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool, rt.acting_as(user_token=cp.token("bob")):
        with pytest.raises(Refused):  # a pool worker has no context
            pool.submit(lambda: rt.tool_call("search_docs", require_acting=True)).result()
        assert rt.tool_call("search_docs", require_acting=True).allowed
    assert asyncio.run(_acting_async(rt, cp)) == "acting_required"  # (asyncio.run starts a new context: no person)


async def _acting_async(rt, cp):
    try:
        await rt.tool_call_async("search_docs", require_acting=True)
    except Refused as r:
        return r.code
    return "allowed"


def test_tool_call_fails_closed_when_no_verdict_can_be_had(world):
    cp, rt = world
    cp.down = True
    with pytest.raises(Refused) as e:
        rt.tool_call("search_docs")
    assert e.value.code == "policy_unavailable"
    cp.down = False
    cp.placement = "proxy_only"
    with pytest.raises(Refused) as e:
        rt.tool_call("search_docs")
    assert e.value.code == "embedded_not_permitted"
    cp.placement = "proxy_or_embedded"
    cp.sign_seed = "AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA="  # signed by a key nobody published
    with pytest.raises(Refused) as e:
        rt.tool_call("search_docs")
    assert e.value.code == "invalid_bundle"
    assert not [r for _, r in rt._telemetry if r.get("kind") == "tool_decision"]
    cp.sign_seed = None
    assert rt.tool_call("search_docs").allowed  # and it recovers
    rt.close()
    with pytest.raises(Refused) as e:
        rt.tool_call("search_docs")
    assert e.value.code == "policy_unavailable"


def test_a_held_bundle_that_expired_is_not_used(world):
    cp, rt = world
    rt.tool_call("search_docs")
    for h in rt._held.values():
        h.expires = rt._clock() - 1  # expired
    cp.down = True
    with pytest.raises(Refused):
        rt.tool_call("search_docs")


def test_tool_call_async_runs_inline_when_warm_and_off_the_loop_when_cold(world):
    cp, rt = world

    async def go():
        assert not rt.inline_ok(None)
        cold = await rt.tool_call_async("search_docs")
        assert rt.inline_ok(None)
        warm = await rt.tool_call_async("delete_repo")
        return cold, warm

    cold, warm = asyncio.run(go())
    assert cold.allowed and not warm.allowed
    assert cp.calls["/api/runtime/policy"] == 1


def test_tool_records_upload_through_the_existing_uploader(world):
    cp, rt = world
    with rt.acting_as(run="run_up"):
        rt.tool_call("search_docs")
        rt.tool_call("delete_repo")
    rt.close()
    got = [r for r in cp.records if r.get("kind") == "tool_decision"]
    assert sorted((r["key"], r["outcome"]) for r in got) == [("delete_repo", "withheld"), ("search_docs", "allowed")]
    sent = [r for b in cp.batches for r in b["records"] if r.get("kind") == "tool_decision"]
    assert len(sent) == 2 and all(r["direction"] == "execute" and r["run_id"] == "run_up" for r in sent)


# ---- require_acting ----

def test_a_client_requiring_a_person_refuses_without_one_before_anything_else(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(anth(rt, prov), require_acting=True)
    fetched = cp.calls["/api/runtime/policy"]  # (wrap itself reads the proxy URLs from the runtime's bundle)
    for _ in range(2):
        with pytest.raises(Refused) as e:
            send(client)
        assert isinstance(e.value, anthropic.PermissionDeniedError)
        assert (e.value.code, e.value.status, e.value.status_code) == ("acting_required", 403, 403)
        assert e.value.body["error"]["type"] == "permission_error"
    assert prov.requests == [] and cp.calls["/api/runtime/policy"] == fetched  # no bundle fetched for the call
    assert rt.status()["errors"]["acting_required"] == 2


def test_a_person_in_scope_is_let_through(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(anth(rt, prov), require_acting=True)
    with rt.acting_as(user_token=cp.token("ana")):
        assert send(client).id == "msg_1"
        with rt.acting_as(project=None):  # an inner scope without a token keeps the person
            assert send(client).id == "msg_1"
    assert len(prov.requests) == 2
    # a project / run alone is not a person
    with rt.acting_as(project="prj_team", run="run_1"):
        with pytest.raises(Refused) as e:
            send(client)
        assert e.value.code == "acting_required"
    assert len(prov.requests) == 2


def test_openai_clients_refuse_in_the_openai_shape(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(oai(rt, prov), require_acting=True)
    with pytest.raises(Refused) as e:
        client.chat.completions.create(model="gpt-4o-mini", messages=[{"role": "user", "content": "hi"}])
    assert isinstance(e.value, openai.PermissionDeniedError) and e.value.code == "acting_required"
    assert e.value.body["error"]["code"] == "acting_required"
    assert prov.requests == []


def test_async_clients_and_streams_refuse_without_a_person(world):
    cp, rt = world
    g = golden("c02")
    prov = AsyncProvider(g["provider_reply"])
    client = rt.wrap(anth(rt, prov, aio=True), require_acting=True)
    fetched = cp.calls["/api/runtime/policy"]

    async def go(person):
        scope = rt.acting_as(user_token=person) if person else rt.acting_as()
        with scope:
            stream = await client.messages.create(model="claude-sonnet-4-5", max_tokens=5, stream=True,
                                                  messages=[{"role": "user", "content": "hi"}])
            return [e async for e in stream]

    with pytest.raises(Refused) as e:
        asyncio.run(go(None))
    assert e.value.code == "acting_required" and isinstance(e.value, anthropic.PermissionDeniedError)
    assert prov.requests == [] and cp.calls["/api/runtime/policy"] == fetched
    assert asyncio.run(go(cp.token("ana")))  # the person's task is let through
    assert len(prov.requests) == 1

    sprov = Provider(g["provider_reply"])
    sync = rt.wrap(anth(rt, sprov), require_acting=True)
    with pytest.raises(Refused) as e:
        with sync.messages.stream(model="claude-sonnet-4-5", max_tokens=5,
                                  messages=[{"role": "user", "content": "hi"}]) as s:
            list(s)
    assert e.value.code == "acting_required" and sprov.requests == []


def test_a_pool_worker_and_a_bare_thread_have_no_person(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(anth(rt, prov), require_acting=True)
    ana = cp.token("ana")

    def attempt_call():
        try:
            send(client)
            return "sent"
        except Refused as r:
            return r.code

    with rt.acting_as(user_token=ana):
        assert attempt_call() == "sent"  # control: this thread has the person
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(attempt_call).result() == "acting_required"
            # the same pool with the context carried explicitly is the caller's choice and is allowed
            ctx = contextvars.copy_context()
            assert pool.submit(ctx.run, attempt_call).result() == "sent"
        seen: list = []
        t = threading.Thread(target=lambda: seen.append(attempt_call()))
        t.start()
        t.join()
        assert seen == ["acting_required"]
        loop_seen: list = []

        async def in_new_loop():
            loop_seen.append(attempt_call())

        def run_loop():  # a fresh event loop in a bare thread: no context either
            asyncio.run(in_new_loop())

        t = threading.Thread(target=run_loop)
        t.start()
        t.join()
        assert loop_seen == ["acting_required"]
    assert len(prov.requests) == 2  # exactly the two sends that had the person


def test_require_acting_is_kept_by_derived_clients_and_cannot_be_cleared(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(anth(rt, prov), require_acting=True)
    derived = client.with_options(max_retries=0)
    with pytest.raises(Refused) as e:
        send(derived)
    assert e.value.code == "acting_required"
    rt.wrap(client)  # wrapping again without the flag cannot loosen it
    rt.wrap(client, require_acting=False)
    with pytest.raises(Refused):
        send(client)
    assert prov.requests == []
    # and the flag can be added to a client wrapped without it
    plain = rt.wrap(anth(rt, prov))
    assert send(plain).id == "msg_1"
    rt.wrap(plain, require_acting=True)
    with pytest.raises(Refused):
        send(plain)
    assert len(prov.requests) == 1


def test_without_require_acting_nothing_changes(world):
    cp, rt = world
    prov = Provider()
    client = rt.wrap(anth(rt, prov))
    assert send(client).id == "msg_1"
    with rt.acting_as(user_token=cp.token("ana")):
        assert send(client).id == "msg_1"


# ---- governed_http ----

def raw_anthropic(g: dict, base=ANTH_URL):
    return {"url": f"{base}/v1/messages", "content": json.dumps(g["request"]),
            "headers": {"content-type": "application/json", "x-api-key": "sk-ant-test",
                        "anthropic-version": "2023-06-01", **dict(g["headers"])}}


def raw_openai(g: dict, base=OPENAI_URL):
    return {"url": f"{base}/chat/completions", "content": json.dumps(g["request"]),
            "headers": {"content-type": "application/json", "authorization": "Bearer sk-test", **dict(g["headers"])}}


def kwargs(g: dict, known: set) -> dict:
    req = g["request"]
    kw = {k: v for k, v in req.items() if k in known}
    extra = {k: v for k, v in req.items() if k not in known}
    if extra:
        kw["extra_body"] = extra
    if g["headers"]:
        kw["extra_headers"] = dict(g["headers"])
    return kw


@pytest.fixture
def twin(monkeypatch):
    """Two identical worlds: one request goes through a wrapped SDK client, the same through `governed_http`."""
    monkeypatch.setenv("CC_VAULT_KEY", VAULT)
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(GOLDENS / WORLD["config"]["lexicon"]))
    out = []
    for _ in range(2):
        cp = PersonCP()
        cp.bundle_body = {"workspace_name": "Finance", "proxy_urls": [PROXY_URL]}
        out.append((cp, Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)))
    yield out
    for _, rt in out:
        rt.close()


@pytest.mark.parametrize("gid,family", [("c01", "anthropic"), ("c03", "anthropic"), ("c13", "anthropic"),
                                        ("e02", "anthropic"), ("c07", "openai"), ("c14", "openai")])
def test_governed_http_decides_exactly_as_a_wrapped_sdk_client(twin, gid, family):
    (cp1, rt1), (cp2, rt2) = twin
    g = golden(gid)
    sdk_prov, http_prov = Provider(g.get("provider_reply")), Provider(g.get("provider_reply"))
    anthropic_family = family == "anthropic"
    mk = anth if anthropic_family else oai
    client = rt1.wrap(mk(rt1, sdk_prov, max_retries=0))
    try:
        method = client.messages if anthropic_family else client.chat.completions
        method.with_raw_response.create(**kwargs(g, ANTH_KW if anthropic_family else OPENAI_KW))
        sdk_status = 200
    except Refused as r:
        sdk_status, sdk_body = r.status, r.body
    http = rt2.governed_http(family, transport=HX.MockTransport(http_prov))
    resp = http.post(**(raw_anthropic(g) if anthropic_family else raw_openai(g)))
    # the same decisions, the same bytes to the provider, the same answer to the caller
    assert decisions(rt1) == decisions(rt2) != []
    assert [r["body"] for r in sdk_prov.requests] == [r["body"] for r in http_prov.requests]
    expected = g["expect"]["client_reply"]
    assert resp.status_code == expected["status"]
    assert named_request_id(resp.json()) == expected["body"]
    if sdk_status != 200:  # a refusal comes back as the refusal response, never raised
        assert not http_prov.requests and resp.status_code == sdk_status and named_request_id(resp.json()) == named_request_id(sdk_body)
        assert resp.headers["x-should-retry"] == "false"


def test_governed_http_streams_and_async(twin):
    (cp1, rt1), (cp2, rt2) = twin
    g = golden("c02")
    prov = Provider(g["provider_reply"])
    http = rt1.governed_http("anthropic", transport=HX.MockTransport(prov))
    raw = raw_anthropic(g)
    with http.stream("POST", raw.pop("url"), **raw) as r:
        frames = r.read()
    assert [f["event"] for f in _frames(frames)] == [f["event"] for f in g["expect"]["client_reply"]["body"]]
    assert decisions(rt1)

    aprov = AsyncProvider(g2 := golden("c01")["provider_reply"])
    ahttp = rt2.governed_http("anthropic", True, transport=HX.MockTransport(aprov))

    async def go():
        return await ahttp.post(**raw_anthropic(golden("c01")))

    assert isinstance(ahttp, HX.AsyncClient)
    assert asyncio.run(go()).json() == golden("c01")["expect"]["client_reply"]["body"]
    assert g2 and decisions(rt2)


def _frames(raw: bytes) -> list:
    out = []
    for block in raw.decode().replace("\r\n", "\n").split("\n\n"):
        if block.strip():
            ev = [ln[6:].strip() for ln in block.split("\n") if ln.startswith("event:")]
            out.append({"event": ev[0] if ev else None})
    return out


def test_governed_http_refuses_what_the_core_refuses_and_a_proxy_target(world):
    cp, rt = world
    prov = Provider()
    http = rt.governed_http("anthropic", transport=HX.MockTransport(prov))
    resp = http.post(f"{PROXY_URL}/v1/messages", content=BODY, headers={"content-type": "application/json"})
    assert resp.status_code == 400 and resp.json()["error"]["message"].endswith("(embedded_behind_proxy).")
    resp = http.post(f"{ANTH_URL}/v1/unknown", content=BODY)
    assert resp.status_code >= 400 and prov.requests == []
    cp.down = True
    rt._held.clear()
    resp = http.post(f"{ANTH_URL}/v1/messages", content=BODY)
    assert resp.status_code == 503 and prov.requests == []


def test_governed_http_require_acting_and_family(world):
    cp, rt = world
    prov = Provider()
    http = rt.governed_http("anthropic", require_acting=True, transport=HX.MockTransport(prov))
    resp = http.post(f"{ANTH_URL}/v1/messages", content=BODY)
    assert resp.status_code == 403 and resp.json()["error"]["type"] == "permission_error"
    assert prov.requests == [] and cp.calls["/api/runtime/policy"] == 0  # a governed_http client fetches nothing
    with rt.acting_as(user_token=cp.token("ana")):
        assert http.post(f"{ANTH_URL}/v1/messages", content=BODY).status_code == 200
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool, rt.acting_as(user_token=cp.token("ana")):
        assert pool.submit(lambda: http.post(f"{ANTH_URL}/v1/messages", content=BODY).status_code).result() == 403
    assert len(prov.requests) == 1
    with pytest.raises(ValueError):
        rt.governed_http("bedrock")


# ---- the conversation id's key ----

def test_the_conversation_id_is_keyed_by_a_key_derived_from_the_vault_key(world):
    blake3 = pytest.importorskip("blake3")
    cp, rt = world
    one_call(rt)
    held = rt._bundle(embedded._ACTING.get())
    got = held.runtime.conversation_id("langgraph", "t-1")
    material = bytes.fromhex(VAULT)
    derived = blake3.blake3(material, derive_key_context="context-compiler conversation-id v1").digest()
    want = "fw" + blake3.blake3(b"langgraph\0t-1", key=derived).hexdigest()[:30]
    assert got == want == CONVERSATION_VECTOR
    # never the vault key itself (that was the construction before the carried ruling)
    direct = "fw" + blake3.blake3(b"langgraph\0t-1", key=material).hexdigest()[:30]
    assert got != direct
