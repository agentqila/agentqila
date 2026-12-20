"""autowire against a REAL scratch stack (dashboard, proxy, Postgres cc_test_*) with the scripted provider as the only stand-in:
streaming (Anthropic messages, OpenAI chat, OpenAI Responses), async clients, threads, spawned worker processes, a client built
BEFORE the import line, Codex-style Responses traffic through the proxy, and a control-plane outage after start-up in both
`CC_AUTOWIRE_ON_OUTAGE` modes. Every app runs in its own child process, exactly as a user's would.

Needs CC_TEST_POSTGRES_DSN (a scratch server) and the `anthropic` and `openai` SDKs."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _scratch_pg import POSTGRES_DSN, requires_postgres

pytestmark = [requires_postgres, pytest.mark.slow]
anthropic = pytest.importorskip("anthropic")
openai = pytest.importorskip("openai")

from context_compiler import scratch_stack as ss  # noqa: E402

MSG = {"model": "claude-sonnet-4-5", "max_tokens": 64, "messages": [{"role": "user", "content": "In one line: what is a context compiler?"}]}
PRELUDE = f'''
import json, sys, os
M = {json.dumps(MSG)}
def out(v): print("RESULT " + json.dumps(v), flush=True)
'''


class App:
    """One user application: a child Python with the .env-style configuration of a real credential."""

    def __init__(self, stack, provider, cred, name, work):
        self.stack, self.provider, self.cred, self.name, self.work = stack, provider, cred, name, work

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
        env.update(CC_URL=self.stack.url, CC_WORKSPACE=self.stack.workspace, CC_CLIENT_ID=self.cred["client_id"],
                   CC_CLIENT_SECRET=self.cred["client_secret"], CC_APPLICATION=self.name, CC_RUNTIME_ALLOW_LOOPBACK_HTTP="1",
                   HOME=str(self.work / "home"), USERPROFILE=str(self.work / "home"), PYTHONIOENCODING="utf-8",
                   PYTHONPATH=os.pathsep.join(p for p in (str(Path(ss.__file__).resolve().parents[1]), os.environ.get("PYTHONPATH", "")) if p))
        env.update(extra)
        return env

    def run(self, code, timeout=240, **extra):
        script = self.work / f"app_{abs(hash(code)) % 10**8}.py"
        script.write_text(PRELUDE + f"PROVIDER = {self.provider.url!r}\n" + code, encoding="utf-8")
        p = subprocess.run([sys.executable, str(script)], env=self.env(**extra), capture_output=True, text=True, timeout=timeout, cwd=str(self.work))
        results = [json.loads(ln[7:]) for ln in p.stdout.splitlines() if ln.startswith("RESULT ")]
        return p, (results[-1] if results else None)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    work = tmp_path_factory.mktemp("robust")
    os.environ.pop("CC_METRICS_DSN", None)
    provider = ss.ScriptedProvider().start()
    stack = ss.Stack.start(POSTGRES_DSN, work, with_proxy=True, provider=provider, workspace_name="Robust workspace (scripted provider)")
    try:
        c = stack.dashboard_client()
        app = c.ensure_application(stack.workspace, "robust-app", "embedded")
        cred = c.issue_credentials(stack.workspace, app["application_id"])
        yield {"stack": stack, "provider": provider, "app": App(stack, provider, cred, "robust-app", work), "client": c, "work": work}
    finally:
        stack.stop()


def _requests_recorded(stack, at_least, timeout=45):
    total = 0
    end = time.time() + timeout
    while time.time() < end:
        st, runs = stack.admin("GET", "/api/runs?limit=200")
        rows = runs.get("runs", []) if st == 200 and isinstance(runs, dict) else []
        total = sum(int(r.get("requests") or 0) for r in rows if r.get("path") == "embedded")
        if total >= at_least:
            return total
        time.sleep(1.5)
    return total


def test_streaming_responses_arrive_whole_and_are_recorded_for_all_three_apis(world):
    app, provider, stack = world["app"], world["provider"], world["stack"]
    before = provider.calls
    p, res = app.run('''
import context_compiler.autowire as aw
r = aw.status(); assert r.active, r.reason
import anthropic, openai
from context_compiler import embedded_clients as ec
a = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x")
o = openai.OpenAI(base_url=PROVIDER + "/v1", api_key="sk-x")
with a.messages.stream(**M) as s:
    a_text = "".join(s.text_stream); a_final = s.get_final_message()
chat = "".join((c.choices[0].delta.content or "") for c in o.chat.completions.create(model="gpt-4o", messages=M["messages"], stream=True) if c.choices)
resp = o.responses.create(model="gpt-4o", input="hello")
rs = [e.type for e in o.responses.create(model="gpt-4o", input="hello", stream=True)]
out({"governed": [ec.governed_by(a) is r.rt, ec.governed_by(o) is r.rt], "anthropic": a_text, "usage": a_final.usage.input_tokens,
     "chat": chat, "responses": resp.output_text, "events": rs, "degraded": r.degraded.get("calls", 0)})
r.rt.close()
''')
    assert p.returncode == 0 and res, p.stderr[-800:]
    assert res["governed"] == [True, True] and res["degraded"] == 0
    for k in ("anthropic", "chat", "responses"):
        assert res[k].startswith(ss.SCRIPTED_LABEL), (k, res[k])  # the whole text, reassembled from the stream
        assert "received about" in res[k]
    assert res["events"][0] == "response.created" and res["events"][-1] == "response.completed"
    assert res["usage"] > 0
    assert provider.calls - before == 4
    assert _requests_recorded(stack, 4) >= 4  # the dashboard recorded the streamed calls too


def test_async_clients_run_many_concurrent_calls_governed(world):
    app, provider = world["app"], world["provider"]
    before = provider.calls
    p, res = app.run('''
import asyncio
import context_compiler.autowire as aw
r = aw.status(); assert r.active, r.reason
import anthropic, openai
from context_compiler import embedded_clients as ec
async def main():
    a = anthropic.AsyncAnthropic(base_url=PROVIDER, api_key="sk-ant-x")
    o = openai.AsyncOpenAI(base_url=PROVIDER + "/v1", api_key="sk-x")
    async def streamed():
        async with a.messages.stream(**M) as s:
            return "".join([t async for t in s.text_stream])
    rs = await asyncio.gather(*[a.messages.create(**M) for _ in range(6)], *[o.chat.completions.create(model="gpt-4o", messages=M["messages"]) for _ in range(4)],
                              streamed(), o.responses.create(model="gpt-4o", input="hi"))
    return [ec.governed_by(a) is r.rt, ec.governed_by(o) is r.rt], len(rs)
gov, n = asyncio.run(main())
out({"governed": gov, "n": n, "degraded": r.degraded.get("calls", 0)})
r.rt.close()
''')
    assert p.returncode == 0 and res, p.stderr[-800:]
    assert res["governed"] == [True, True] and res["n"] == 12 and res["degraded"] == 0
    assert provider.calls - before == 12


def test_threads_share_one_client_and_one_runtime(world):
    app, provider = world["app"], world["provider"]
    before = provider.calls
    p, res = app.run('''
import context_compiler.autowire as aw
from concurrent.futures import ThreadPoolExecutor
r = aw.status(); assert r.active, r.reason
import anthropic
a = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x")
def work(i):
    return [a.messages.create(**M).content[0].text.startswith("[scripted provider]") for _ in range(4)]
with ThreadPoolExecutor(8) as ex:
    done = list(ex.map(work, range(8)))
out({"all_ok": all(all(x) for x in done), "calls": sum(len(x) for x in done), "pending": r.rt.status()["queues"]})
r.rt.close()
''')
    assert p.returncode == 0 and res, p.stderr[-800:]
    assert res["all_ok"] and res["calls"] == 32 and provider.calls - before == 32


@pytest.mark.parametrize("method", ["spawn", pytest.param("fork", marks=pytest.mark.skipif(os.name == "nt", reason="no fork on Windows"))])
def test_worker_processes_each_get_a_working_runtime(world, method):
    """gunicorn/uvicorn workers (fork after a preload) and multiprocessing spawn: a child process of a wired app is wired too."""
    app, provider = world["app"], world["provider"]
    before = provider.calls
    p, res = app.run(f'''
import multiprocessing as mp
import context_compiler.autowire as aw
r = aw.status(); assert r.active, r.reason
import anthropic
def worker(i, q):
    import context_compiler.autowire as w          # a spawned worker imports it again; a forked one inherits it
    s = w.status()
    a = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x")
    from context_compiler import embedded_clients as ec
    ok = a.messages.create(**M).content[0].text.startswith("[scripted provider]")
    q.put({{"pid": __import__("os").getpid(), "active": s.active, "governed": ec.governed_by(a) is s.rt, "ok": ok}})
if __name__ == "__main__":
    ctx = mp.get_context({method!r})
    a0 = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x"); a0.messages.create(**M)   # the parent calls first (fork: a held bundle)
    q = ctx.Queue(); ps = [ctx.Process(target=worker, args=(i, q)) for i in range(3)]
    [x.start() for x in ps]; got = [q.get(timeout=120) for _ in ps]; [x.join(60) for x in ps]
    out({{"workers": got, "parent": __import__("os").getpid()}})
    r.rt.close()
''', timeout=300)
    assert p.returncode == 0 and res, p.stderr[-1200:]
    assert len(res["workers"]) == 3 and all(w["active"] and w["governed"] and w["ok"] for w in res["workers"])
    assert len({w["pid"] for w in res["workers"]}) == 3 and res["parent"] not in {w["pid"] for w in res["workers"]}
    assert provider.calls - before == 4


def test_a_client_built_before_the_import_line_is_governed_too(world):
    app, provider, stack = world["app"], world["provider"], world["stack"]
    before = provider.calls
    p, res = app.run('''
import anthropic, openai
early = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x")        # the application builds its clients at import time ...
early_o = openai.OpenAI(base_url=PROVIDER + "/v1", api_key="sk-x")
import context_compiler.autowire as aw                                    # ... and wires AgentQila after them
r = aw.status(); assert r.active, r.reason
from context_compiler import embedded_clients as ec
early.messages.create(**M); early_o.chat.completions.create(model="gpt-4o", messages=M["messages"])
tw = r.auto.egress
out({"adopted": r.adopted, "governed": [ec.governed_by(early) is r.rt, ec.governed_by(early_o) is r.rt], "bypasses": tw.bypasses if tw else None,
     "hooks": r.hooks})
r.rt.close()
''', CC_EGRESS_EXTRA_HOSTS="127.0.0.1")  # the scripted provider is loopback: name it a provider host so the tripwire counts it
    assert p.returncode == 0 and res, p.stderr[-800:]
    assert res["adopted"] >= 2 and res["governed"] == [True, True] and res["bypasses"] == 0  # (with the loopback provider named as a provider host, the next test shows the tripwire does fire for an ungoverned client)
    assert provider.calls - before == 2


def test_without_adoption_a_pre_existing_client_is_recorded_as_a_bypass_not_silently_ungoverned(world):
    app, provider = world["app"], world["provider"]
    p, res = app.run('''
import anthropic
early = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x")
import context_compiler.autowire as aw
r = aw.status(); assert r.active, r.reason
from context_compiler import embedded_clients as ec
early.messages.create(**M)
out({"adopted": r.adopted, "governed": ec.governed_by(early) is r.rt, "bypasses": r.auto.egress.bypasses})
r.rt.close()
''', CC_AUTOWIRE_ADOPT="0", CC_EGRESS_EXTRA_HOSTS="127.0.0.1")
    assert p.returncode == 0 and res, p.stderr[-800:]
    assert res["adopted"] == 0 and res["governed"] is False and res["bypasses"] == 1  # the tripwire saw it and said so


def test_codex_style_responses_traffic_goes_through_the_proxy_with_its_token(world):
    """Codex speaks the OpenAI Responses API to `openai_base_url`; `cc init --proxy` points it at the proxy with a workspace token."""
    stack, provider, c = world["stack"], world["provider"], world["client"]
    pa = c.ensure_application(stack.workspace, "robust-codex", "proxy", client_profile="codex")
    token = c.mint_proxy_token(stack.workspace, pa["application_id"])["token"]
    before = provider.calls
    body = {"model": "gpt-4o", "input": "In one line: what is a context compiler?", "stream": False}
    st, out = ss.http_json("POST", stack.proxy_url + "/v1/responses", body,
                           {"X-CC-Token": token, "Authorization": "Bearer sk-not-a-real-key", "User-Agent": "codex_cli_rs/0.1 (Windows)"}, timeout=120)
    assert st == 200 and out["output"][0]["content"][0]["text"].startswith(ss.SCRIPTED_LABEL), (st, str(out)[:300])
    assert provider.calls - before == 1
    st, _ = ss.http_json("GET", stack.proxy_url + "/__cc_whoami", None, {"X-CC-Token": token})
    assert st == 200
    st, bad = ss.http_json("GET", stack.proxy_url + "/__cc_whoami", None, {"X-CC-Token": "ccwt_0000000000000000_" + "0" * 32})
    assert st == 401 and bad["valid"] is False and "ccwt_" not in json.dumps(bad)  # refused, and the token is not echoed
    st, none = ss.http_json("GET", stack.proxy_url + "/__cc_whoami")
    assert st == 401 and none["reason"] == "no_token"


# ---- the control plane goes away after start-up ----

class Driven:
    """A child application that does one step per line it reads on stdin and reports each as a JSON line."""

    def __init__(self, app, mode, work):
        code = PRELUDE + f"PROVIDER = {app.provider.url!r}\n" + '''
import time
import context_compiler.autowire as aw
r = aw.status(); assert r.active, r.reason
import anthropic
c = anthropic.Anthropic(base_url=PROVIDER, api_key="sk-ant-x", max_retries=0)
def call():
    try:
        return {"ok": True, "text": c.messages.create(**M).content[0].text[:30]}
    except Exception as e:
        return {"ok": False, "type": type(e).__name__, "status": getattr(e, "status_code", None), "body": str(getattr(e, "body", ""))[:200]}
def expire():
    for h in r.rt._held.values():
        h.expires = 0                      # the held bundle's life is over (a real one lasts <= 300 s)
out({"outage": r.outage, "step": "wired"})
for line in sys.stdin:
    step = line.strip()
    if step == "call":
        out({"step": "call", **call(), "degraded": r.degraded})
    elif step == "expire":
        expire(); r.rt._outage_until = 0; out({"step": "expire"})
    elif step == "quit":
        break
r.rt.close()
'''
        script = work / f"driven_{mode}.py"
        script.write_text(code, encoding="utf-8")
        self.err = open(work / f"driven_{mode}.err", "wb")
        self.p = subprocess.Popen([sys.executable, str(script)], env=app.env(CC_AUTOWIRE_ON_OUTAGE=mode), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=self.err, text=True, cwd=str(work))
        self.lines: list = []
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for ln in self.p.stdout:
            if ln.startswith("RESULT "):
                self.lines.append(json.loads(ln[7:]))

    def step(self, name, timeout=90):
        n = len(self.lines)
        self.p.stdin.write(name + "\n")
        self.p.stdin.flush()
        end = time.time() + timeout
        while len(self.lines) == n and time.time() < end:
            time.sleep(0.1)
        assert len(self.lines) > n, f"the application did not answer step {name}"
        return self.lines[-1]

    def wait_wired(self):
        end = time.time() + 90
        while not self.lines and time.time() < end:
            time.sleep(0.2)
        assert self.lines, "the application did not start"
        return self.lines[0]

    def close(self):
        try:
            self.p.stdin.write("quit\n")
            self.p.stdin.flush()
            self.p.wait(30)
        except Exception:  # noqa: BLE001
            self.p.kill()
        self.err.close()


def _restart_dashboard(stack):
    stack._spawn_dashboard()


def _stop_dashboard(stack):
    p = stack._procs.pop("dashboard")
    p.terminate()
    p.wait(30)


@pytest.mark.parametrize("mode", ["allow", "block"])
def test_a_control_plane_outage_after_start_up_follows_the_configured_policy_and_recovers(world, mode):
    app, provider, stack = world["app"], world["provider"], world["stack"]
    d = Driven(app, mode, world["work"])
    try:
        assert d.wait_wired()["outage"] == mode
        first = d.step("call")
        assert first["ok"] and first["degraded"].get("calls", 0) == 0  # healthy: governed
        _stop_dashboard(stack)
        try:
            d.step("expire")
            before = provider.calls
            during = d.step("call")
            if mode == "allow":
                assert during["ok"] and during["text"].startswith("[scripted provider]")
                assert during["degraded"]["calls"] == 1 and during["degraded"]["pending"] == 1  # let through, counted, marked
                assert provider.calls - before == 1  # the provider really got it
            else:
                assert during["ok"] is False and "policy_unavailable" in during["body"] and during["status"] == 503
                assert provider.calls - before == 0  # nothing reached the provider: the guarantee
                assert during["degraded"].get("calls", 0) == 0
        finally:
            _restart_dashboard(stack)
        d.step("expire")  # let the retry gap pass
        after = d.step("call")
        assert after["ok"]
        assert after["degraded"].get("pending", 0) == 0 and after["degraded"].get("since") is None  # governed again, episode closed
        if mode == "allow":
            assert after["degraded"]["recovered"] == 1 and after["degraded"]["calls"] == 1
    finally:
        d.close()
