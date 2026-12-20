"""Sandbox end-to-end harness (scripts/sandbox_e2e): safety, ownership, recovery, assertion and fake-upstream tests
(always run, no Docker), and the scenarios against a worktree's real proxy and dashboard.

The scenario tests run only with Docker available and CC_SANDBOX_E2E=1. The worktree under test is this repo,
or CC_SANDBOX_WORKTREE (it needs a built _core: `python dev_build_core.py`).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sandbox_e2e import config as sbx_config  # noqa: E402
from scripts.sandbox_e2e import pg as sbx_pg  # noqa: E402
from scripts.sandbox_e2e import procs as sbx_procs  # noqa: E402
from scripts.sandbox_e2e import recovery  # noqa: E402
from scripts.sandbox_e2e.fake_upstream import FakeUpstream  # noqa: E402
from scripts.sandbox_e2e.harness import Checks, raw_request  # noqa: E402
from scripts.sandbox_e2e.scenarios import available  # noqa: E402
from scripts.sandbox_e2e.scenarios import codex as sc_codex, smoke as sc_smoke, \
    upstream_error as sc_err  # noqa: E402

SCENARIOS = available()


@pytest.fixture
def cfg(tmp_path):
    return sbx_config.SandboxConfig(worktree=ROOT, temp_root=tmp_path)


# ── 1. allow-list environment ──
def test_child_env_is_an_allow_list(cfg):
    hostile = {"REDIS_URL": "redis://live:6379", "GITHUB_TOKEN": "ghp_x", "HF_TOKEN": "hf_x",
               "DOCKER_HOST": "tcp://x", "ANTHROPIC_BASE_URL": "http://127.0.0.1:8760",
               "CC_DATABASE_URL": "postgresql://live", "ANTHROPIC_API_KEY": "sk-real", "CC_PROXY_DSN": "live",
               "PGPASSWORD": "x", "HTTPS_PROXY": "http://corp", "PYTHONHOME": "C:/x", "PATH": "C:/bin",
               "SystemRoot": "C:/Windows"}
    env = sbx_config.child_env(cfg, environ=hostile)
    for k in ("REDIS_URL", "GITHUB_TOKEN", "HF_TOKEN", "DOCKER_HOST", "ANTHROPIC_BASE_URL", "CC_DATABASE_URL",
              "ANTHROPIC_API_KEY", "CC_PROXY_DSN", "PGPASSWORD", "HTTPS_PROXY", "PYTHONHOME"):
        assert k not in env, k
    assert env["PATH"] == "C:/bin" and env["SYSTEMROOT"] == "C:/Windows"
    assert env["PYTHONNOUSERSITE"] == "1" and env["NO_PROXY"] == "127.0.0.1,localhost"
    for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        assert env[k].startswith(str(cfg.work_dir)), k
    allowed = set(sbx_config.INHERITED_ENV) | {"HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PYTHONPATH",
                                               "PYTHONNOUSERSITE", "PYTHONUNBUFFERED", "PYTHONIOENCODING",
                                               "NO_PROXY"}
    assert set(env) <= allowed


def test_child_env_with_real_environment_leaks_nothing(cfg, monkeypatch):
    for k in ("REDIS_URL", "GITHUB_TOKEN", "HF_TOKEN", "DOCKER_HOST", "ANTHROPIC_BASE_URL", "CC_DATABASE_URL"):
        monkeypatch.setenv(k, "leak")
    env = sbx_procs.proxy_env(cfg)
    assert "leak" not in env.values()


def test_child_env_refuses_unknown_extra(cfg):
    with pytest.raises(sbx_config.UnsafeConfig):
        sbx_config.child_env(cfg, {"REDIS_URL": "redis://x"})


# ── 6. safety ──
@pytest.mark.parametrize("port", sorted(sbx_config.FORBIDDEN_PORTS))
@pytest.mark.parametrize("field", ["proxy_port", "dashboard_port", "pg_port", "upstream_port"])
def test_refuses_every_live_port(field, port):
    assert len(sbx_config.FORBIDDEN_PORTS) == 8
    with pytest.raises(sbx_config.UnsafeConfig, match="live-stack port"):
        sbx_config.check_safe(sbx_config.SandboxConfig(worktree=ROOT, **{field: port}))


def test_refuses_foreign_dsn(cfg):
    for dsn in ("postgresql://u:p@127.0.0.1:5432/cc_test_e2e", "postgresql://u:p@127.0.0.1:55440/contextcompiler",
                "postgresql://u:p@db.example:55440/cc_test_e2e", "postgresql://u:p@localhost:55440/cc_test_e2e"):
        with pytest.raises(sbx_config.UnsafeConfig, match="not the sandbox"):
            sbx_config.check_dsn(dsn, cfg)


def test_refuses_live_checkout():
    with pytest.raises(sbx_config.UnsafeConfig, match="live checkout"):
        sbx_config.check_safe(sbx_config.SandboxConfig(worktree=Path("C:/contextcompiler")))


def test_refuses_worktree_with_cc_config(tmp_path):
    wt = tmp_path / "wt"
    (wt / "demo").mkdir(parents=True)
    (wt / "proxy").mkdir()
    (wt / "proxy" / "cc_proxy.py").write_text("")
    (wt / "python" / "context_compiler").mkdir(parents=True)
    (wt / "python" / "context_compiler" / "_core.cp312-win_amd64.pyd").write_text("")
    sbx_config.check_safe(sbx_config.SandboxConfig(worktree=wt))  # fine without a config
    (wt / "cc.config.json").write_text('{"metrics_dsn": "postgresql://live"}')
    with pytest.raises(sbx_config.UnsafeConfig, match="cc.config.json"):
        sbx_config.check_safe(sbx_config.SandboxConfig(worktree=wt))


def test_refuses_duplicate_ports():
    with pytest.raises(sbx_config.UnsafeConfig, match="distinct"):
        sbx_config.check_safe(sbx_config.SandboxConfig(worktree=ROOT, proxy_port=8791))


def test_sandbox_name_is_exact_prefix():
    assert sbx_config.is_sandbox_name("cc-sandbox-e2e-ab12")
    for bad in ("foo-cc-sandbox-e2e-x", "cc-sandbox-e2e-", "xcc-sandbox-e2e-1", "cc-sandbox-e2", "", None):
        assert not sbx_config.is_sandbox_name(bad)


def test_proxy_env_points_only_at_the_sandbox(cfg):
    env = sbx_procs.proxy_env(cfg)
    assert env["CC_DASHBOARD_URL"] == cfg.dashboard_url and "8741" not in env["CC_DASHBOARD_URL"]
    assert env["CC_UPSTREAM"].startswith("http://127.0.0.1:") and env["CC_UPSTREAM"] == cfg.upstream_url
    assert env["CC_PROXY_PORT"] == str(cfg.proxy_port) and env["CC_PROXY_HOST"] == "127.0.0.1"
    sbx_config.check_dsn(env["CC_PROXY_DSN"], cfg)
    assert all(str(p) not in v for p in sbx_config.FORBIDDEN_PORTS for k, v in env.items() if k.startswith("CC_"))
    d = sbx_procs.dashboard_env(cfg)
    sbx_config.check_dsn(d["CC_METRICS_DSN"], cfg)
    assert d["CC_PROXY_URL"] == cfg.proxy_url


# ── 2. ownership-aware container cleanup ──
def _owner(run_dir: Path, pid: int, created: float):
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "owner.json").write_text(json.dumps({"pid": pid, "created": created}))


def test_containers_to_remove_is_ownership_aware(tmp_path):
    live = {111: 1000.0}  # pid -> creation time of the live processes
    info = lambda pid: {"pid": pid, "created": live[pid], "cmdline": "", "cwd": None} if pid in live else None
    _owner(tmp_path / "cc-sandbox-e2e-live", 111, 1000.0)  # concurrent sandbox: owner alive
    _owner(tmp_path / "cc-sandbox-e2e-dead", 222, 1000.0)  # crashed: owner dead
    _owner(tmp_path / "cc-sandbox-e2e-reused", 111, 5.0)  # PID reused by another process
    lines = ["cc-sandbox-e2e-live\t1\t111", "cc-sandbox-e2e-dead\t1\t222", "cc-sandbox-e2e-reused\t1\t111",
             "cc-sandbox-e2e-noowner\t1\t333",  # owner.json gone
             "foo-cc-sandbox-e2e-x\t1\t222",  # decoy name
             "cc-sandbox-e2e-nolabel\t\t222",  # our prefix, no label
             "qgraph-app-postgres-1\t\t"]
    out = recovery.containers_to_remove(lines, tmp_path, info)
    assert sorted(out) == ["cc-sandbox-e2e-dead", "cc-sandbox-e2e-noowner", "cc-sandbox-e2e-reused"]


def test_remove_stale_only_removes_selected(tmp_path):
    calls = []

    def docker(*args, check=True, timeout=120):
        calls.append(args)
        out = "cc-sandbox-e2e-gone\t1\t9\nfoo-cc-sandbox-e2e-x\t1\t9\n" if args[0] == "ps" else ""
        return subprocess.CompletedProcess(args, 0, out, "")
    removed = sbx_pg.remove_stale(tmp_path, docker=docker, info_fn=lambda pid: None)
    assert removed == ["cc-sandbox-e2e-gone"]
    assert [c for c in calls if c[0] == "rm"] == [("rm", "-f", "cc-sandbox-e2e-gone")]
    assert any("label=cc-sandbox-e2e=1" in a for a in calls[0])


def test_postgres_uses_only_its_own_name(cfg):
    calls = []

    def docker(*args, check=True, timeout=120):
        calls.append(args)
        if args[0] == "run":
            raise subprocess.TimeoutExpired("docker", timeout)
        return subprocess.CompletedProcess(args, 0, "", "")
    p = sbx_pg.SandboxPostgres(cfg, docker=docker)
    with pytest.raises(RuntimeError, match="timed out"):
        p.start()
    assert calls[-1] == ("rm", "-f", cfg.container_name)  # removed by name on a run timeout
    run = calls[0]
    assert f"cc-sandbox-e2e=1" in run and f"cc-sandbox-owner-pid={os.getpid()}" in run
    calls.clear()
    p.wait_ready = lambda timeout=60: None
    p.down()
    p.up()
    assert calls == [("stop", "-t", "2", cfg.container_name), ("start", cfg.container_name)]


# ── 3. hard-kill recovery ──
def _rec(pid=500, created=100.0, cmd="C:/py.exe -c x --cc-sandbox-run=C:/T/cc-sandbox-e2e-a", cwd="C:/T/cc-sandbox-e2e-a"):
    return {"name": "proxy", "pid": pid, "created": created, "cmdline": cmd, "cwd": cwd}


def test_matches_requires_every_identity_field():
    rec = _rec()
    ok = {"pid": 500, "created": 100.5, "cmdline": '"C:\\py.exe" -c x --cc-sandbox-run=C:\\T\\cc-sandbox-e2e-a',
          "cwd": "C:\\T\\cc-sandbox-e2e-a\\"}
    assert recovery.matches(rec, ok)
    assert recovery.matches(rec, dict(ok, cwd=None))  # cwd unreadable: the run-dir command line still decides
    assert not recovery.matches(rec, None)  # dead
    assert not recovery.matches(rec, dict(ok, created=200.0))  # PID reused
    assert not recovery.matches(rec, dict(ok, cmdline="C:/py.exe -c x --cc-sandbox-run=C:/T/cc-sandbox-e2e-b"))
    assert not recovery.matches(rec, dict(ok, cmdline="C:/Windows/notepad.exe"))
    assert not recovery.matches(rec, dict(ok, cwd="C:/Users/someone"))
    assert not recovery.matches(dict(rec, cmdline=""), ok)


def test_recover_stale_runs_kills_only_matching_children_of_dead_owners(tmp_path):
    procs = {
        111: {"pid": 111, "created": 1.0, "cmdline": "harness", "cwd": None},  # live owner
        501: {"pid": 501, "created": 50.0, "cmdline": "C:/py -c x --cc-sandbox-run=D", "cwd": None},  # our orphan
        502: {"pid": 502, "created": 999.0, "cmdline": "C:/py -c x --cc-sandbox-run=D", "cwd": None},  # reused PID
        601: {"pid": 601, "created": 60.0, "cmdline": "C:/py -c y --cc-sandbox-run=L", "cwd": None},  # live run's
    }
    dead, live = tmp_path / "cc-sandbox-e2e-dead", tmp_path / "cc-sandbox-e2e-live"
    _owner(dead, 222, 1.0)
    (dead / "pids.json").write_text(json.dumps([
        {"pid": 501, "created": 50.0, "cmdline": "C:/py -c x --cc-sandbox-run=D", "cwd": str(dead)},
        {"pid": 502, "created": 51.0, "cmdline": "C:/py -c x --cc-sandbox-run=D", "cwd": str(dead)},
        {"pid": 503, "created": 52.0, "cmdline": "gone", "cwd": str(dead)}]))
    _owner(live, 111, 1.0)
    (live / "pids.json").write_text(json.dumps([{"pid": 601, "created": 60.0,
                                                 "cmdline": "C:/py -c y --cc-sandbox-run=L", "cwd": str(live)}]))
    (tmp_path / "other-dir").mkdir()
    killed = []
    out = recovery.recover_stale_runs(tmp_path, info_fn=procs.get, kill_fn=killed.append, log=lambda *_: None)
    assert killed == [501]
    assert out["removed"] == ["cc-sandbox-e2e-dead"]
    assert not dead.exists() and live.exists() and (tmp_path / "other-dir").exists()


def test_job_object_is_best_effort():
    job = recovery.JobObject()
    if sys.platform == "win32":
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            assert job.assign(p) in (True, False)  # never raises
        finally:
            p.kill()
            p.wait()
    else:
        assert job.handle is None and job.assign(None) is False


def test_proc_info_reads_own_process():
    me = recovery.proc_info(os.getpid())
    assert me and me["created"] > 0 and "python" in me["cmdline"].lower()
    assert recovery.proc_info(2 ** 31 - 7) is None


# ── 4. mutation-style sanity checks of scenario verifiers ──
def test_smoke_verifier_fails_on_wrong_rows():
    sid = "6c5d3ea4-5fb6-4ae1-8673-8d2b13d4e214"
    good = {"run_id": sid, "client": "claude_code", "requests": 1, "input_tokens": 321, "output_tokens": 17}
    ck = Checks()
    sc_smoke.verify_run(ck, good, sid)
    assert not ck.failed
    for bad in (dict(good, run_id="other"), dict(good, client="codex"), dict(good, requests=2),
                dict(good, input_tokens=642)):
        ck = Checks()
        sc_smoke.verify_run(ck, bad, sid)
        assert ck.failed, bad
    ck = Checks()
    sc_smoke.verify_usage_payload(ck, {"totals": {"requests": 1, "input_tokens": 321, "output_tokens": 17}})
    assert not ck.failed
    for bad in ({"error": "No database"}, {"totals": {"requests": 3, "input_tokens": 963, "output_tokens": 51}}, {}):
        ck = Checks()
        sc_smoke.verify_usage_payload(ck, bad)
        assert ck.failed, bad


def test_upstream_error_verifier_fails_on_wrong_steps():
    steps = [{"action": a, "detail": {"status": s}} for a, s in sc_err.EXPECTED_FORWARD]
    ck = Checks()
    sc_err.verify_forward_steps(ck, steps)
    assert not ck.failed
    for bad in (steps + [{"action": "warned", "detail": {"status": 429}}],  # another run's step leaked in
                steps[1:], list(reversed(steps)), [dict(s, action="passed") for s in steps]):
        ck = Checks()
        sc_err.verify_forward_steps(ck, bad)
        assert ck.failed


def test_codex_verifier_fails_on_wrong_rows():
    u = {"input_tokens": 777, "output_tokens": 44, "harness": "codex"}
    run = {"client": "codex", "requests": 1, "input_tokens": 777}
    ck = Checks()
    sc_codex.verify_codex(ck, [u], run)
    assert not ck.failed
    for rows, r in (([u, u], run), ([], run), ([dict(u, harness="claude-code")], run),
                    ([u], dict(run, client="claude_code")), ([u], None), ([u], dict(run, requests=2))):
        ck = Checks()
        sc_codex.verify_codex(ck, rows, r)
        assert ck.failed


# ── 5. fake upstream hooks (no proxy) ──
@pytest.fixture
def fake():
    f = FakeUpstream("127.0.0.1", 0).start()
    yield f
    f.stop()


def _post(fake, path, body, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", fake.port, timeout=timeout)
    c.request("POST", path, json.dumps(body), {"content-type": "application/json"})
    return c, c.getresponse()


def _events(raw: bytes):
    out = []
    for chunk in raw.decode("utf-8", "replace").split("\n\n"):
        ev = [l[6:].strip() for l in chunk.splitlines() if l.startswith("event:")]
        data = [l[5:].strip() for l in chunk.splitlines() if l.startswith("data:")]
        if ev and data:
            out.append((ev[0], json.loads(data[0])))
    return out


MSG = {"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True}
RESP = {"model": "m", "input": [], "stream": True}


def test_fake_messages_stream_is_rich(fake):
    fake.enqueue("messages", {"blocks": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "hi"},
                                         {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}],
                              "usage": {"input_tokens": 9, "output_tokens": 4, "cache_read_input_tokens": 5,
                                        "cache_creation_input_tokens": 3}})
    _c, r = _post(fake, "/v1/messages", MSG)
    evs = _events(r.read())
    names = [e for e, _ in evs]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    usage = evs[-2][1]["usage"]
    assert usage == {"input_tokens": 9, "output_tokens": 4, "cache_read_input_tokens": 5,
                     "cache_creation_input_tokens": 3}
    deltas = {d["delta"]["type"] for e, d in evs if e == "content_block_delta"}
    assert {"thinking_delta", "signature_delta", "text_delta", "input_json_delta"} <= deltas
    assert fake.requests_for("messages")[0]["body"]["messages"][0]["content"] == "x"


def test_fake_responses_stream_is_rich(fake):
    fake.enqueue("responses", {"blocks": [{"type": "reasoning", "text": "r"},
                                          {"type": "function_call", "name": "update_plan", "arguments": {"plan": []}},
                                          {"type": "shell_call", "command": ["ls"]},
                                          {"type": "message", "text": "done"}]})
    _c, r = _post(fake, "/v1/responses", RESP)
    names = [e for e, _ in _events(r.read())]
    for n in ("response.created", "response.in_progress", "response.content_part.added",
              "response.content_part.done", "response.output_text.delta", "response.output_text.done",
              "response.function_call_arguments.delta", "response.function_call_arguments.done",
              "response.reasoning_summary_text.delta", "response.output_item.done"):
        assert n in names, n
    assert names[-1] == "response.completed"


def test_fake_hold_headers(fake):
    fake.enqueue("messages", {"hold_headers": 0.8})
    t = time.time()
    _c, r = _post(fake, "/v1/messages", dict(MSG, stream=False))
    assert r.status == 200 and time.time() - t >= 0.75


@pytest.mark.parametrize("where", ["headers", "stream"])
def test_fake_stall_until_released(fake, where):
    fake.enqueue("messages", {"stall": where})
    result = {}

    def call():
        _c, r = _post(fake, "/v1/messages", MSG, timeout=30)
        result["raw"] = r.read()
    th = threading.Thread(target=call)
    th.start()
    assert fake.stalled.wait(5)
    time.sleep(0.3)
    assert "raw" not in result and th.is_alive()
    st, _h, _b = __import__("scripts.sandbox_e2e.harness", fromlist=["http"]).http(
        "POST", fake.url + "/__release", {})
    assert st == 200
    th.join(10)
    assert [e for e, _ in _events(result["raw"])][-1] == "message_stop"


def test_fake_truncate_after(fake):
    fake.enqueue("messages", {"blocks": [{"type": "text", "text": "abcdef"}], "truncate_after": 3})
    _c, r = _post(fake, "/v1/messages", MSG)
    try:
        raw = r.read()
    except (http.client.IncompleteRead, ConnectionError) as e:
        raw = getattr(e, "partial", b"")
    names = [e for e, _ in _events(raw)]
    assert len(names) <= 3 and "message_stop" not in names


def test_fake_truncate_responses_before_completed(fake):
    fake.enqueue("responses", {"blocks": [{"type": "message", "text": "abc"}], "truncate_after": 4})
    _c, r = _post(fake, "/v1/responses", RESP)
    try:
        raw = r.read()
    except (http.client.IncompleteRead, ConnectionError) as e:
        raw = getattr(e, "partial", b"")
    assert "response.completed" not in [e for e, _ in _events(raw)]


def test_fake_abort(fake):
    fake.enqueue("messages", {"abort": True})
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError, http.client.BadStatusLine)):
        _post(fake, "/v1/messages", MSG)


def test_fake_stream_error(fake):
    fake.enqueue("messages", {"blocks": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
                              "stream_error": True})
    _c, r = _post(fake, "/v1/messages", MSG)
    evs = _events(r.read())
    assert evs[-1][0] == "error" and evs[-1][1]["error"]["type"] == "overloaded_error"
    assert "message_stop" not in [e for e, _ in evs]


def test_fake_raw_error_body(fake):
    fake.enqueue("messages", {"status": 502, "content_type": "text/html",
                              "body": "<html><pre>Traceback: KeyError('x')</pre></html>"})
    _c, r = _post(fake, "/v1/messages", MSG)
    assert r.status == 502 and r.getheader("content-type") == "text/html"
    assert b"Traceback" in r.read()


def test_fake_chunked_stream(fake):
    fake.enqueue("messages", {"blocks": [{"type": "text", "text": "chunky"}], "chunked": True})
    _c, r = _post(fake, "/v1/messages", MSG)
    assert r.getheader("transfer-encoding") == "chunked"
    assert [e for e, _ in _events(r.read())][-1] == "message_stop"  # http.client decodes the chunks


def test_fake_chat_stream_and_truncate(fake):
    body = {"model": "m", "messages": [], "stream": True, "stream_options": {"include_usage": True}}
    fake.enqueue("chat", {"blocks": [{"type": "text", "text": "abcdef", "chunks": 2}],
                          "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
    _c, r = _post(fake, "/v1/chat/completions", body)
    raw = r.read().decode()
    assert raw.rstrip().endswith("data: [DONE]") and '"finish_reason": "stop"' in raw and '"prompt_tokens": 5' in raw
    fake.enqueue("chat", {"blocks": [{"type": "text", "text": "abcdef"}], "truncate_after": 2})
    _c, r = _post(fake, "/v1/chat/completions", body)
    try:
        raw = r.read()
    except (http.client.IncompleteRead, ConnectionError) as e:
        raw = getattr(e, "partial", b"")
    assert b"[DONE]" not in raw and b'"finish_reason": "stop"' not in raw


def test_fake_sees_peer_close_and_refuses(fake):
    fake.enqueue("messages", {"blocks": [{"type": "text", "text": "x" * 200, "chunks": 100, "chunk_delay": 0.05}]})
    out = raw_request(fake.url + "/v1/messages", json.dumps(MSG).encode(), {"content-type": "application/json"},
                      disconnect_after_events=3)
    assert out["status"] == 200
    deadline = time.time() + 5
    rec = fake.requests_for("messages")[-1]
    while time.time() < deadline and rec["peer_closed"] is None:
        time.sleep(0.05)
    assert rec["peer_closed"] is not None and rec["peer_closed"] - out["t_end"] < 2
    fake.refuse_connections()
    try:
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", fake.port), timeout=5).close()
    finally:
        fake.resume_connections()
    st, _h, _b = __import__("scripts.sandbox_e2e.harness", fromlist=["http"]).http("GET", fake.url + "/")
    assert st == 200


def test_client_trickle_stops_when_answered_early():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _a = srv.accept()
        conn.recv(4096)  # the head and at most the first chunk
        conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\nConnection: close\r\n\r\nno")
        time.sleep(0.5)
        conn.close()
    th = threading.Thread(target=serve, daemon=True)
    th.start()
    out = raw_request(f"http://127.0.0.1:{port}/v1/messages", b"y" * 100000, {}, slow_body=(50, 0.2))
    srv.close()
    assert out["status"] == 401 and out["first_byte"] < 1.0 and out["body_sent"] <= 2000


def test_result_verdicts():
    from scripts.sandbox_e2e.harness import Check, Result
    f, p = Check("x", "fail"), Check("y", "pass")
    assert Result([f, p], requires="hardening Task 3", capable=False).verdict == "EXPECTED-FAIL"
    assert Result([f, p], requires="hardening Task 3", capable=True).verdict == "FAIL"
    assert Result([f, p]).verdict == "FAIL"
    r = Result([p], requires="hardening Task 3", capable=False)
    assert r.verdict == "PASS" and "UNEXPECTED PASS" in r.note
    assert Result([Check("s", "skip")]).verdict == "SKIP"


def test_db_replay_verifier_fails_on_duplicates():
    from scripts.sandbox_e2e.scenarios import db_down_then_replay as d
    ck = Checks()
    row = {"request_id": "r1", "input_tokens": d.INPUT, "output_tokens": d.OUTPUT}
    d.verify_replayed(ck, [dict(row) for _ in range(d.CALLS)])
    assert ck.failed
    ck = Checks()
    d.verify_drained(ck, {"outbox_backlog": 0, "backlog_age_s": 3, "mandatory_quarantined": 0})
    assert ck.failed


def test_proxy_env_limits_are_numeric_allow_listed(cfg):
    env = sbx_procs.proxy_env(cfg, {"CC_UPSTREAM_HEADER_TIMEOUT": "2"})
    assert env["CC_UPSTREAM_HEADER_TIMEOUT"] == "2"
    for bad in ({"CC_UPSTREAM": "http://127.0.0.1:8760"}, {"CC_UPSTREAM_IDLE_TIMEOUT": "http://x"}):
        with pytest.raises(sbx_config.UnsafeConfig):
            sbx_procs.proxy_env(cfg, bad)


def test_client_slow_body_and_slow_headers(fake):
    body = json.dumps(dict(MSG, stream=False)).encode()
    t = time.time()
    out = raw_request(fake.url + "/v1/messages", body, {"content-type": "application/json"},
                      slow_body=(4, 0.2), slow_headers=True)
    assert out["status"] == 200 and out["error"] is None and time.time() - t >= 0.6
    assert fake.requests_for("messages")[-1]["body"]["model"] == "m"


def test_client_disconnect_after(fake):
    fake.enqueue("messages", {"blocks": [{"type": "text", "text": "x" * 3000, "chunk_delay": 0.05}]})
    out = raw_request(fake.url + "/v1/messages", json.dumps(MSG).encode(), {"content-type": "application/json"},
                      disconnect_after=200)
    assert out["status"] == 200 and len(out["raw"]) <= 200


def test_opener_ignores_user_proxy(monkeypatch, fake):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # would fail if used
    from scripts.sandbox_e2e.harness import http as h
    st, _hd, _b = h("GET", fake.url + "/")
    assert st == 200


# ── scenarios ──
def _skip_reason():
    if os.environ.get("CC_SANDBOX_E2E") != "1":
        return "set CC_SANDBOX_E2E=1 to run the sandbox e2e scenarios"
    if not sbx_pg.docker_available():
        return "Docker is not available"
    return None


@pytest.fixture(scope="module")
def sandbox():
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    from scripts.sandbox_e2e.harness import Sandbox
    cfg = sbx_config.SandboxConfig(worktree=Path(os.environ.get("CC_SANDBOX_WORKTREE") or ROOT))
    try:
        sbx_config.check_safe(cfg)
    except sbx_config.UnsafeConfig as e:
        pytest.skip(f"worktree not runnable: {e}")
    with Sandbox(cfg, log=lambda *_: None) as sb:
        yield sb


@pytest.mark.sandbox_e2e
@pytest.mark.slow
@pytest.mark.parametrize("name", list(SCENARIOS))
def test_scenario(sandbox, name):
    checks = sandbox.run(SCENARIOS[name])
    fails = [c for c in checks if c.status == "fail"]
    if checks.verdict == "EXPECTED-FAIL":
        pytest.xfail(f"{checks.note}: " + "; ".join(c.name for c in fails)[:500])
    assert not fails, "\n".join(f"{c.name}: {c.detail}" for c in fails)
    if not any(c.status == "pass" for c in checks):
        pytest.skip("; ".join(c.detail for c in checks if c.status == "skip"))
