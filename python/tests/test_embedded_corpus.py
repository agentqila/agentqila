"""Corpus parity across placements (plan 2026-10-22-c3-r3-embedded-sdk Task 12): the 26 golden entries
(data/embedded_golden/proxy.json: the gateway corpus plus e01-e06) through the proxy, embedded Python and embedded
Node, all held to the same answers:

- the `decision_summary` bytes are the proxy's (exact text);
- a refused entry never reaches the provider, in any placement;
- the forwarded body is the proxy's with compression off (the proxy's compiler adds a trailing newline to a user
  message string it compresses; with Python's compression on at the bundle's level the summary is still the proxy's);
- the client gets the proxy's reply (refusal bodies compared as parsed JSON: the key order differs by design);
- usage is recorded once per served entry with the provider's tokens, nothing for a refusal or a provider failure.

In this process (no database): embedded Python, sync and async (streams where the entry streams), on the real SDKs
over a fake transport against the fake control plane, one runtime per entry with the entry's setup (c15: an exhausted
budget, c16: the blocking guard rule); compression on; the Node binding's secret guard (JSON text) against the
Python binding's on a grid of inputs.

With Postgres (`test_three_placements_on_postgres`, this file run as a script with `--pg`, in its own process: the
golden moderation lexicon loads once per process): each placement on its own scratch database with the goldens'
world, in corpus order, c15 under a real exhausted budget and c16 under a stored blocking guard rule:
  proxy   proxy/cc_proxy.py live (embedded_golden.record), byte-identical to the stored goldens;
  python  the real SDK clients wrapped by `Runtime` against the real dashboard routes (in-process TestClient);
  node    sdk/nodejs/test/corpus-placement.js (real SDK clients, `Runtime`) against the same routes over loopback HTTP.
Then: every placement's summaries stored once per request (cc_trace_steps), byte-equal to the proxy's, the
decision_summary step written last; the usage rows (tokens) equal and the ledger moved by exactly the corpus's AQ price
once per placement; the cost page (`cost_api.workspace_cost`) and run count equal in all three placements (the proxy
runs OpenAI chat calls too, C3 R3 CT17: nothing is on the org page's unattributed row); the prompt markers in 0
uploaded bytes and 0 stored columns."""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import httpx
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":  # run as a script: the package and the test helpers on the path, as under pytest
    sys.path[:0] = [str(HERE.parent), str(HERE)]

anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

import embedded_golden as eg  # noqa: E402
import test_embedded_clients as tec  # noqa: E402
from _scratch_pg import POSTGRES_DSN  # noqa: E402
from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import budgets  # noqa: E402
from context_compiler import embedded_core as ec  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402

ROOT = HERE.parents[1]
NODE_DIR = ROOT / "sdk" / "nodejs"
FIXTURES = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
WORLD = json.loads((FIXTURES / "world.json").read_text(encoding="utf-8"))
GOLDEN = eg.load()
BY_ID = {g["id"]: g for g in GOLDEN["entries"]}
IDS = list(BY_ID)
SERVED = [gid for gid in IDS if BY_ID[gid]["forwarded_body"] is not None]
#: What a prompt or reply carries and an upload must never: the corpus marker, the corpus texts, the vault entry's
#: e-mail and the moderation markers.
MARKERS = ("[corpus:", "Summarise the release notes", "Review the attached codebase", "alice@example.com",
           eg.MOD_WARN_TEXT, eg.FLOOR_TEXT, eg.SECRET, eg.INJECTION_TEXT, "Describe this picture", "Platform handbook",
           "src/service/module_", "cat part")
#: The entries whose compressed body (compression on, O2) the proxy and embedded do not write the same bytes for,
#: each with the reason. Empty: C3 R3 CT30 compares the proxy on the summary only, but the corpus has held embedded to
#: the proxy's bytes since the OpenAI compression task, and Task 15 keeps that for every served entry. An entry named
#: here must say why (checkpoint pins, prefetch or dedup, which the proxy has and the embedded walker does not).
PROXY_BYTES_DIFFER: dict = {}
#: Where a world differs from the default one, by entry (c15: an exhausted budget, c16 and e18: the blocking guard rule).
SEGMENT_SETUP = {"c15": "budget", "c16": "guard", "e18": "guard", "r15": "responses", "r16": "responses",
                 "r18": "guard"}
#: The Responses create body keys the openai SDK takes as arguments (the rest goes as `extra_body`).
RESP_KW = {"model", "input", "instructions", "stream", "tools", "tool_choice", "previous_response_id", "store",
           "background", "metadata"}


def fixture(gid: str) -> dict:
    """The runtime fixture of a golden (crates/cc-embed/tests/runtime, scripts/goldens_to_fixtures.py): the request,
    the provider's reply, the setup, the forwarded body with compression off."""
    return json.loads((FIXTURES / f"{gid}.json").read_text(encoding="utf-8"))


def placeholders(text: str, real: dict) -> str:
    """`text` with the database's ids and this period written as the goldens write them."""
    for name, value in real.items():
        text = text.replace(value, name)
    period = budgets.period_of(time.time())
    end = time.strftime("%Y-%m-%d", time.gmtime(period["end_s"]))
    return text.replace(end, "<period_end>").replace(period["key"], "<period>")


def renamed(value, real: dict):
    return json.loads(placeholders(json.dumps(value), real))


# ---- one entry through embedded Python ----

class _RawPost:
    """A raw `client.post` answer shaped like the SDK's `with_raw_response` one."""

    def __init__(self, response):
        self.http_response = response


def _client(rt, family: str, prov, aio: bool):
    make = tec.anth if family == "anthropic" else tec.oai
    return make(rt, prov, aio=aio, max_retries=0)


def _kwargs(gid: str, real: dict, request: dict = None) -> dict:
    """The SDK call's keyword arguments for golden `gid` (or for `request`, an earlier turn of it)."""
    fx = fixture(gid)
    g = {"request": request or fx["request"], "headers": [[k, real.get(v, v)] for k, v in fx["headers"]]}
    known = {"anthropic": tec.ANTH_KW, "openai_responses": RESP_KW}.get(fx["family"], tec.OPENAI_KW)
    return tec.kwargs(g, known)


def want_summaries(gid: str) -> list:
    """The decision summaries the proxy stored for golden `gid`, in order: its earlier turns', then its own."""
    g = BY_ID[gid]
    # a stored-response call (r21, a retrieve) writes no summary, as the proxy
    return [t["decision_summary"] for t in g.get("earlier", ())] + ([g["decision_summary"]] if g["decision_summary"] else [])


def want_charges(gid: str) -> int:
    """How many usage records the proxy's budget book took for golden `gid` (its earlier turns' included)."""
    g = BY_ID[gid]
    return sum(1 for t in g.get("earlier", ()) if t["charged"]) + (1 if g["charged"] else 0)


def _failure(e: Exception) -> dict:
    out = {"status": e.status_code, "body": json.loads(e.response.content)}
    if isinstance(e, Refused):
        out["refused"] = {"status": e.status, "component": e.component, "code": e.code}
    return out


def run_python(rt, gid: str, aio: bool = False, real: dict = None) -> dict:
    """Send golden `gid` through a client wrapped by `rt` (sync or async; a stream when the entry streams) against a
    provider replaying the golden's reply. `{status, body (JSON or SSE frames), refused?, provider: [bodies]}`."""
    real = real or {}
    fx = fixture(gid)
    prov = (tec.AsyncProvider if aio else tec.Provider)()
    client = _client(rt, fx["family"], prov, aio)
    responses = fx["family"] == "openai_responses"
    api = client.messages if fx["family"] == "anthropic" else client.responses if responses else client.chat.completions
    retrieve = responses and fx["request"] is None  # r21: GET /v1/responses/{id}
    if retrieve:
        kw = {"extra_headers": {k: real.get(v, v) for k, v in fx["headers"]}} if fx["headers"] else {}
    else:
        kw = _kwargs(gid, real)
    stream = bool((fx["request"] or {}).get("stream"))
    # the SDK method of the entry's route (Responses: create, the `compact` subpath, a retrieve)
    method = ("retrieve" if retrieve else "compact" if fx["route"].endswith("/compact") else "create")
    args = (fx["route"].rsplit("/", 1)[1],) if retrieve else ()
    # a path the SDK has no method for (r13, an unsupported subpath): a raw POST of the body to that route
    raw_post = responses and not retrieve and method == "create" and fx["route"] != "/v1/responses"
    earlier = fx.get("earlier", ())  # the turns of the same conversation sent first (e24), on the same runtime

    def start_main() -> None:
        if fx["provider_reply"] is not None:
            prov.reply = fx["provider_reply"]

    def whole(raw) -> dict:
        return {"status": raw.http_response.status_code, "body": json.loads(raw.http_response.content)}

    async def go_async() -> dict:
        for turn in earlier:
            prov.reply = turn["provider_reply"]
            await api.with_raw_response.create(**_kwargs(gid, real, turn["request"]))
        start_main()
        if stream:
            async with api.with_streaming_response.create(**kw) as resp:
                return {"status": resp.status_code, "body": tec.parse_sse(await resp.read())}
        if raw_post:
            return whole(_RawPost(await client.post(fx["route"], body=fx["request"], cast_to=httpx.Response)))
        return whole(await getattr(api.with_raw_response, method)(*args, **kw))

    def go() -> dict:
        for turn in earlier:
            prov.reply = turn["provider_reply"]
            api.with_raw_response.create(**_kwargs(gid, real, turn["request"]))
        start_main()
        if stream:
            with api.with_streaming_response.create(**kw) as resp:
                return {"status": resp.status_code, "body": tec.parse_sse(resp.read())}
        if raw_post:
            return whole(_RawPost(client.post(fx["route"], body=fx["request"], cast_to=httpx.Response)))
        return whole(getattr(api.with_raw_response, method)(*args, **kw))

    try:
        out = asyncio.run(go_async()) if aio else go()
    except (anthropic.APIStatusError, openai.APIStatusError) as e:
        out = _failure(e)
    # a retrieve (r21) sends no body: the goldens record its forwarded body as ""
    out["provider"] = [r["body"] if r["body"] is not None else "" for r in prov.requests[len(earlier):]]  # the entry's own request, not its earlier turns
    return out


@contextlib.contextmanager
def spy_closes():
    """Every call's `close` answer (decision_summary text, records), in order."""
    seen: list = []
    orig = ec.Call.close

    def close(self):
        out = orig(self)
        seen.append(out)
        return out

    ec.Call.close = close
    try:
        yield seen
    finally:
        ec.Call.close = orig


def check_entry(gid: str, out: dict, closes: list, real: dict = None, where: str = "", forwarded: bool = True) -> None:
    """One placement's answer for golden `gid` against the proxy's (`closes`: this entry's call closes).
    `forwarded=False`: compression is on, so the forwarded body is not the compression-off fixture's (it is compared
    across placements by the caller)."""
    real = real or {}
    g, fx = BY_ID[gid], fixture(gid)
    at = f"{where} {gid}"
    summaries = [placeholders(c["decision_summary"], real) for c in closes if c.get("decision_summary")]
    assert summaries == want_summaries(gid), (at, summaries, out.get("status"), str(out.get("body"))[:400])
    assert out["status"] == g["client_reply"]["status"], (at, out["status"])
    body = renamed(out["body"], real)
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict) and err.get("request_id"):  # a refusal names its own call: random, so named as the goldens do
        err["request_id"] = "<request_id>"
    assert body == g["client_reply"]["body"], at
    usage = [r for c in closes for r in c["records"] if r.get("kind") == "usage"]
    if g["refused"] is not None:
        assert out["provider"] == [], (at, "a refused entry reached the provider")
        assert out["refused"]["status"] == g["refused"]["status"], at
        assert out["refused"]["component"] == g["refused"]["component"], at
        if g["refused"]["code"]:
            assert out["refused"]["code"] == g["refused"]["code"], at
        assert usage == [], at
        return
    assert "refused" not in out, at
    assert len(out["provider"]) == 1, at
    if forwarded:
        assert [renamed(b, real) for b in out["provider"]] == [fx["expect"]["forwarded_body"]], at
    assert len(usage) == want_charges(gid), (at, usage)


def provider_usage(gid: str) -> dict:
    """The tokens the provider reported for golden `gid`, as a usage record names them."""
    body = fixture(gid)["provider_reply"]["body"]
    if isinstance(body, dict):
        u = body["usage"]
    else:
        u = {}
        for f in body:
            d = f["data"] if isinstance(f["data"], dict) else {}
            for part in (d.get("usage"), (d.get("message") or {}).get("usage"), (d.get("response") or {}).get("usage")):
                u.update(part or {})
    if "prompt_tokens" in u:
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return {"input_tokens": u["prompt_tokens"] - cached, "cache_read_tokens": cached,
                "output_tokens": u["completion_tokens"]}
    if "input_tokens_details" in u:  # Responses: input_tokens includes the cached part
        cached = (u.get("input_tokens_details") or {}).get("cached_tokens") or 0
        return {"input_tokens": u["input_tokens"] - cached, "cache_read_tokens": cached,
                "output_tokens": u.get("output_tokens", 0)}
    return {"input_tokens": u.get("input_tokens", 0), "cache_read_tokens": u.get("cache_read_input_tokens") or 0,
            "output_tokens": u.get("output_tokens", 0)}


# ---- in this process: embedded Python on the fake control plane ----

@pytest.fixture
def lexicon(monkeypatch):
    monkeypatch.setenv("CC_VAULT_KEY", WORLD["config"]["vault_key"])
    monkeypatch.setenv("CC_MODERATION_LEXICON", str(FIXTURES / WORLD["config"]["lexicon"]))


def fake_runtime(gid: str, compression_level: int = 0) -> tuple:
    """A fake control plane serving the golden world with `gid`'s setup, and a runtime on it."""
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance"}
    cp.compression_level = compression_level
    setup = fixture(gid)["setup"]
    if "lease" in setup:
        lease = setup["lease"]
        cp.budget = {"limit_micros": lease["limit_micros"], "warn_pct": lease["warn_pct"], "enforce": lease["enforce"]}
        cp.spent_micros = lease["spent_snapshot_micros"]
    if "guard_rules" in setup:
        cp.bundle_body["guard"] = {"rules": setup["guard_rules"], "fail": "open"}
    if "responses" in setup:  # r15 / r16: the workspace's Responses API policy
        cp.bundle_body["responses"] = setup["responses"]
    return cp, Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)


def test_the_fixtures_are_the_proxy_goldens():
    for gid in IDS:
        g, exp = BY_ID[gid], fixture(gid)["expect"]
        assert exp["decision_summary"] == g["decision_summary"], gid
        assert exp["client_reply"] == g["client_reply"] and exp["refused"] == g["refused"], gid
        assert (exp["forwarded_body"] is None) == (g["forwarded_body"] is None), gid
    # one golden per corpus entry and per EXTRA entry (68: the 20 of the gateway corpus, e01-e25, r01-r23); the ones that never
    # reach the provider are the ones the corpus says refuse
    every = eg.entries()
    assert IDS == [e["id"] for e in every], "the goldens are not re-recorded for the current EXTRA entries"
    assert len(IDS) == len(every) == 68
    assert set(IDS) - set(SERVED) == {e["id"] for e in every if not e["reaches_provider"]}
    assert {"c13", "c14", "c15", "c16", "e02", "e08", "e18"} <= set(IDS) - set(SERVED)
    assert {"r11", "r12", "r13", "r15", "r17", "r18"} == {g for g in set(IDS) - set(SERVED) if g.startswith("r")}


@pytest.mark.parametrize("aio", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("gid", IDS)
def test_embedded_python_answers_as_the_proxy(lexicon, gid, aio):
    cp, rt = fake_runtime(gid)
    with spy_closes() as closes:
        out = run_python(rt, gid, aio=aio)
    check_entry(gid, out, closes, where="python " + ("async" if aio else "sync"))
    usage = [r for c in closes for r in c["records"] if r.get("kind") == "usage"]
    if usage:
        want = provider_usage(gid)
        assert {k: usage[-1].get(k, 0) for k in want} == want, gid  # the last: an earlier turn's has its own reply
    rt.close()
    uploaded = json.dumps([b["records"] for b in cp.batches])
    assert [m for m in MARKERS if m in uploaded] == [], gid
    assert sum(1 for r in cp.records if r.get("kind") == "usage") == len(usage), gid  # uploaded once
    assert not [r for r in cp.records if r.get("kind") == "step" and r.get("component") == "decision_summary"]


@pytest.mark.parametrize("gid", IDS)
def test_with_compression_the_summary_is_still_the_proxys(lexicon, gid):
    """Both families (C3 R3 CT21: Python embedded compresses Anthropic messages and OpenAI chat through the Rust
    walker): the summary is the proxy's, and a served entry reaches the provider with the proxy's compressed body."""
    cp, rt = fake_runtime(gid, compression_level=2)
    with spy_closes() as closes:
        out = run_python(rt, gid)
    summaries = [c["decision_summary"] for c in closes if c.get("decision_summary")]
    assert summaries == want_summaries(gid), gid
    assert out["status"] == BY_ID[gid]["client_reply"]["status"], gid
    if BY_ID[gid]["refused"] is not None:
        assert out["provider"] == []
    else:
        if gid not in PROXY_BYTES_DIFFER:
            assert out["provider"] == [BY_ID[gid]["forwarded_body"]], (gid, "the proxy's compressed body")
    rt.close()


NODE_COMPRESSED = r"""
const fs = require('node:fs')
const path = require('node:path')
const { FakeControlPlane, GOLDENS } = require('./test/fake-control-plane')
const { golden } = require('./test/fake-provider')
const { runEntry } = require('./test/corpus-placement')
const { Runtime } = require('./embedded')
;(async () => {
  const { ids, level } = JSON.parse(fs.readFileSync(0, 'utf8'))
  const world = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
  const environ = { CC_VAULT_KEY: world.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, world.config.lexicon) }
  const out = {}
  for (const gid of ids) {
    const cp = new FakeControlPlane()
    cp.bundleBody = { workspace_name: 'Finance', compression_level: level }
    const setup = golden(gid).setup
    if (setup.guard_rules) cp.bundleBody.guard = { rules: setup.guard_rules, fail: 'open' }
    if (setup.responses) cp.bundleBody.responses = setup.responses
    const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ })
    out[gid] = (await runEntry(rt, gid)).provider
    await rt.close()
  }
  process.stdout.write(JSON.stringify(out))
})()
"""


def test_compression_node_forwards_the_bytes_python_forwards(lexicon):
    """M7: with compression on (O2), every served entry reaches the provider with the same bytes from Node embedded
    and Python embedded (and both are the proxy's compressed body). No database: the fake control plane."""
    node = _node()
    r = subprocess.run([node, "-e", NODE_COMPRESSED], cwd=NODE_DIR, input=json.dumps({"ids": SERVED, "level": 2}),
                       capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    node_out = json.loads(r.stdout)
    assert set(node_out) == set(SERVED)
    changed = 0
    for gid in SERVED:
        cp, rt = fake_runtime(gid, compression_level=2)
        py = run_python(rt, gid)["provider"]
        rt.close()
        assert node_out[gid] == py, gid
        if gid not in PROXY_BYTES_DIFFER:
            assert node_out[gid] == [BY_ID[gid]["forwarded_body"]], gid
        changed += node_out[gid] != [fixture(gid)["expect"]["forwarded_body"]]
    # compression changed these: the older entries' compiler newline and, since Task 15, TOON, a folded diff, a sampled
    # table and a folded document
    assert changed >= 5, "compression changed some bodies"
    if "e19" in BY_ID:  # once the goldens are re-recorded (test_the_goldens_are_rerecorded_for_every_entry)
        assert {"e19", "e21", "e22", "e23"} <= set(SERVED)
        for g in ("e19", "e21", "e22", "e23"):
            assert node_out[g] != [fixture(g)["expect"]["forwarded_body"]], (g, "the type passes did not rewrite the bytes")


#: The served Responses create entries of the corpus (C3 R4 Task 13: the real r01-r23 in place of Task 11's stand-ins).
#: The vault entries (r05, r06) mint a token per placement (each fake world its own vault): they are compared with the
#: token written as one placeholder (`_vault_normal`), after checking the e-mail never leaves in clear.
RESPONSES_CREATE = [gid for gid in SERVED if BY_ID[gid]["family"] == "openai_responses"
                    and BY_ID[gid]["request"]["route"] == "/v1/responses"]
VAULT_EMAIL = "alice@example.com"


def _vault_normal(text: str) -> str:
    """`text` with each e-mail-shaped vault token written `<vault>` (the real e-mail must not be in it)."""
    import re
    assert VAULT_EMAIL not in text, "the e-mail left in clear"
    return re.sub(r"[a-z]{5}@[a-z]{7}\.[a-z]{3}", "<vault>", text)


def _responses_bodies() -> list:
    """The client bodies of the served Responses create entries (r01-r23, in corpus order)."""
    return [BY_ID[gid]["request"]["body"] for gid in RESPONSES_CREATE]


NODE_RESPONSES = r"""
const { FakeControlPlane } = require('./test/fake-control-plane')
const { Runtime } = require('./embedded')
;(async () => {
  const bodies = JSON.parse(require('node:fs').readFileSync(0, 'utf8'))
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', compression_level: 2 }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: {} })
  const out = []
  for (const b of bodies) {
    const call = await rt.begin('/v1/responses', [['content-type', 'application/json']], Buffer.from(JSON.stringify(b)))
    out.push(Buffer.from(call.body).toString('utf8'))
    call.close()
  }
  await rt.close()
  process.stdout.write(JSON.stringify(out))
})()
"""


def test_compression_responses_node_forwards_the_bytes_python_forwards():
    """C3 R4 RA39 (M5 style, on the corpus since Task 13): every served Responses create entry reaches the provider
    with the same bytes from Node embedded, Python embedded and the Rust body compressor, at O2, and those are the
    proxy's compressed body (its recorded forwarded body)."""
    node = _node()
    bodies = _responses_bodies()
    assert len(bodies) == 15 and "r19" in RESPONSES_CREATE and "r14" in RESPONSES_CREATE
    r = subprocess.run([node, "-e", NODE_RESPONSES], cwd=NODE_DIR, input=json.dumps(bodies), capture_output=True,
                       text=True, encoding="utf-8", timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    node_out = json.loads(r.stdout)
    cp = FakeControlPlane()
    cp.bundle_body = {"workspace_name": "Finance"}
    cp.compression_level = 2
    rt = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, background=False)
    changed = []
    for gid, body, node_body in zip(RESPONSES_CREATE, bodies, node_out):
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        call = rt.begin("/v1/responses", {"content-type": "application/json"}, raw)
        py = bytes(call.body)
        call.close()
        if gid in ("r05", "r06"):
            assert _vault_normal(node_body) == _vault_normal(py.decode("utf-8")), gid
            assert "<vault>" in _vault_normal(node_body), (gid, "a vault token was minted")
            continue
        assert node_body == py.decode("utf-8"), gid
        if py != raw:
            changed.append(gid)
        # the proxy's bytes, where only compression touched the body (no guard, vault or workspace policy edit)
        if gid in ("r01", "r02", "r14", "r19", "r22"):
            assert json.loads(py) == BY_ID[gid]["forwarded_body"], (gid, "the proxy's compressed body")
    rt.close()
    assert "r19" in changed, "the JSON function_call_output was compressed to TOON"
    cont = json.loads(node_out[RESPONSES_CREATE.index("r14")])
    assert cont["previous_response_id"] == BY_ID["r14"]["request"]["body"]["previous_response_id"]
    assert set(cont) == set(BY_ID["r14"]["request"]["body"]), "a continuation resends no history"


# ---- the Node binding's secret guard (JSON text) against the Python binding's ----

def _guard_grid() -> dict:
    triggers = [None, [], [["secrets", "block"]], [["secrets", "warn"]], [["secrets", "redact"]], [["pii", "redact"]],
                [["secrets", "redact"], ["pii", "redact"]], [["custom_rule", "block"]], [["custom_rule", "warn"]]]
    on = [None, "block", "warn", "pass", "redact", "odd"]
    types = [[], ["aws_key"], ["aws_key", "github_token"]]
    return {
        "decide": [[t, p, n, o] for t in triggers for p in (True, False) for n in (0, 1, 3) for o in on],
        "fail_strict": [[n, o] for n in (0, 1, 2) for o in on],
        "outcome": [[b, r, n, a, ty] for b in (True, False) for r in ("", "secrets", "custom_rule")
                    for n in (0, 1, 4) for a in ("", "block", "warn", "redact", "pass") for ty in types],
        "pii_outcome": [[n, r] for n in (0, 1, 5) for r in (True, False)],
        "reply_finding": [[a, n, ty] for a in ("", "block", "warn", "redact", "pass") for n in (0, 1, 3)
                          for ty in types],
    }


def _python_guard(grid: dict) -> dict:
    from context_compiler import _core
    decide = [dict(_core.secret_guard_decide(None if t is None else [tuple(x) for x in t], p, n, o))
              for t, p, n, o in grid["decide"]]
    markers = sorted({d["marker"] for d in decide if d["marker"]})
    return {
        "decide": decide,
        "fail_strict": [dict(_core.secret_guard_fail_strict(n, o)) for n, o in grid["fail_strict"]],
        "outcome": [list(_core.secret_guard_outcome(*a)) for a in grid["outcome"]],
        "pii_outcome": [list(_core.secret_guard_pii_outcome(*a)) for a in grid["pii_outcome"]],
        "reply_finding": [None if f is None else {"count": f[0], "types": list(f[1])}
                          for f in (_core.secret_guard_reply_finding(*a) for a in grid["reply_finding"])],
        "reply_blocked": [[t, _core.secret_guard_reply_blocked(t)]
                          for t in markers + ["", "plain reply text", "[REDACTED]", markers[0][:5] if markers else "x"]],
    }


NODE_GUARD = r"""
const { loadNative } = require('./catalog')
const n = loadNative()
const job = JSON.parse(require('fs').readFileSync(0, 'utf8'))
const j = (s) => JSON.parse(s)
const strip = ({ ok, ...rest }) => { if (ok !== true) throw new Error('not ok'); return rest }
const out = {
  decide: job.grid.decide.map(([t, p, c, o]) => strip(j(n.secretGuardDecide(JSON.stringify(t), p, c, o ?? undefined)))),
  fail_strict: job.grid.fail_strict.map(([c, o]) => strip(j(n.secretGuardFailStrict(c, o ?? undefined)))),
  outcome: job.grid.outcome.map(([b, r, c, a, ty]) => { const v = strip(j(n.secretGuardOutcome(b, r, c, a, JSON.stringify(ty)))); return [v.action, v.decision] }),
  pii_outcome: job.grid.pii_outcome.map(([c, r]) => { const v = strip(j(n.secretGuardPiiOutcome(c, r))); return [v.action, v.decision] }),
  reply_finding: job.grid.reply_finding.map(([a, c, ty]) => strip(j(n.secretGuardReplyFinding(a, c, JSON.stringify(ty)))).finding),
  reply_blocked: job.texts.map((t) => [t, n.secretGuardReplyBlocked(t)]),
  bad: [n.secretGuardDecide('{', true, 0), n.secretGuardDecide('[["x"]]', true, 0), n.secretGuardOutcome(true, 'r', 1, 'block', 'nope')].map(j),
}
process.stdout.write(JSON.stringify(out))
"""


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    if not any((NODE_DIR / "native").glob("cc_rules.*.node")):
        pytest.skip("the Node native addon is not built (npm run build:native)")
    if not (NODE_DIR / "node_modules" / "@anthropic-ai" / "sdk").is_dir():
        pytest.skip("the Node SDK dependencies are not installed (npm ci in sdk/nodejs)")
    return node


def test_the_node_secret_guard_answers_as_the_python_one():
    """The proxy decides with the Python binding; a Node host has the same functions over JSON text."""
    node = _node()
    grid = _guard_grid()
    want = _python_guard(grid)
    texts = [t for t, _ in want["reply_blocked"]]
    r = subprocess.run([node, "-e", NODE_GUARD], cwd=NODE_DIR, input=json.dumps({"grid": grid, "texts": texts}),
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    got = json.loads(r.stdout)
    for k in ("decide", "fail_strict", "outcome", "pii_outcome", "reply_finding", "reply_blocked"):
        assert len(got[k]) == len(want[k]), k
        for i, (a, b) in enumerate(zip(got[k], want[k])):
            assert a == b, (k, i, grid.get(k, texts)[i] if k != "reply_blocked" else texts[i], a, b)
    assert any(d["blocked"] for d in want["decide"]) and any(d["marker"] for d in want["decide"])
    assert all(b == {"ok": False, "error": "invalid_request"} for b in got["bad"])


# ---- with Postgres: the three placements on the real control plane, each on its own database ----

def _sql(dsn: str, q: str, args=()) -> list:
    import psycopg
    with psycopg.connect(dsn) as conn:
        cur = conn.execute(q, args)
        return cur.fetchall() if cur.description else []


def _write(dsn: str, fn):
    import psycopg
    with psycopg.connect(dsn) as conn:
        out = fn(conn)
        conn.commit()
    return out


def measure(dsn: str, ws: str) -> dict:
    """What the pages show of one placement's run: the workspace's cost page (ids, compression savings and daily
    series aside), its ledger, its runs and the usage rows (tokens per row, ordered)."""
    import psycopg
    from context_compiler import cost_api
    from context_compiler import cost_store as cs
    now = time.time()
    with psycopg.connect(dsn) as conn:
        page = cost_api.workspace_cost(conn, ws, "period", now)
        org = cost_api.org_cost(conn, "period", now)
        ledger = cs.ledger_totals(conn, budgets.period_of(now)["key"]).get(ws) or {"micros": 0, "requests": 0}
    keep = ("spend_usd", "spend_micros", "requests", "cache_savings_usd", "unpriced_requests", "approximate",
            "period_spend_micros", "warned", "blocked")
    cost = {k: page[k] for k in keep}
    cost["models"] = page["models"]
    cost["principals"] = page["principals"]
    rec = page["reconciliation"]
    cost["reconciliation"] = {k: rec[k] for k in ("ledger_micros", "ledger_requests", "usage_micros", "diff_pct")}
    cost["unattributed"] = {k: org["unattributed"][k] for k in ("spend_micros", "requests")}
    usage = _sql(dsn, """SELECT model, input_tokens, cache_read_tokens, cache_write_tokens, cache_write_1h_tokens,
                                output_tokens FROM cc_llm_usage ORDER BY 1, 2, 3, 4, 5, 6""")
    runs = _sql(dsn, "SELECT count(*) FROM cc_run_workspaces WHERE workspace_id = %s", (ws,))[0][0]
    # M4: how many served OpenAI calls (usage rows of a gpt model) have a run that belongs to a workspace
    openai = _sql(dsn, """SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM cc_run_workspaces w
                                                               WHERE w.run_id = u.run_id AND w.workspace_id = %s)),
                                 count(*) FROM cc_llm_usage u WHERE u.model LIKE 'gpt%%'""", (ws,))[0]
    summaries = [d["summary"] for (d,) in _sql(dsn, "SELECT detail FROM cc_trace_steps "
                                                    "WHERE component = 'decision_summary'")]
    return {"cost": cost, "ledger": {"micros": ledger["micros"], "requests": ledger["requests"]}, "runs": runs,
            "usage": [list(r) for r in usage], "summaries": summaries, "openai_attributed": list(openai)}


def _corpus_price(usage: list) -> int:
    """The corpus's AQ price (micro-dollars) over its usage rows, each priced once."""
    import test_gateway_corpus as gc
    cols = ("model", "input_tokens", "cache_read_tokens", "cache_write_tokens", "cache_write_1h_tokens",
            "output_tokens")
    return sum(gc._cc_price_micros(dict(zip(cols, r))) for r in usage)


def _proxy_placement() -> dict:
    """proxy/cc_proxy.py live over the corpus (embedded_golden.record, the recorder's own run), every writer flushed."""
    import proxy_session as ps
    import test_gateway_corpus as gc
    orig = gc._cc

    @contextlib.contextmanager
    def flushed(*a, **kw):
        with orig(*a, **kw) as env:
            # the proxy's trace writer writes to Postgres as a deployed proxy's does (steps, runs, their workspace
            # and project), besides the in-memory rows the recorder reads
            mem, pg = env.sink, env.pg

            def tee(name):
                keep = getattr(mem, name, None)

                def both(arg):
                    if keep is not None:
                        keep(arg)
                    getattr(pg, name)(arg)
                return both

            for name in ("emit_trace_steps", "emit_run", "emit_run_workspace", "emit_run_project",
                         "emit_tool_decisions"):
                setattr(mem, name, tee(name))
            yield env
            assert env.pg.flush(15), "the proxy's usage rows were not written"
            assert env.sync.sync_once(), "the proxy's ledger was not synced"

    proxy = ps.load_proxy("cc_proxy_corpus_parity")
    gc._cc = flushed
    try:
        with eg.world() as db:
            doc = eg.record(proxy, db)
            from context_compiler import project_store
            real = {"ws_fin": db["fin"], **dict(_sql(db["dsn"], "SELECT 'prj_team', project_id FROM cc_projects "
                                                           "WHERE name = 'Team golden'")),
                    "prj_personal_fin": _write(db["dsn"], lambda c: project_store.personal_project(c, db["fin"],
                                                                                                    "fin"))}
            return {"doc": doc, "real": real, **measure(db["dsn"], db["fin"])}
    finally:
        gc._cc = orig


class _Recording:
    """`embedded_control.Transport` over a TestClient, keeping each records upload's JSON text."""

    def __init__(self, client):
        import _embedded_pg as epg
        self.inner, self.uploads = epg.ClientTransport(client), []

    def __call__(self, method, url, headers, body):
        if "/api/runtime/records" in url and body:
            gz = any(k.lower() == "content-encoding" and v == "gzip" for k, v in headers.items())
            self.uploads.append((gzip.decompress(body) if gz else body).decode("utf-8"))
        return self.inner(method, url, headers, body)


def _segments() -> list:
    """The corpus in order, cut where the world changes: (ids, setup) with setup None, "budget" (c15) or "guard"
    (c16, e18). Each segment is a new runtime (a new process for Node), so it holds the bundle and lease of its world."""
    out, cur = [], []
    for gid in IDS:
        setup = SEGMENT_SETUP.get(gid)
        if setup == "responses":  # r15 / r16: the workspace's Responses API policy, as the fixture names it
            setup = ("responses", {k: v for k, v in fixture(gid)["setup"]["responses"].items() if k != "v"})
        if setup:
            if cur:
                out.append((cur, None))
            out.append(([gid], setup))
            cur = []
        else:
            cur.append(gid)
    if cur:
        out.append((cur, None))
    return out


@contextlib.contextmanager
def _world_change(dsn: str, ws: str, setup):
    """The world of a segment: c15's exhausted 1-cent block budget, c16's stored blocking guard rule."""
    import test_gateway_corpus as gc
    from context_compiler import cost_store as cs
    from context_compiler import guard_store
    from context_compiler import workspace_store as wss
    if isinstance(setup, tuple) and setup[0] == "responses":
        _write(dsn, lambda c: wss.put_responses_policy(c, ws, setup[1], "alice"))
        try:
            yield
        finally:
            _write(dsn, lambda c: wss.put_responses_policy(c, ws, {}, "alice"))
        return
    if setup == "budget":
        _write(dsn, lambda c: cs.put_budget(c, ws, "0.01", 80, "block", "alice"))
    elif setup == "guard":
        _write(dsn, lambda c: guard_store.save_rule(c, dict(gc.GUARD_RULE), "alice"))
    try:
        yield
    finally:
        if setup == "budget":
            _write(dsn, lambda c: cs.delete_budget(c, ws, "alice"))
        elif setup == "guard":
            _write(dsn, lambda c: guard_store.delete_rule(c, gc.GUARD_RULE["id"]))


@contextlib.contextmanager
def _embedded_world():
    """The goldens' world on a scratch database (eg.world), its projects, the embedded placement allowed, the real
    dashboard app on it. Yields (db, real ids, app)."""
    import secrets
    import _dash  # noqa: F401 - the throwaway user store, before any app is built
    import _embedded_pg as epg
    import test_gateway_corpus as gc
    from context_compiler import runtime_store as rs
    from context_compiler.dashboard.auth import UserStore
    # the app mirrors its user store into the principals (complete): the world's users must be in it, or the
    # mirror disables them and their tokens refuse
    users = UserStore(Path(os.environ["CC_DASHBOARD_USERS_PATH"]))
    for name, role, _active in gc.USERS:
        if users.get_user(name) is None:
            users.create_user(name, secrets.token_urlsafe(18), role)
    with eg.world() as db:
        real = {"ws_fin": db["fin"], **eg._projects(db)}
        _write(db["dsn"], lambda c: rs.set_runtime(c, db["fin"], {"placement": "proxy_or_embedded"}, "alice"))
        app = epg.app_for(db["dsn"])
        yield db, real, app


def _stored_summaries(dsn: str, ws: str, entries: dict) -> dict:
    """{gid: {details: the stored decision_summary trace details, last: the component written last}}."""
    from context_compiler.runtime_api import request_uuid
    out = {}
    for gid, e in entries.items():
        rids = sorted({r["request_id"] for c in e["closes"] for r in c["records"] if r.get("request_id")})
        ids = [request_uuid(ws, r) for r in rids]
        rows = _sql(dsn, """SELECT detail FROM cc_trace_steps WHERE component = 'decision_summary'
                            AND request_id = ANY(%s::uuid[]) ORDER BY seq""", (ids,))
        last = _sql(dsn, "SELECT component FROM cc_trace_steps WHERE request_id = ANY(%s::uuid[]) "
                         "ORDER BY seq DESC LIMIT 1", (ids,))
        out[gid] = {"details": [r[0] for r in rows], "last": last[0][0] if last else None}
    return out


def _db_hits(dsn: str) -> list:
    import _embedded_pg as epg
    return sorted({f"{t}.{c}" for m in MARKERS for t, c in epg.text_columns_containing(dsn, m)})


def _python_placement() -> dict:
    import _embedded_pg as epg
    entries = {}
    with _embedded_world() as (db, real, app):
        transport = _Recording(epg.client_for(app))
        for ids, setup in _segments():
            with _world_change(db["dsn"], db["fin"], setup):
                rt = Runtime(epg.URL, db["token"], db["fin"], transport=transport, background=False)
                for gid in ids:
                    with spy_closes() as closes:
                        out = run_python(rt, gid, real=real)
                    entries[gid] = {"out": out, "closes": closes}
                rt.close()  # uploads flushed, leases settled: the next segment's world sees this spend
        return {"entries": entries, "real": real, "uploads": transport.uploads,
                "stored": _stored_summaries(db["dsn"], db["fin"], entries), "db_hits": _db_hits(db["dsn"]),
                **measure(db["dsn"], db["fin"])}


@contextlib.contextmanager
def _serve(app):
    """The dashboard app on a loopback port (uvicorn in a thread), for the Node runtime's own HTTP transport."""
    import socket
    import threading
    import uvicorn
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 20
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "the dashboard did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        t.join(10)


def _node_placement() -> dict:
    node = _node()
    entries, uploads = {}, []
    with _embedded_world() as (db, real, app), _serve(app) as url:
        environ = {"CC_RUNTIME_ALLOW_LOOPBACK_HTTP": "1", "CC_VAULT_KEY": os.environ["CC_VAULT_KEY"],
                   "CC_MODERATION_LEXICON": os.environ["CC_MODERATION_LEXICON"]}
        for ids, setup in _segments():
            with _world_change(db["dsn"], db["fin"], setup):
                job = {"url": url, "token": db["token"], "workspace": db["fin"], "ids": ids, "real": real,
                       "environ": environ}
                r = subprocess.run([node, str(NODE_DIR / "test" / "corpus-placement.js")], cwd=NODE_DIR,
                                   input=json.dumps(job), capture_output=True, text=True, encoding="utf-8",
                                   timeout=120)
                assert r.returncode == 0, r.stderr[-3000:]
                got = json.loads(r.stdout)
                entries.update(got["entries"])
                uploads.extend(got["uploads"])
        return {"entries": entries, "real": real, "uploads": uploads,
                "stored": _stored_summaries(db["dsn"], db["fin"], entries), "db_hits": _db_hits(db["dsn"]),
                **measure(db["dsn"], db["fin"])}


def pg_main() -> int:
    """All three placements, then every parity assertion; prints a one-line report last."""
    if not POSTGRES_DSN:
        print("CC_TEST_POSTGRES_DSN not set", file=sys.stderr)
        return 2
    import _isolate
    _isolate.ensure_throwaway()  # dashboard state in a throwaway directory, as conftest does under pytest
    hosts = [h for h in os.environ.get("CC_DASHBOARD_ALLOWED_HOSTS", "").split(",") if h]
    os.environ["CC_DASHBOARD_ALLOWED_HOSTS"] = ",".join(dict.fromkeys(hosts + ["testserver", "dash.example",
                                                                               "127.0.0.1"]))
    os.environ["CC_MODERATION_LEXICON"] = str(eg.LEXICON)
    os.environ["CC_PROXY_CHECKPOINT"] = "0"  # as the recorder (embedded_golden.main): no checkpoint store or step
    proxy = _proxy_placement()  # before the runtime environment: the proxy's world is the recorder's
    import _embedded_pg as epg
    from context_compiler import runtime_api
    os.environ.update(epg.runtime_env(runtime_api.new_seed()))
    os.environ["CC_VAULT_KEY"] = eg.VAULT_KEY
    # The control plane's bundle carries the compression level (runtime_api.COMPRESSION_LEVEL, the proxy's O2). Level 0
    # first: the embedded forwarded bodies are the proxy's with compression off, every check below. Then O2 (carried
    # item 1): Node's compressed bytes against Python's, and both against the proxy's compressed body (M7).
    level_was = runtime_api.COMPRESSION_LEVEL
    try:
        runtime_api.COMPRESSION_LEVEL = 0
        placements = {"python": _python_placement(), "node": _node_placement()}
        runtime_api.COMPRESSION_LEVEL = 2
        o2 = {"python": _python_placement(), "node": _node_placement()}
    finally:
        runtime_api.COMPRESSION_LEVEL = level_was

    # the proxy, live: byte-identical to the stored goldens
    if eg.dumps(proxy["doc"]) != eg.GOLDEN.read_text(encoding="utf-8"):
        import difflib
        diff = "".join(list(difflib.unified_diff(eg.GOLDEN.read_text(encoding="utf-8").splitlines(True),
                                                 eg.dumps(proxy["doc"]).splitlines(True), "stored", "live", n=3))[:80])
        raise AssertionError("the live proxy differs from its goldens:\n" + diff)
    # each served call is charged once, an earlier turn's (e24) included
    served = sum(want_charges(g["id"]) for g in proxy["doc"]["entries"])
    # every served OpenAI call, chat and Responses (C3 R4 Task 13: 100 % of the served Responses calls attributed)
    openai_served = sum(want_charges(g["id"]) for g in proxy["doc"]["entries"]
                        if g["family"] in ("openai", "openai_responses"))
    responses_served = sum(want_charges(g["id"]) for g in proxy["doc"]["entries"] if g["family"] == "openai_responses")
    assert responses_served == 16, responses_served
    price = _corpus_price(proxy["usage"])
    # each served entry charged once; the ledger is the AQ price of the usage rows (the book prices in integers, the
    # pages' float path may round a row the other way by one micro-dollar)
    assert len(proxy["usage"]) == served and proxy["ledger"]["requests"] == served, (proxy["ledger"], proxy["usage"])
    assert abs(proxy["ledger"]["micros"] - price) <= served, (proxy["ledger"], price)
    golden_summaries = sorted(x for g in proxy["doc"]["entries"] for x in want_summaries(g["id"]))
    for name, p in {"proxy": proxy, **placements}.items():  # stored once per request, byte for byte
        stored = sorted(placeholders(s, p["real"]) for s in p["summaries"])
        assert stored == golden_summaries, (name, stored)
    for name, p in placements.items():
        for gid in IDS:
            check_entry(gid, p["entries"][gid]["out"], p["entries"][gid]["closes"], p["real"], where=name)
            st = p["stored"][gid]
            stored = [placeholders(d["summary"], p["real"]) for d in st["details"]]
            assert sorted(stored) == sorted(want_summaries(gid)), (name, gid, st)  # once per request, byte for byte
            if want_summaries(gid):  # a retrieve (r21) writes no summary, as the proxy
                assert st["last"] == "decision_summary", (name, gid, st)  # written last, as the proxy writes it
        hits = [m for m in MARKERS for u in p["uploads"] if m in u]
        assert p["uploads"] and hits == [], (name, hits)
        assert p["db_hits"] == [], (name, p["db_hits"])
        # usage charged once with the proxy's tokens; the ledger moved by exactly the corpus's price, once
        assert p["usage"] == proxy["usage"], (name, p["usage"], proxy["usage"])
        assert p["ledger"] == proxy["ledger"], (name, p["ledger"], proxy["ledger"])
    # M4: every served OpenAI call has a run in the workspace, in all three placements (the proxy's chat calls are runs
    # since CT17; the org page's unattributed row stays $0, checked below)
    for name, p in {"proxy": proxy, **placements, **{n + " O2": v for n, v in o2.items()}}.items():
        assert p["openai_attributed"] == [openai_served, openai_served] and openai_served > 0,             (name, p["openai_attributed"], openai_served)
    # M7 on the real control plane: with compression on (O2) Node's bytes are Python's on every served entry, both
    # are the proxy's compressed body, and nothing else moves (summaries, replies, refusals, usage, ledger, pages)
    py2, nd2 = o2["python"], o2["node"]
    for name, p in o2.items():
        for gid in IDS:
            check_entry(gid, p["entries"][gid]["out"], p["entries"][gid]["closes"], p["real"], where=name + " O2",
                        forwarded=False)
    for gid in SERVED:
        a, b = nd2["entries"][gid]["out"]["provider"], py2["entries"][gid]["out"]["provider"]
        assert a == b, (gid, "Node and Python forward different compressed bytes")
        if gid not in PROXY_BYTES_DIFFER:
            assert [renamed(x, py2["real"]) for x in b] == [BY_ID[gid]["forwarded_body"]], (gid, "the proxy's bytes")
    for name, p in o2.items():
        hits = [m for m in MARKERS for u in p["uploads"] if m in u]
        assert p["uploads"] and hits == [] and p["db_hits"] == [], (name, hits, p["db_hits"])
        assert p["usage"] == proxy["usage"] and p["ledger"] == proxy["ledger"], name
    assert nd2["cost"] == py2["cost"] and nd2["runs"] == py2["runs"] == proxy["runs"], (
        nd2["runs"], py2["runs"], proxy["runs"], nd2["cost"] == py2["cost"],
        {k: (nd2["cost"][k], py2["cost"][k]) for k in nd2["cost"] if nd2["cost"][k] != py2["cost"][k]})
    # the two embedded placements: the same cost page and runs
    py, nd = placements["python"], placements["node"]
    assert nd["cost"] == py["cost"], (nd["cost"], py["cost"])
    assert nd["runs"] == py["runs"], (nd["runs"], py["runs"])
    # the proxy and the embedded runtime: the same page and the same runs (C3 R3 CT17: the proxy's OpenAI chat calls
    # are runs attributed to the workspace, as each embedded call is); the ledger (the budget) is equal too
    emb, px = py["cost"], proxy["cost"]
    assert emb["models"] == px["models"], (emb["models"], px["models"])
    assert px["unattributed"] == emb["unattributed"] == {"spend_micros": 0, "requests": 0}, \
        (px["unattributed"], emb["unattributed"])
    assert (emb["spend_micros"], emb["requests"]) == (px["spend_micros"], px["requests"]), (emb, px)
    assert emb["reconciliation"]["ledger_micros"] == px["reconciliation"]["ledger_micros"]
    assert emb["reconciliation"]["ledger_requests"] == px["reconciliation"]["ledger_requests"] == served
    assert emb["reconciliation"]["usage_micros"] == px["reconciliation"]["usage_micros"]
    assert abs(emb["reconciliation"]["ledger_micros"] - emb["reconciliation"]["usage_micros"]) <= served
    assert (emb["warned"], emb["blocked"]) == (px["warned"], px["blocked"]), (emb, px)
    assert py["runs"] == proxy["runs"], (py["runs"], proxy["runs"])
    report = {"served": served, "openai_served": openai_served, "price_micros": price,
              "runs": {"proxy": proxy["runs"], "embedded": py["runs"]},
              "cost": {"proxy": px, "embedded": emb}, "placements": ["proxy", *placements, "python O2", "node O2"]}
    print("parity ok " + json.dumps(report, default=str))
    return 0


@pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")
def test_three_placements_on_postgres():
    """The proxy, embedded Python and embedded Node over the corpus on the real control plane (its own process: the
    golden lexicon loads once per process)."""
    _node()
    r = subprocess.run([sys.executable, str(Path(__file__)), "--pg"], cwd=HERE.parent, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=900)
    assert r.returncode == 0, r.stdout[-6000:] + r.stderr[-6000:]
    assert "parity ok" in r.stdout


if __name__ == "__main__":
    sys.exit(pg_main() if "--pg" in sys.argv else 2)
