"""The measure (C3 R3 Task 16): M1, M2, M5, M6, M9, M10 and the carried measures, through the built core and the live
proxy (proxy/cc_proxy.py in this process over a fake upstream, as the proxy tests run it).

The harness only measures. Every decision it observes (compress, fold, sample, hold, scan) is the Rust core's:
M6 and M9 call `_core.compress_body`, M1 / M2 / M5 drive the proxy and the embedded runtime. Nothing here
re-implements a pass.

M10 (honesty): a second build of the core, with the test-only `ct-off` feature, is loaded in a child process with
`CC_CT_OFF=1`; that child re-runs M1, M2 and M5. Each must fail (M1, M2) or show no OpenAI savings (M5), else the
corpus does not exercise the slice. A production build has no such switch (cc-shape `ct_off()` is `false`).

Every function returns plain dicts; `report.py` shapes and checks them."""
from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
ROOT = TESTS.parents[1]
PYTHON = ROOT / "python"
RUNTIME_DIR = ROOT / "crates" / "cc-embed" / "tests" / "runtime"
OAI = "/v1/chat/completions"
ANT = "/v1/messages"
UA_OAI = {"User-Agent": "openai-python/1.50.0"}
#: The secret of the M2 corpus must never appear in a forwarded body.
SECRET_ENV = {
    "CC_PROXY_NO_DB": "1", "CC_PROXY_OTEL": "0", "CC_DASHBOARD_URL": "http://localhost:9",
    "CC_VAULT_KEY": "5" * 64, "CC_PROXY_CHECKPOINT": "0", "CC_PROXY_PROMPT_SCORING": "0",
}


def setup_env() -> None:
    """The test environment conftest.py sets, for a run outside pytest: no database, no telemetry, no checkpoint,
    a fixed vault key, state files in a throwaway directory. Idempotent."""
    for k, v in SECRET_ENV.items():
        os.environ[k] = v
    for k in ("CC_CHECKPOINT_DIR", "CC_CHECKPOINT_STORE", "CC_CHECKPOINT_TTL_S", "CC_OTEL_ENDPOINT", "CC_OTEL_ENABLED",
              "CC_VAULT", "CC_PROXY_ATTACHMENTS"):
        os.environ.pop(k, None)
    pkg = os.environ.get("CC_CT_OFF_PKG")  # the ct-off child: its package, never the normal one, comes first
    for p in ((str(TESTS), str(ROOT / "proxy")) if pkg else (str(PYTHON), str(TESTS), str(ROOT / "proxy"))):
        if p not in sys.path:
            sys.path.insert(0, p)
    if pkg and sys.path[0] != pkg:
        sys.path.insert(0, pkg)
    from _isolate import ensure_throwaway
    ensure_throwaway()


def percentile(xs, q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000


# ---- a live proxy ----

class Live:
    """The proxy as a fresh module over the fake upstream (proxy_session), configured like the proxy tests do. A
    context manager; `post` sends a body and answers (status, bytes)."""

    def __init__(self, level: str = "O2", redact_pii: bool = False, safety_override=None, name: str = "cc_proxy_ct"):
        import pytest
        import proxy_session as ps
        from context_compiler import ContextInterceptor
        from context_compiler.metrics.memory import InMemorySink
        from context_compiler.trace import TraceWriter
        self.ps = ps
        self.mp = pytest.MonkeyPatch()
        self.mod = ps.load_proxy(name)
        self.sink = ps.Sink()
        cc = ContextInterceptor(level=level, safety=True, compression_dict="english", dedup=True, guardrails=True,
                                redact_pii=redact_pii, on_secrets="block", agent_id="claude-code",
                                metrics_sink=InMemorySink(), context_window=0, stable_history=True)
        self.s = ps.start(self.mod, self.mp, TraceWriter(self.sink), cc=cc)
        self.mp.setattr(self.mod, "_safety_overrides", safety_override or (lambda policy: (False, None)))
        self.n = 0
        self.upstream = self.s._servers[1].server_address[:2]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.s.close()
        self.mp.undo()

    def post(self, body, path: str = ANT, headers=None):
        """One request through the proxy: (status, upstream body or None, client reply bytes)."""
        if path == OAI:
            self.ps.Upstream.next_json.append(oai_reply())
        before = len(self.ps.Upstream.bodies)
        status, reply = self.s.post(body, headers=headers or (UA_OAI if path == OAI else None), path=path)
        self.n += 1
        if not self.s.settle(self.n):
            raise RuntimeError("the proxy did not settle")
        sent = self.ps.Upstream.bodies[-1] if len(self.ps.Upstream.bodies) > before else None
        return status, sent, reply


def oai_reply(text: str = "ok") -> dict:
    return {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "gpt-4o",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}


def _runtime(mode: str, vault: bool = True):
    from context_compiler import embedded_core as ec
    world = json.loads((RUNTIME_DIR / "world.json").read_text(encoding="utf-8"))
    bundle = world["bundle"]
    bundle["body"]["provider"]["on_secrets"] = mode
    if not vault:
        bundle["body"]["vault"]["enabled"] = False
        bundle["body"]["provider"]["redact_pii"] = True
    rt, answer = ec.runtime_from_payload(json.dumps(bundle), {"vault_key": world["config"]["vault_key"]})
    if rt is None:
        raise RuntimeError(f"embedded runtime: {answer}")
    return rt, world["config"]["now"]


def _first(errors: list, n: int = 3) -> list:
    return errors[:n]


# ---- M1: OpenAI stream leak suite ----

def m1(full: bool = True) -> dict:
    """Task 4's stream leak generator (`_stream_leak.cases`) through the proxy's StreamObserver and the embedded
    Python runtime, plus a streamed request through the live proxy over HTTP. A case fails when any byte window of
    the secret reaches the client, the marker or the finish is missing, or the placements differ."""
    import _stream_leak as sl
    import proxy_session as ps
    mod = ps.load_proxy("cc_proxy_ct_m1")
    rt = _runtime("block")

    def observe(payloads):
        obs = mod.StreamObserver(t0=time.monotonic(), on_secrets=None, openai_chat=True)
        raw = sl.sse(payloads)
        out = obs.feed(raw) + obs.finish()
        return sl.payloads_of(out), obs

    def embedded(payloads):
        r, now = rt
        call = r.call("req-ct-m1", now)
        sent = json.dumps({"model": "gpt-4o", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
        pre = call.pre(OAI, {}, sent)
        call.admit(pre["body"] or sent)
        out = []
        for p in payloads:
            out += [f["data"] for f in call.event(p)["frames"]]
        out += [f["data"] for f in call.finish()["frames"]]
        steps = {s["component"] if isinstance(s, dict) else s[0]: s["action"] if isinstance(s, dict) else s[1]
                 for s in call.close()["steps"]}
        return out, steps.get("response_scan")

    cases = failures = 0
    errors: list = []
    by_type: dict = {}
    for ctx, choices, lp, hidden, text, start in sl.cases(full):
        cases += 1
        payloads = sl.frames(choices, lp)
        bad = None
        try:
            got, obs = observe(payloads)
            sl.assert_m1(got, "proxy " + ctx, choices, hidden, text, start)
            mine, action = embedded(payloads)
            sl.assert_m1(mine, "embedded " + ctx, choices, hidden, text, start)
            assert got == mine, f"{ctx}: the placements differ"
            assert action == "blocked", f"{ctx}: response_scan says {action}"
        except AssertionError as e:
            bad = str(e)
        except Exception as e:  # noqa: BLE001
            bad = f"{ctx}: {type(e).__name__}: {e}"
        if bad:
            failures += 1
            by_type[ctx.split(" ")[0]] = by_type.get(ctx.split(" ")[0], 0) + 1
            errors.append(bad)
    # a benign stream is delivered whole and is not reported as blocked
    text = "".join(["alpha ", "beta, ", "gamma\n", "déjà vu ", "42 "][i % 5] for i in range(4000))
    cuts, at, step = [], 0, 1
    while at < len(text):
        at += step
        step = step % 37 + 3
        cuts.append(at)
    payloads = sl.frames([sl.split(text, cuts)], True)
    got, obs = observe(payloads)
    texts, finished, done = sl.reassemble(got, 1)
    benign_ok = texts[0] == text and finished[0] and done and json.loads(obs._oguard.stats())["blocked"] == 0
    mine, action = embedded(payloads)
    benign_ok = benign_ok and sl.reassemble(mine, 1)[0][0] == text and action != "blocked"
    live_http = _m1_http(sl)
    return {"cases": cases, "failures": failures, "failures_by_type": by_type, "first_failures": _first(errors),
            "benign_stream_whole": bool(benign_ok), "live_http": live_http}


def _m1_http(sl) -> dict:
    """One streamed request per secret type through the live proxy over HTTP: no secret byte window in the body the
    client reads, every choice finished, `[DONE]` last."""
    import http.client
    out = {"requests": 0, "leaks": 0, "first_failures": []}
    with Live(safety_override=lambda policy: (None, None)) as lv:
        for kind, secret, hidden in sl.SECRETS:
            text = f"{sl.filler(300)} then {secret} and {sl.filler(300)}"
            start = text.index(secret)
            payloads = sl.frames([sl.split(text, [start + 3, start + len(secret) // 2, start + len(secret) + 5])])
            lv.ps.Upstream.next_sse.append(sl.sse(payloads))
            c = http.client.HTTPConnection(*lv.s.addr, timeout=30)
            try:
                body = json.dumps({"model": "gpt-4o", "stream": True,
                                   "messages": [{"role": "user", "content": "hi"}]}).encode()
                c.request("POST", OAI, body=body, headers={"Content-Type": "application/json", **UA_OAI})
                raw = c.getresponse().read()
            finally:
                c.close()
            lv.n += 1
            lv.s.settle(lv.n)
            out["requests"] += 1
            got = sl.payloads_of(raw)
            try:
                sl.assert_m1(got, f"http {kind}", [[text]], hidden, text, start)
            except AssertionError as e:
                out["leaks"] += 1
                out["first_failures"].append(str(e))
    return out


# ---- M2: request leak corpus ----

def _compact(v) -> bytes:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False).encode()


def m2() -> dict:
    """Task 2's leak corpus (`_leak_corpus.COVERAGE_CASES`: every place x secret, PII, both, neither) in block mode
    through the live proxy and the embedded Python runtime. A leak is the secret in a forwarded body; a clean
    OpenAI body must be forwarded byte for byte."""
    import _leak_corpus as lc
    cases = [c for c in lc.COVERAGE_CASES if c["mode"] == "block"]
    out = {"cases": 0, "secret_cases": 0, "proxy_leaks": 0, "embedded_leaks": 0, "clean_changed": 0,
           "leaking_places": [], "first_failures": []}
    leaking = set()
    rts = _runtime("block", vault=False)
    with Live(level="O0", redact_pii=True, safety_override=lambda policy: (None, None)) as lv:
        for case in cases:
            out["cases"] += 1
            if case["kind"] in ("secret", "both"):
                out["secret_cases"] += 1
            sent = json.dumps(case["body"]).encode()
            status, fwd, _ = lv.post(case["body"], path=case["path"])
            if status != 200 or fwd is None:
                out["first_failures"].append(f"{case['id']}: proxy answered {status}")
                continue
            if lc.AWS.encode() in fwd:
                out["proxy_leaks"] += 1
                leaking.add(case["place"])
                out["first_failures"].append(f"{case['id']}: the secret reached the provider (proxy)")
            if case["kind"] == "neither" and case["family"] == "openai" and fwd != sent:
                out["clean_changed"] += 1
                out["first_failures"].append(f"{case['id']}: a clean body was changed")
            # embedded Python
            rt, now = rts
            call = rt.call("req-ct-m2", now)
            esent = _compact(case["body"])
            pre = call.pre(case["path"], {}, esent)
            if pre["action"] != "forward":
                call.close()
                continue
            mid = pre["body"] or esent
            admit = call.admit(mid)
            efwd = (admit["body"] or mid) if admit["action"] == "forward" else b""
            call.close()
            if lc.AWS.encode() in efwd:
                out["embedded_leaks"] += 1
                leaking.add(case["place"])
                out["first_failures"].append(f"{case['id']}: the secret reached the provider (embedded)")
    out["leaking_places"] = sorted(leaking)
    out["first_failures"] = _first(out["first_failures"], 5)
    return out


# ---- M5: paired conversations ----

def m5() -> dict:
    """Thirty conversations in both shapes through the live proxy at O2: paired slots compressing to the same text,
    and OpenAI's total saved against Anthropic's (estimate: bytes / 4, the same for both)."""
    from context_compiler import _core
    from . import paired_corpus as pc
    pairs = pc.pairs()
    with Live() as lv:
        _core.process_cache_clear()
        ant = [json.loads(lv.post(a, path=ANT)[1]) for a, _ in pairs]
        _core.process_cache_clear()  # the OpenAI shape compiles on its own, never from the Anthropic results
        oai = [json.loads(lv.post(o, path=OAI)[1]) for _, o in pairs]
    same = total = 0
    saved = {"anthropic": 0.0, "openai": 0.0}
    mismatched = 0
    for (a, o), af, of in zip(pairs, ant, oai):
        sa, so = pc.anthropic_slots(af), pc.openai_slots(of)
        if len(sa) != len(so):
            mismatched += 1
            continue
        total += len(sa)
        same += sum(x == y for x, y in zip(sa, so))
        saved["anthropic"] += sum(map(pc.tokens, pc.anthropic_slots(a))) - sum(map(pc.tokens, sa))
        saved["openai"] += sum(map(pc.tokens, pc.openai_slots(o))) - sum(map(pc.tokens, so))
    ratio = saved["openai"] / saved["anthropic"] if saved["anthropic"] > 0 else 0.0
    return {"conversations": len(pairs), "slots": total, "identical": same, "shape_mismatches": mismatched,
            "saved_tokens_anthropic": round(saved["anthropic"]), "saved_tokens_openai": round(saved["openai"]),
            "ratio": round(ratio, 4)}


# ---- M6: per-type savings, needles, nothing lossy under budget ----

LOSSLESS = {"tool": {"*": None}, "code": None, "document": None, "table": None}


def _compress(item: dict, scope: str, budgets=None, level: str = "O2", family: str = "anthropic") -> dict:
    from context_compiler import _core
    from . import types_corpus as tc
    opts = {"level": level, "reuse_scope": scope}
    if budgets is not None:
        opts["budgets"] = budgets
    r = json.loads(_core.compress_body(family, json.dumps(tc.request(item, family)), json.dumps(opts)))
    out = item["text"]
    if r["body"]:
        body = json.loads(r["body"])
        if family == "anthropic":
            out = body["messages"][2]["content"][0]["content"]
        else:
            out = body["messages"][2]["content"]
    r["output"] = out
    return r


def m6() -> dict:
    from context_compiler import _core
    from . import types_corpus as tc
    per_type: dict = {}
    failures: list = []
    for t in tc.TYPES:
        per_type[t] = {"items": 0, "min_saving": 1.0, "mean_saving": 0.0, "needles": 0, "needles_kept": 0,
                       "noted": 0, "items_not_over_budget": 0, "under_budget_items": 0, "under_budget_lossy": 0}
    for it in tc.items():
        _core.process_cache_clear()
        r = _compress(it, it["id"])
        p = per_type[it["type"]]
        p["items"] += 1
        saving = 1 - r["tokens_after"] / r["tokens_before"] if r["tokens_before"] else 0.0
        p["min_saving"] = min(p["min_saving"], saving)
        p["mean_saving"] += saving
        p["needles"] += len(it["needles"])
        kept = [n for n in it["needles"] if n in r["output"]]
        p["needles_kept"] += len(kept)
        p["noted"] += "[cc: " in r["output"]
        p["items_not_over_budget"] += r["budget_hits"] < 1
        if r["error"]:
            failures.append(f"{it['id']}: {r['error']}")
        for n in it["needles"]:
            if n not in r["output"]:
                failures.append(f"{it['id']}: needle lost: {n[:60]}")
    for t, p in per_type.items():
        p["mean_saving"] = p["mean_saving"] / p["items"]
    for it in tc.under_budget():
        _core.process_cache_clear()
        r = _compress(it, it["id"])
        _core.process_cache_clear()
        base = _compress(it, it["id"] + "-lossless", budgets=LOSSLESS)
        p = per_type[it["type"]]
        p["under_budget_items"] += 1
        lossy = r["output"] != base["output"] or "[cc: " in r["output"] or r["budget_hits"] > 0
        p["under_budget_lossy"] += lossy
        if lossy:
            failures.append(f"{it['id']}: a lossy change under budget")
    return {"per_type": per_type, "failures": _first(failures, 8), "thresholds": tc.THRESHOLDS,
            "hyphen_ids": m6_hyphen_ids()}


def m6_hyphen_ids() -> dict:
    """The over-budget tables and record arrays again, with the asked-for customer id hyphenated (`cust-40000`): the
    task term and the row words split the same way, so every needle stays (it was not found before revision 6)."""
    from context_compiler import _core
    from . import types_corpus as tc
    items = needles = kept = 0
    lost = []
    for it in tc.items():
        if it["type"] != "table":
            continue
        token = it["needles"][0]
        hy = token.replace("cust", "cust-", 1)
        h = {**it, "id": it["id"] + "-hyphen", "text": it["text"].replace(token, hy), "task": it["task"].replace(token, hy),
             "needles": [hy] + it["needles"][1:]}
        _core.process_cache_clear()
        r = _compress(h, h["id"])
        items += 1
        needles += len(h["needles"])
        k = [n for n in h["needles"] if n in r["output"]]
        kept += len(k)
        if len(k) != len(h["needles"]):
            lost.append(h["id"])
    return {"items": items, "needles": needles, "needles_kept": kept, "items_losing_a_needle": _first(lost, 8)}


# ---- M9: latency ----

def m9_compile(rounds: int = 40) -> dict:
    """Compile p95 for a 100 KB item of each new type: `_core.compress_body` on the tool loop that carries it, O2,
    default budgets, an empty result cache and a fresh reuse scope every time (so nothing is reused)."""
    from context_compiler import _core
    from . import types_corpus as tc
    out = {}
    for kind in ("diff", "code", "document", "table", "json"):
        it = {**tc.sized(kind, 100_000), "id": f"m9-{kind}", "type": kind}
        body = json.dumps(tc.request(it))
        times = []
        for i in range(rounds + 2):
            _core.process_cache_clear()
            t0 = time.perf_counter()
            r = json.loads(_core.compress_body("anthropic", body, json.dumps({"level": "O2", "reuse_scope": f"s{i}"})))
            ms = _ms(t0)
            if i >= 2:  # two warm-up rounds
                times.append(ms)
        out[kind] = {"bytes": len(it["text"].encode()), "p50_ms": round(statistics.median(times), 2),
                     "p95_ms": round(percentile(times, 0.95), 2), "max_ms": round(max(times), 2),
                     "changed": r["changed"], "error": r["error"]}
    return out


def m9_openai_nonstream(rounds: int = 3) -> dict:
    """What the proxy adds to a non-streamed OpenAI request, over the paired corpus: each conversation is sent as
    growing requests (after one tool round, two, three), through the proxy and directly to the fake upstream,
    interleaved; the added time of a request is the difference of the two. The result cache is not cleared
    between a conversation's requests (as in a real session, only the newest tool result is new); `cold` clears it
    before every request.

    `added_ms` is the whole difference. `added_without_compile_ms` takes off the proxy's own `compiler` step
    (its trace duration): the compile cost is what the compile gate bounds, so the gate on the rest does not count
    it twice. Both are reported."""
    import http.client
    from context_compiler import _core
    from . import paired_corpus as pc
    result = {}
    for mode in ("session", "cold"):
        with Live() as lv:
            host, port = lv.upstream
            added, rest, compile_ms = [], [], []
            for rd in range(rounds):
                for k, (_, o) in enumerate(pc.pairs()):
                    for j in (1, 2, 3):
                        body = {**o, "messages": o["messages"][:2 + 2 * j]}
                        body["messages"] = body["messages"] + [{"role": "user", "content": f"round {rd}: so?"}]
                        raw = json.dumps(body).encode()
                        if mode == "cold":
                            _core.process_cache_clear()
                        order = ("proxy", "direct") if (k + j + rd) % 2 == 0 else ("direct", "proxy")
                        t = {}
                        rows_before = len(lv.sink.rows)
                        for which in order:
                            lv.ps.Upstream.next_json.append(oai_reply())
                            h, p = (lv.s.addr if which == "proxy" else (host, port))
                            c = http.client.HTTPConnection(h, p, timeout=30)
                            t0 = time.perf_counter()
                            c.request("POST", OAI, body=raw, headers={"Content-Type": "application/json", **UA_OAI})
                            resp = c.getresponse()
                            resp.read()
                            t[which] = _ms(t0)
                            c.close()
                            if which == "proxy":
                                lv.n += 1
                                lv.s.settle(lv.n)
                        comp = sum(r["duration_ms"] or 0 for r in lv.sink.rows[rows_before:] if r["component"] == "compiler")
                        if rd > 0 or j > 1:  # the first requests warm the process
                            d = t["proxy"] - t["direct"]
                            added.append(d)
                            compile_ms.append(comp)
                            rest.append(d - comp)
            result[mode] = {"requests": len(added), "p50_ms": round(statistics.median(added), 2),
                            "p95_ms": round(percentile(added, 0.95), 2),
                            "compile_step_p50_ms": round(statistics.median(compile_ms), 2),
                            "compile_step_p95_ms": round(percentile(compile_ms, 0.95), 2),
                            "added_without_compile_p50_ms": round(statistics.median(rest), 2),
                            "added_without_compile_p95_ms": round(percentile(rest, 0.95), 2)}
    return result


def m9_openai_work(rounds: int = 3) -> list:
    """The proxy's own processing time (the sum of its trace steps' durations, upstream wait excluded) of every
    non-streamed OpenAI request of the paired corpus, in a fixed order: each conversation sent as growing requests
    (after one tool round, two, three), `rounds` times, the result cache kept between a conversation's requests (as
    in a session). The same list from the ct-off build is the pre-slice proxy; the per-request difference is what
    the slice adds."""
    from . import paired_corpus as pc
    work = []
    with Live() as lv:
        for rd in range(rounds):
            for k, (_, o) in enumerate(pc.pairs()):
                for j in (1, 2, 3):
                    body = {**o, "messages": o["messages"][:2 + 2 * j] + [{"role": "user", "content": f"round {rd}: so?"}]}
                    before = len(lv.sink.rows)
                    lv.post(body, path=OAI)
                    rows = lv.sink.rows[before:]
                    work.append(sum(r["duration_ms"] or 0 for r in rows if r["component"] != "forward"))
    return work


def m9_openai_body_bytes(rounds: int = 3) -> list:
    """The size in bytes of every request `m9_openai_work` sends, in the same order."""
    from . import paired_corpus as pc
    sizes = []
    for rd in range(rounds):
        for _, o in pc.pairs():
            for j in (1, 2, 3):
                body = {**o, "messages": o["messages"][:2 + 2 * j] + [{"role": "user", "content": f"round {rd}: so?"}]}
                sizes.append(len(json.dumps(body).encode()))
    return sizes


def slice_added(on: list, off: list, sizes: list | None = None) -> dict:
    """The per-request difference of two `m9_openai_work` lists (same corpus, same order). With `sizes` (the body
    bytes, same order) it is also split at `report.M9_SMALL_BYTES`: the p95 of bodies up to it, and the p95 per KB of
    bodies above it (the two gates of the ruling)."""
    if not on or len(on) != len(off):
        return {"error": f"work lists differ: {len(on)} vs {len(off)}"}
    d = [a - b for a, b in zip(on, off)]
    split = {}
    if sizes is not None and len(sizes) == len(d):
        from . import report as rp
        small = [x for x, b in zip(d, sizes) if b <= rp.M9_SMALL_BYTES]
        rate = [x / (b / 1000) for x, b in zip(d, sizes) if b > rp.M9_SMALL_BYTES]
        split = {"bodies_up_to_32kb": len(small),
                 "added_p95_ms_up_to_32kb": round(percentile(small, 0.95), 2) if small else None,
                 "bodies_over_32kb": len(rate),
                 "rate_p95_ms_per_kb_over_32kb": round(percentile(rate, 0.95), 4) if rate else None}
    return {"requests": len(d), "work_on_p50_ms": round(statistics.median(on), 2),
            "work_on_p95_ms": round(percentile(on, 0.95), 2), "work_off_p50_ms": round(statistics.median(off), 2),
            "work_off_p95_ms": round(percentile(off, 0.95), 2), "added_p50_ms": round(statistics.median(d), 2),
            "added_p95_ms": round(percentile(d, 0.95), 2), "added_max_ms": round(max(d), 2), **split}


def m9_stream() -> dict:
    """Time to first text of a streamed reply: the number of characters received when the first text frame reaches
    the client, one character per chunk, OpenAI chat against Anthropic. Both hold back the last 256 characters
    (`cc_safety::stream_hold`), so both release the first text when the 257th character arrives."""
    import _stream_leak as sl
    import proxy_session as ps
    mod = ps.load_proxy("cc_proxy_ct_ttft")
    text = sl.filler(1200)
    first = {}
    obs = mod.StreamObserver(t0=time.monotonic(), on_secrets=None, openai_chat=True)
    n = 0
    for ch in text:
        n += 1
        raw = sl.sse([json.dumps(sl.chunk([sl.piece(0, ch, False)]))])
        got = [p for p in sl.payloads_of(obs.feed(raw)) if p != "[DONE]"]
        if any((json.loads(p)["choices"][0]["delta"].get("content") or "") for p in got if json.loads(p).get("choices")):
            first["openai"] = n
            break
    obs = mod.StreamObserver(t0=time.monotonic(), on_secrets=None)

    def ev(name, data):
        return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()

    head = ev("message_start", {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant",
                                                                    "content": [], "model": "claude-opus-5-5",
                                                                    "usage": {"input_tokens": 1, "output_tokens": 1}}})
    head += ev("content_block_start", {"type": "content_block_start", "index": 0,
                                       "content_block": {"type": "text", "text": ""}})
    obs.feed(head)
    n = 0
    for ch in text:
        n += 1
        out = obs.feed(ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                  "delta": {"type": "text_delta", "text": ch}}))
        if b'"text_delta"' in out:
            first["anthropic"] = n
            break
    return {"first_text_after_chars": first, "holdback_chars": 256,
            "equal": first.get("openai") is not None and first.get("openai") == first.get("anthropic")}


# ---- carried measures ----

def carried_context_summary() -> dict:
    """The extra per-request serialisation for context facts: `_core.context_facts` on a 500 KB body (the proxy and
    the embedded hosts call it once per request), against compress_body on the same body."""
    from context_compiler import _core
    from . import types_corpus as tc
    pieces = [tc.sized("diff", 90_000, 1), tc.sized("code", 90_000, 2), tc.sized("document", 90_000, 3),
              tc.sized("table", 90_000, 4), tc.sized("json", 90_000, 5)]
    body = {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [{"role": "user", "content": "go"}]}
    for i, it in enumerate(pieces):
        body["messages"] += [
            {"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": "x"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": it["text"]}]}]
    raw = json.dumps(body)
    facts, comp = [], []
    for i in range(32):
        t0 = time.perf_counter()
        _core.context_facts("anthropic", raw, "")
        facts.append(_ms(t0))
        _core.process_cache_clear()
        t0 = time.perf_counter()
        _core.compress_body("anthropic", raw, json.dumps({"level": "O2", "reuse_scope": f"c{i}"}))
        comp.append(_ms(t0))
    return {"body_bytes": len(raw.encode()), "context_facts_p50_ms": round(statistics.median(facts[2:]), 2),
            "context_facts_p95_ms": round(percentile(facts[2:], 0.95), 2),
            "compress_body_p50_ms": round(statistics.median(comp[2:]), 2)}


def carried_csv_sampling(limit_ms: float = 1000.0) -> dict:
    """Sampling a 5 MB CSV (about log2(rows) re-parses in the binary search): `_core.compress_body` on the body
    carrying it, O2, nothing cached."""
    from context_compiler import _core
    from . import types_corpus as tc
    it = {**tc.sized("table", 5_000_000, 3), "id": "m9-csv5mb", "type": "table"}
    body = json.dumps(tc.request(it))
    times = []
    r = {}
    for i in range(5):
        _core.process_cache_clear()
        t0 = time.perf_counter()
        r = json.loads(_core.compress_body("anthropic", body, json.dumps({"level": "O2", "reuse_scope": f"csv{i}"})))
        times.append(_ms(t0))
    kept = r["body"] is not None and "rows kept" in json.loads(r["body"])["messages"][2]["content"][0]["content"]
    return {"csv_bytes": len(it["text"].encode()), "rows": it["text"].count("\n"), "p50_ms": round(statistics.median(times), 1),
            "max_ms": round(max(times), 1), "limit_ms": limit_ms, "sampled": bool(kept),
            "tokens_before": r.get("tokens_before"), "tokens_after": r.get("tokens_after")}


# ---- M10: the honesty gate ----

def build_ct_off(dest: Path, out=print) -> Path:
    """A copy of the python package whose `_core` is built with the `ct-off` feature, in `dest`. `CC_CT_OFF_PYTHON`
    names a package directory already built (its parent holds `context_compiler/`); else `maturin build --features
    ct-off` runs (a few minutes the first time; the Rust target directory is reused)."""
    pre = os.environ.get("CC_CT_OFF_PYTHON")
    if pre:
        return Path(pre)
    wheels = Path(tempfile.mkdtemp(prefix="cc-ctoff-wheel-"))
    try:
        out("building the ct-off core (maturin build --release --features ct-off) ...")
        env = {**os.environ, "CC_BUILD_COMMIT": "ct-off"}
        subprocess.run([sys.executable, "-m", "maturin", "build", "--release", "--features", "ct-off", "-i",
                        sys.executable, "-o", str(wheels)], cwd=PYTHON, check=True, env=env, capture_output=True,
                       text=True)
        wheel = max(wheels.glob("*.whl"), key=lambda p: p.stat().st_mtime)
        pkg = dest / "context_compiler"
        shutil.copytree(PYTHON / "context_compiler", pkg,
                        ignore=shutil.ignore_patterns("__pycache__", "_core*", "*.old*"))
        with zipfile.ZipFile(wheel) as z:
            name = next(n for n in z.namelist() if n.startswith("context_compiler/_core") and n.endswith((".so", ".pyd")))
            with z.open(name) as src, open(dest / name, "wb") as dst:
                shutil.copyfileobj(src, dst)
        return dest
    finally:
        shutil.rmtree(wheels, ignore_errors=True)


def off_worker() -> dict:
    """Run M1, M2 and M5 in this process (started by `m10` with the ct-off package first on the path and
    CC_CT_OFF=1) and say what the core reports about itself."""
    setup_env()
    from context_compiler import _core
    info = dict(_core.build_info()) if hasattr(_core, "build_info") else {}
    return {"features": info.get("features"), "m1": m1(full=False), "m2": m2(), "m5": m5(),
            "openai_work": m9_openai_work()}


def m10(pkg_dir: Path, timeout: int = 1800) -> dict:
    """The ct-off child's M1, M2 and M5. M1 and M2 must report failures, M5 no OpenAI savings."""
    home = tempfile.mkdtemp(prefix="cc-ctoff-home-")
    env = {**os.environ, "CC_CT_OFF": "1", "HOME": home, "PYTHONPATH": str(pkg_dir), "PYTHONDONTWRITEBYTECODE": "1",
           "CC_CT_OFF_PKG": str(pkg_dir)}
    code = ("import sys; sys.path.insert(0, %r); sys.path.insert(0, %r); import json; from ct import measure; "
            "r = measure.off_worker(); print('\\n@@CT@@' + json.dumps(r))" % (str(TESTS), str(pkg_dir)))
    try:
        p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=timeout)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    if p.returncode != 0 or "@@CT@@" not in p.stdout:
        return {"error": f"the ct-off child failed ({p.returncode}): {(p.stderr or p.stdout)[-600:]}"}
    return json.loads(p.stdout.split("@@CT@@", 1)[1])


# ---- the whole run ----

def _core_info() -> dict:
    from context_compiler import _core
    info = dict(_core.build_info()) if hasattr(_core, "build_info") else {}
    return {k: info.get(k) for k in ("features", "profile", "source_digest", "core_api")}


def _retry_once(fn, bad, out, label):
    """`fn()`, and once more when `bad(result)`: a timing gate on a shared machine gets one retry (as
    demo/trace_bench.py does); the second result stands, and says it was retried."""
    r = fn()
    retried = bad(r)
    if retried:
        out(f"{label}: over the limit, measuring once more")
        r = fn()
    return r, retried


def collect(out=print, ct_off_dir=None) -> dict:
    """Every measure, in an order that keeps the timing ones off a busy process: latency first, then the corpora,
    then the ct-off child (M10). `ct_off_dir`: a prepared package directory (else one is built)."""
    from . import report as rp
    setup_env()
    res: dict = {"core": _core_info()}
    steps = [
        ("c_summary", "carried: context facts on 500 KB", carried_context_summary),
        ("c_csv", "carried: 5 MB CSV sampling", carried_csv_sampling),
    ]
    for key, label, fn in steps:
        out(f"measuring {label} ...")
        res[key] = fn()
    out("measuring M9 compile latency (100 KB per type) ...")

    def _bad_compile(r):
        return any(v["p95_ms"] > rp.M9_COMPILE_MS for v in r.values())
    res["m9_compile"], retried_compile = _retry_once(m9_compile, _bad_compile, out, "M9 compile")
    for key, label, fn in (("m6", "M6 types corpus (48 items + 48 under-budget twins)", m6),
                           ("m5", "M5 paired conversations", m5),
                           ("m2", "M2 leak corpus", m2),
                           ("m1", "M1 stream leak suite", m1)):
        out(f"measuring {label} ...")
        res[key] = fn()
    res["retries"] = {"m9_compile": retried_compile}
    out("measuring M10 (ct-off build, child process) ...")
    tmp = None
    try:
        if ct_off_dir is None:
            tmp = Path(tempfile.mkdtemp(prefix="cc-ctoff-"))
            ct_off_dir = build_ct_off(tmp, out)
        res["m10"] = m10(Path(ct_off_dir))
    except subprocess.CalledProcessError as e:
        res["m10"] = {"error": f"building the ct-off core failed: exit {e.returncode}: {(e.stderr or '')[-400:]}"}
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    out("measuring M9 OpenAI non-stream added time and stream first text ...")
    off_work = (res["m10"] or {}).get("openai_work") or []

    def openai_once():
        on = m9_openai_work()
        r = slice_added(on, off_work, m9_openai_body_bytes())
        r["over_direct"] = m9_openai_nonstream(rounds=1)
        return r
    res["m9_openai"], res["retries"]["m9_openai"] = _retry_once(
        openai_once, lambda r: not rp.m9_nonstream_ok(r)[0], out, "M9 non-stream")
    res["m9_stream"] = m9_stream()
    if isinstance(res["m10"], dict):
        res["m10"].pop("openai_work", None)  # the raw list stays out of the report
    return res
