"""Sandbox lifecycle, scripted clients and the assertion DSL scenarios use."""
from __future__ import annotations

import atexit
import dataclasses
import json
import select
import shutil
import signal
import socket
import struct
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import pg, procs, recovery
from .config import SandboxConfig, check_dsn
from .fake_upstream import FakeUpstream

CLAUDE_UA = "claude-cli/2.0.14 (external, cli)"
CODEX_UA = "codex_cli_rs/0.46.0 (Windows 10.0.26200; x86_64) codex"
OPENER = procs.OPENER  # ProxyHandler({}): never a user / system proxy


class Skip(Exception):
    """Raised by ctx.skip(reason): the scenario (or the rest of it) does not apply to this worktree."""


@dataclasses.dataclass
class Check:
    name: str
    status: str  # pass | fail | skip
    detail: str = ""


# ── HTTP ──
def http(method: str, url: str, body=None, headers=None, timeout=60):
    """(status, headers, raw bytes). Never raises on HTTP status. No proxy."""
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
    if data is not None and not req.has_header("Content-type"):
        req.add_header("content-type", "application/json")
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


def raw_request(url: str, body: bytes, headers: dict, *, slow_body=None, slow_headers=False,
                disconnect_after=None, disconnect_after_events=None, timeout=60.0) -> dict:
    """A hand-rolled HTTP/1.1 POST for the hardening scenarios.

    slow_body=(chunks, interval): the body is sent in `chunks` pieces, `interval` s apart (a trickled body; with
    slow_headers=True the header lines are trickled too: slowloris before auth). While the body trickles, the
    socket is watched: when the proxy answers early (a refusal before reading the body), sending stops and the
    answer is read, so it is never lost to a reset from writing into a closed connection.
    disconnect_after=n: read n response bytes, then reset the connection (a client vanishing mid-stream).
    disconnect_after_events=n: the same after n complete SSE events (blank-line separated) of the response body.
    Returns {"status", "raw" (bytes read), "error" (exception name or None), "elapsed", "first_byte" (s from the
    start to the first response byte, None if none), "body_sent" (body bytes written), "t_end" (time.time() when
    the socket was closed)}."""
    u = urllib.parse.urlsplit(url)
    t0 = time.time()
    head = [f"POST {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1", f"Host: {u.hostname}:{u.port}",
            f"Content-Length: {len(body)}", "Connection: close"] + [f"{k}: {v}" for k, v in headers.items()]
    out = {"status": None, "raw": b"", "error": None, "elapsed": 0.0, "first_byte": None, "body_sent": 0,
           "t_end": None}
    s = socket.create_connection((u.hostname, u.port), timeout=timeout)
    buf = b""

    def answered(wait):
        r, _w, _x = select.select([s], [], [], max(0.0, wait))
        return bool(r)

    try:
        chunks, interval = slow_body or (1, 0.0)
        early = False
        if slow_headers:
            for line in head:
                s.sendall((line + "\r\n").encode())
                if answered(interval):
                    early = True
                    break
            if not early:
                s.sendall(b"\r\n")
        else:
            s.sendall(("\r\n".join(head) + "\r\n\r\n").encode())
        size = max(1, -(-len(body) // max(1, int(chunks))))
        i = 0
        while not early and i < len(body):
            if slow_body and answered(0):
                break
            try:
                s.sendall(body[i:i + size])
            except OSError:  # the proxy answered and closed: read what it sent
                break
            out["body_sent"] = min(len(body), i + size)
            i += size
            if i < len(body) and slow_body and answered(interval):
                break
        while True:
            if disconnect_after is not None and len(buf) >= int(disconnect_after):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                break
            if disconnect_after_events is not None and b"\r\n\r\n" in buf:
                payload = buf.split(b"\r\n\r\n", 1)[1].replace(b"\r\n", b"\n")
                if payload.count(b"\n\n") >= int(disconnect_after_events):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    break
            want = 65536 if disconnect_after is None else max(1, int(disconnect_after) - len(buf))
            data = s.recv(min(65536, want))
            if not data:
                break
            if out["first_byte"] is None:
                out["first_byte"] = time.time() - t0
            buf += data
    except Exception as e:
        out["error"] = type(e).__name__
    finally:
        out["raw"] = buf
        s.close()
        out["t_end"] = time.time()
        out["elapsed"] = out["t_end"] - t0
    line = out["raw"].split(b"\r\n", 1)[0].split()
    if len(line) >= 2 and line[1].isdigit():
        out["status"] = int(line[1])
    return out


class Client:
    """A scripted coding-agent client talking to the sandbox proxy."""

    def __init__(self, proxy_url: str, user_agent: str, session_id: str | None = None):
        self.proxy_url, self.ua = proxy_url, user_agent
        self.session_id = session_id or str(uuid.uuid4())

    def messages_body(self, messages, *, stream=True, tools=None, model="claude-sonnet-4-5", system=None,
                      max_tokens=1024):
        body = {"model": model, "max_tokens": max_tokens, "messages": messages, "stream": stream,
                "metadata": {"user_id": f"user_sandbox_account__session_{self.session_id}"}}
        if tools is not None:
            body["tools"] = tools
        if system is not None:
            body["system"] = system
        return body

    def messages_headers(self):
        return {"user-agent": self.ua, "x-api-key": "sk-ant-sandbox-fake-key", "anthropic-version": "2023-06-01",
                "x-claude-code-session-id": self.session_id, "anthropic-beta": "prompt-caching-2024-07-31",
                "content-type": "application/json"}

    def messages(self, messages, *, extra_headers=None, slow_body=None, slow_headers=False, disconnect_after=None,
                 disconnect_after_events=None, raw=False, **kw):
        """A Claude Code request. With slow_body / slow_headers / disconnect_after(_events) or raw=True it goes
        through raw_request and returns its dict instead of a Reply (raw=True: a stream that may end abruptly is
        read up to the close instead of raising; `Reply.from_raw` parses it)."""
        body, h = self.messages_body(messages, **kw), self.messages_headers()
        h.update(extra_headers or {})
        if raw or slow_body or slow_headers or disconnect_after is not None or disconnect_after_events is not None:
            return raw_request(f"{self.proxy_url}/v1/messages", json.dumps(body).encode(), h, slow_body=slow_body,
                               slow_headers=slow_headers, disconnect_after=disconnect_after,
                               disconnect_after_events=disconnect_after_events)
        return Reply(*http("POST", f"{self.proxy_url}/v1/messages", body, h, timeout=120))

    def responses(self, input_items, *, stream=True, tools=None, model="gpt-5-codex", instructions="sandbox",
                  slow_body=None, disconnect_after=None, raw=False, extra_headers=None):
        body = {"model": model, "input": input_items, "stream": stream, "instructions": instructions,
                "tools": tools or [], "store": False, "prompt_cache_key": self.session_id}
        h = {"user-agent": self.ua, "authorization": "Bearer sk-sandbox-fake-key", "originator": "codex_cli_rs",
             "session_id": self.session_id, "content-type": "application/json"}
        h.update(extra_headers or {})
        if raw or slow_body or disconnect_after is not None:
            return raw_request(f"{self.proxy_url}/v1/responses", json.dumps(body).encode(), h, slow_body=slow_body,
                               disconnect_after=disconnect_after)
        return Reply(*http("POST", f"{self.proxy_url}/v1/responses", body, h, timeout=120))

    def chat(self, messages, *, stream=True, model="gpt-4o-mini", raw=False):
        """An OpenAI Chat Completions request (/v1/chat/completions), streamed with include_usage."""
        body = {"model": model, "messages": messages, "stream": stream}
        if stream:
            body["stream_options"] = {"include_usage": True}
        h = {"user-agent": "OpenAI/Python 1.51.0", "authorization": "Bearer sk-sandbox-fake-key",
             "content-type": "application/json"}
        if raw:
            return raw_request(f"{self.proxy_url}/v1/chat/completions", json.dumps(body).encode(), h)
        return Reply(*http("POST", f"{self.proxy_url}/v1/chat/completions", body, h, timeout=120))


@dataclasses.dataclass
class Reply:
    status: int
    headers: dict
    raw: bytes

    @property
    def text(self):
        return self.raw.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.raw)

    @classmethod
    def from_raw(cls, out: dict) -> "Reply":
        """A Reply from raw_request's dict: status, headers (lower-case names) and the body, de-chunked when the
        reply was chunked (a torn last chunk is kept as far as it got)."""
        raw = out.get("raw") or b""
        head, _sep, body = raw.partition(b"\r\n\r\n")
        headers = {}
        for line in head.split(b"\r\n")[1:]:
            k, _c, v = line.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        if headers.get("transfer-encoding", "").lower() == "chunked":
            dec, rest = b"", body
            while rest:
                size_line, _s, rest = rest.partition(b"\r\n")
                try:
                    n = int(size_line.split(b";")[0].strip() or b"0", 16)
                except ValueError:
                    break
                if n == 0:
                    break
                dec += rest[:n]
                rest = rest[n + 2:]
            body = dec
        return cls(out.get("status") or 0, headers, body)

    def sse_events(self):
        out = []
        for chunk in self.text.split("\n\n"):
            for line in chunk.splitlines():
                if line.startswith("data:"):
                    try:
                        out.append(json.loads(line[5:].strip()))
                    except Exception:
                        pass
        return out


# Standard tool definitions a Claude Code request carries.
CLAUDE_TOOLS = [
    {"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
    for n in ("Bash", "Read", "TodoWrite", "ExitPlanMode", "Task")
]


class Checks:
    """The assertion DSL without any sandbox: scenarios' pure verifiers take one of these, so their logic can be
    run against rows that must fail (the mutation tests in python/tests/test_sandbox_e2e.py)."""

    def __init__(self):
        self.checks: list[Check] = []

    def check(self, name: str, cond, detail: str = "") -> bool:
        ok = bool(cond)
        self.checks.append(Check(name, "pass" if ok else "fail", "" if ok else str(detail)[:800]))
        return ok

    def eq(self, name, actual, expected):
        return self.check(name, actual == expected, f"expected {expected!r}, got {actual!r}")

    def ge(self, name, actual, minimum):
        try:
            ok = actual is not None and actual >= minimum
        except TypeError:
            ok = False
        return self.check(name, ok, f"expected >= {minimum!r}, got {actual!r}")

    def skip_check(self, name, reason):
        self.checks.append(Check(name, "skip", reason))

    def skip(self, reason):
        raise Skip(reason)

    @property
    def failed(self):
        return [c for c in self.checks if c.status == "fail"]


class Context(Checks):
    """What a scenario sees: the fake upstream, clients, the sandbox DB and dashboard, and the DSL."""

    def __init__(self, sandbox: "Sandbox", scenario: str):
        super().__init__()
        self.sb, self.cfg, self.fake = sandbox, sandbox.cfg, sandbox.fake
        self.scenario = scenario
        self.started = time.time()
        self.db_t0 = self.sql("SELECT now() AS t")[0]["t"]  # scope time-windowed queries to this scenario
        self.nonce = uuid.uuid4().hex[:12]  # put it in prompts to find this scenario's rows

    # clients
    def claude(self, session_id=None) -> Client:
        return Client(self.cfg.proxy_url, CLAUDE_UA, session_id)

    def codex(self, session_id=None) -> Client:
        return Client(self.cfg.proxy_url, CODEX_UA, session_id)

    # DB (sandbox only: the DSN is re-checked on every connect)
    def sql(self, query: str, params=()):
        import psycopg
        check_dsn(self.cfg.dsn, self.cfg)
        with psycopg.connect(self.cfg.dsn, connect_timeout=5) as conn:
            cur = conn.execute(query, params)
            if cur.description is None:
                return []
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def has_column(self, table: str, column: str) -> bool:
        return bool(self.sql("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
                             (table, column)))

    def has_table(self, table: str) -> bool:
        return bool(self.sql("SELECT 1 FROM information_schema.tables WHERE table_name=%s", (table,)))

    def wait_rows(self, query: str, params=(), *, min_rows=1, timeout=20.0, where=None):
        """Poll until the query returns >= min_rows rows (that pass `where`): recording is asynchronous."""
        deadline, rows = time.time() + timeout, []
        while time.time() < deadline:
            try:
                rows = self.sql(query, params)
            except Exception as e:  # table not created yet
                rows = []
                if "does not exist" not in str(e):
                    raise
            if where:
                rows = [r for r in rows if where(r)]
            if len(rows) >= min_rows:
                return rows
            time.sleep(0.5)
        return rows

    def run_steps(self, run_id, component=None):
        """This run's trace steps (cc_trace_steps joined through cc_spans.span_id -> run_id)."""
        q = ("SELECT t.* FROM cc_trace_steps t JOIN cc_spans s ON s.span_id = t.span_id WHERE s.run_id = %s"
             + (" AND t.component = %s" if component else "") + " ORDER BY t.id")
        return self.sql(q, (run_id, component) if component else (run_id,))

    # database outages (our own container, by its own name)
    def pg_down(self):
        self._pg_is_down = True
        self.sb.pg.down()

    def pg_up(self):
        self.sb.pg.up()
        self._pg_is_down = False

    # dashboard
    def dash(self, path: str):
        """GET a dashboard API path as the sandbox admin: (status, parsed JSON or text)."""
        st, _h, raw = http("GET", self.cfg.dashboard_url + path,
                           headers={"authorization": f"Bearer {self.sb.dash_token}"})
        try:
            return st, json.loads(raw)
        except Exception:
            return st, raw.decode("utf-8", "replace")

    def expect_rows(self, name, query, params=(), *, min_rows=1, timeout=20.0, where=None):
        rows = self.wait_rows(query, params, min_rows=min_rows, timeout=timeout, where=where)
        self.check(name, len(rows) >= min_rows, f"{len(rows)} row(s) after {timeout:.0f}s for: {query}")
        return rows

    def expect_dash(self, name, path, pred=None, *, timeout=15.0):
        """The dashboard API path answers 200 and pred(json) holds (polled)."""
        deadline, st, body = time.time() + timeout, None, None
        while time.time() < deadline:
            st, body = self.dash(path)
            if st == 200 and (pred is None or _safe(pred, body)):
                self.check(name, True)
                return body
            if st == 404:
                break
            time.sleep(0.7)
        self.check(name, False, f"GET {path} -> {st}: {str(body)[:400]}")
        return body

    # proxy settings and status
    def proxy_env(self, overrides: dict) -> bool:
        """Run the sandbox proxy with these extra variables (names must be in config.SANDBOX_ENV, values
        numeric). The proxy is restarted (our own process only) when they differ from what it runs with now.
        True when it restarted."""
        return self.sb.restart_proxy(dict(overrides))

    def proxy_status(self) -> dict:
        """GET /__cc_status of the sandbox proxy as JSON ({} when it does not answer JSON)."""
        try:
            st, _h, raw = http("GET", self.cfg.proxy_url + "/__cc_status", timeout=10)
            return json.loads(raw) if st == 200 else {}
        except Exception:
            return {}

    def in_thread(self, fn, timeout: float):
        """Run fn() in a thread and wait at most `timeout` s: (finished, result_or_exception). A call that does not
        finish is left running (the scenario must unblock it, e.g. ctx.fake.release()); join it with .join_late."""
        box = {}

        def target():
            try:
                box["result"] = fn()
            except BaseException as e:  # reported, never raised in the thread
                box["result"] = e
        th = threading.Thread(target=target, daemon=True)
        th.start()
        th.join(timeout)
        done = not th.is_alive()
        self._late = getattr(self, "_late", []) + ([] if done else [(th, box)])
        return done, box.get("result")

    def join_late(self, timeout: float = 30.0):
        """Wait for the calls in_thread left running (after the scenario released them); their results."""
        out = []
        for th, box in getattr(self, "_late", []):
            th.join(timeout)
            out.append(box.get("result"))
        self._late = []
        return out

    def proxy_alive(self):
        st, _h, _b = http("GET", self.cfg.proxy_url + "/__cc_status", timeout=10)
        return self.check("proxy still serving /__cc_status", st == 200 and self.sb.proxy.alive(), f"status {st}")


def _safe(pred, body):
    try:
        return bool(pred(body))
    except Exception:
        return False


class Sandbox:
    """Context manager: Postgres container + fake upstream + proxy + dashboard. Everything is torn down on exit,
    error, Ctrl-C or interpreter exit; a hard kill is covered by the job object and the next run's recovery."""

    def __init__(self, cfg: SandboxConfig, log=print):
        self.cfg, self.log = cfg, log
        self.pg = self.fake = self.proxy = self.dashboard = None
        self.dash_token = ""
        self._closed = threading.Event()

    def __enter__(self):
        cfg = self.cfg
        atexit.register(self.close)
        self._prev = {}
        for s in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, s) and threading.current_thread() is threading.main_thread():
                self._prev[s] = signal.signal(getattr(signal, s), self._on_signal)
        try:
            recovery.recover_stale_runs(cfg.temp_root, log=self.log)
            cfg.work_dir.mkdir(parents=True, exist_ok=True)
            recovery.write_owner(cfg.work_dir)
            info = procs.preflight(cfg)
            self.log(f"[sandbox] worktree {cfg.worktree} (core {info['core']})")
            stale = pg.remove_stale(cfg.temp_root)
            if stale:
                self.log(f"[sandbox] removed stale containers: {stale}")
            self.job = recovery.JobObject()
            self.log(f"[sandbox] postgres {cfg.container_name} on 127.0.0.1:{cfg.pg_port}")
            self.pg = pg.SandboxPostgres(cfg)
            self.pg.start()
            self.fake = FakeUpstream("127.0.0.1", cfg.upstream_port).start()
            self.log(f"[sandbox] fake upstream {cfg.upstream_url}")
            self.proxy = procs.start_proxy(cfg, self.job)
            self.log(f"[sandbox] proxy {cfg.proxy_url} pid {self.proxy.pid} (job: {self.proxy.in_job})")
            password = procs.create_admin(cfg)
            self.dashboard = procs.start_dashboard(cfg, self.job)
            self.log(f"[sandbox] dashboard {cfg.dashboard_url} pid {self.dashboard.pid}")
            st, _h, raw = http("POST", cfg.dashboard_url + "/api/auth/login",
                               {"username": "admin", "password": password})
            del password
            if st != 200:
                raise RuntimeError(f"sandbox admin sign-in failed: {st} {raw[:200]!r}")
            self.dash_token = json.loads(raw)["token"]
        except BaseException:
            self.close()
            raise
        return self

    def restart_proxy(self, extra: dict) -> bool:
        """Restart our own proxy with these extra env values (config.check_extra_env), when they differ from the
        running ones. True when it restarted."""
        from .config import check_extra_env
        check_extra_env(extra)
        if extra == getattr(self, "proxy_extra", {}):
            return False
        self.proxy.stop()
        self.proxy = procs.start_proxy(self.cfg, self.job, extra)
        self.proxy_extra = dict(extra)
        self.log(f"[sandbox] proxy restarted with {sorted(extra)} pid {self.proxy.pid}")
        return True

    def _on_signal(self, signum, frame):
        self.close()
        raise KeyboardInterrupt

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        for name in ("dashboard", "proxy"):
            p = getattr(self, name)
            if p is not None:
                try:
                    p.stop()
                except Exception as e:
                    self.log(f"[sandbox] stopping {name} failed: {e}")
        if self.fake is not None:
            self.fake.stop()
        if self.pg is not None:
            try:
                self.pg.stop()
            except Exception as e:
                self.log(f"[sandbox] removing container failed: {e}")
        if not self.cfg.keep_temp:
            shutil.rmtree(self.cfg.work_dir, ignore_errors=True)
        else:  # kept for debugging: mark the owner gone so the next run may clean it
            try:
                (self.cfg.work_dir / "owner.json").unlink()
            except Exception:
                pass
        for s, h in getattr(self, "_prev", {}).items():
            try:
                signal.signal(getattr(signal, s), h)
            except Exception:
                pass

    def capabilities(self) -> set:
        """The /__cc_status sections the running proxy reports (capability detection for REQUIRES scenarios)."""
        try:
            st, _h, raw = http("GET", self.cfg.proxy_url + "/__cc_status", timeout=10)
            body = json.loads(raw) if st == 200 else {}
        except Exception:
            body = {}
        return {k for k, v in body.items() if v is not None} if isinstance(body, dict) else set()

    def run(self, scenario_mod) -> "Result":
        """Run one scenario under its time limit (TIMEOUT_S, default 300 s). A scenario declaring REQUIRES (a plan
        task) and CAPABILITY (the /__cc_status section that task adds) is EXPECTED-FAIL on a proxy without it."""
        ctx = Context(self, scenario_mod.NAME)
        self.fake.clear()
        caps = self.capabilities()
        need = getattr(scenario_mod, "CAPABILITY", None)
        ctx.capable = need is None or need in caps
        limit = float(getattr(scenario_mod, "TIMEOUT_S", 300))

        def body():
            try:
                scenario_mod.run(ctx)
            except Skip as e:
                ctx.skip_check(scenario_mod.NAME, str(e))
            except Exception as e:
                ctx.checks.append(Check(f"{scenario_mod.NAME} raised", "fail",
                                        f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1200:]}"))
        th = threading.Thread(target=body, daemon=True, name=f"scenario-{scenario_mod.NAME}")
        th.start()
        th.join(limit)
        if th.is_alive():
            ctx.checks.append(Check(f"{scenario_mod.NAME} finished within {limit:.0f} s", "fail", "scenario timed out"))
        # never leave a stalled reply, a refused port, a call thread or short proxy limits for the next scenario
        self.fake.release()
        self.fake.resume_connections()
        ctx.join_late(30)
        th.join(30)
        try:
            self.pg.up() if self.pg is not None and getattr(ctx, "_pg_is_down", False) else None
        except Exception as e:
            self.log(f"[sandbox] pg up after scenario failed: {e}")
        if self.proxy.alive():
            try:
                self.restart_proxy({})
            except Exception as e:
                ctx.checks.append(Check("proxy env reset to defaults", "fail", str(e)))
        else:
            ctx.checks.append(Check("proxy process alive", "fail", self.proxy.tail()))
        return Result(ctx.checks, requires=getattr(scenario_mod, "REQUIRES", None), capable=ctx.capable)


class Result(list):
    """A scenario's checks plus its verdict: PASS, FAIL, SKIP, EXPECTED-FAIL (REQUIRES a task the proxy lacks and
    something failed) or PASS with an UNEXPECTED PASS note (it lacks the capability but every check passed)."""

    def __init__(self, checks, requires=None, capable=True):
        super().__init__(checks)
        self.requires, self.capable = requires, capable

    @property
    def verdict(self) -> str:
        fails = [c for c in self if c.status == "fail"]
        if fails:
            return "EXPECTED-FAIL" if (self.requires and not self.capable) else "FAIL"
        return "PASS" if any(c.status == "pass" for c in self) else "SKIP"

    @property
    def note(self) -> str:
        if self.verdict == "EXPECTED-FAIL":
            return f"EXPECTED FAIL (needs {self.requires})"
        if self.verdict == "PASS" and self.requires and not self.capable:
            return f"UNEXPECTED PASS (the proxy does not report the capability {self.requires} adds)"
        return ""
