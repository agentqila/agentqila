"""Load test for the request-path proxy (see docs/proxy-capacity.md).

Starts a stub provider and N proxy replicas on ephemeral ports (never 8741 / 8760), proxies in no-database mode
pointed at the stub, drives closed-loop load at stepped concurrency from client processes (round-robin across the
replicas, client side), and writes a JSON file plus a markdown table. Every process it starts is stopped at the end,
also on error, and the ports are checked to be free again.

  python benchmarks/proxy_load/run_load.py --replicas 1 2 --concurrency 1 4 16 64 --repeats 2 \
      --scenarios small,large --streams off,on --out-dir <scratch> --results benchmarks/proxy_load/results/x.json

Environment hygiene: the proxies run with CC_PROXY_NO_DB=1, no DSN of any kind, and HOME/USERPROFILE pointed at a
scratch folder (--home). Run it with the three DSN variables unset as well.
"""
from __future__ import annotations

import argparse
import atexit
import http.client
import json
import multiprocessing as mp
import os
import platform
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FORBIDDEN_PORTS = {8741, 8760}
sys.path.insert(0, str(HERE))
import payloads  # noqa: E402

try:
    import psutil
except ImportError:  # CPU columns are skipped, with a note in the results
    psutil = None

DSN_VARS = ("CC_METRICS_DSN", "CC_PROXY_DSN", "CC_TEST_POSTGRES_DSN")
#: The proxy's connection switches (docs/proxy-connections.md): inherited by the replicas from this process's
#: environment and recorded in the results, so a before/after pair is two runs that differ only in these.
SWITCH_VARS = ("CC_PROXY_KEEPALIVE", "CC_PROXY_KEEPALIVE_IDLE_S", "CC_PROXY_KEEPALIVE_MAX_REQUESTS",
               "CC_PROXY_UPSTREAM_POOL", "CC_PROXY_UPSTREAM_POOL_PER_HOST", "CC_PROXY_UPSTREAM_POOL_TOTAL",
               "CC_PROXY_UPSTREAM_POOL_IDLE_S")


# ---- small pure helpers (tested in test_run_load.py) --------------------------------------------------------------

def percentile(sorted_vals, q):
    """Linear-interpolated percentile (q in 0..100) of an ascending list; None when empty."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * q / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def classify_error(exc=None, status=None):
    """Error class of one failed request: an exception or a non-2xx status."""
    if status is not None:
        return f"http_{status}"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "connect_refused"
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                        http.client.RemoteDisconnected, http.client.IncompleteRead)):
        return "reset"
    return "other:" + type(exc).__name__


def summarize(samples, duration_s):
    """samples: list of (ok, err_class_or_None, total_s, ttfb_s) completed inside the measure window."""
    ok = sorted(s[2] for s in samples if s[0])
    ttfb = sorted(s[3] for s in samples if s[0] and s[3] is not None)
    errs = {}
    for s in samples:
        if not s[0]:
            errs[s[1]] = errs.get(s[1], 0) + 1
    ms = lambda v: None if v is None else round(v * 1000, 2)
    return {"ok": len(ok), "errors": errs, "error_count": sum(errs.values()),
            "rps_ok": round(len(ok) / duration_s, 2), "rps_all": round(len(samples) / duration_s, 2),
            "p50_ms": ms(percentile(ok, 50)), "p95_ms": ms(percentile(ok, 95)), "p99_ms": ms(percentile(ok, 99)),
            "mean_ms": ms(statistics.fmean(ok)) if ok else None,
            "ttfb_p50_ms": ms(percentile(ttfb, 50)), "ttfb_p95_ms": ms(percentile(ttfb, 95))}


def free_port(avoid=()):
    """A free TCP port on loopback, found by binding port 0; never one of the owner's real ports."""
    for _ in range(50):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        if p not in FORBIDDEN_PORTS and p not in avoid:
            return p
    raise RuntimeError("no free port")


def port_open(port, timeout=0.5):
    if port in FORBIDDEN_PORTS:
        raise RuntimeError(f"refusing to touch port {port}")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


# ---- client workers (separate processes, so the load generator is not one GIL) -----------------------------------

_POOLS = {}


def _init_worker(specs):
    for key, (kind, stream, openai) in specs.items():
        _POOLS[key] = payloads.pool(kind, stream, n=32, openai=openai)


def _path(openai):
    return "/v1/chat/completions" if openai else "/v1/messages"


def _worker(task):
    """Run `threads` closed-loop client threads against `ports` from `t_start` (wall) until `t_end`; samples whose
    completion falls in [t_measure, t_end) are returned. One process; returns (samples, reconnects, cpu_s)."""
    ports, key, openai, threads, t_measure, t_end, keepalive, timeout = task
    bodies = _POOLS[key]
    path = _path(openai)
    hdrs = {"Content-Type": "application/json", "x-api-key": "sk-ant-loadtest-not-a-key",
            "anthropic-version": "2023-06-01", "Authorization": "Bearer loadtest-not-a-key"}
    if not keepalive:
        hdrs["Connection"] = "close"
    out, lock, reconnects = [], threading.Lock(), [0]
    cpu0 = time.process_time()

    def run(tid):
        conns, i, k, mine = {}, tid, 0, []
        while True:
            now = time.time()
            if now >= t_end:
                break
            port = ports[(tid + k) % len(ports)]  # strict round-robin per thread
            body = bodies[i % len(bodies)]
            i += threads * 7 + 1  # bodies: a different stride, so bodies and replicas do not line up
            k += 1
            t0 = time.perf_counter()
            ttfb = None
            try:
                c = conns.get(port) if keepalive else None
                if c is None:
                    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
                    if keepalive:
                        conns[port] = c
                c.request("POST", path, body, hdrs)
                r = c.getresponse()
                ttfb = time.perf_counter() - t0
                r.read()
                total = time.perf_counter() - t0
                if r.will_close or not keepalive:
                    c.close()
                    conns.pop(port, None)
                    reconnects[0] += 1
                res = (True, None, total, ttfb) if 200 <= r.status < 300 else (False, classify_error(status=r.status), total, ttfb)
            except Exception as e:  # noqa: BLE001 - the class of failure is the result
                conns.pop(port, None)
                res = (False, classify_error(e), time.perf_counter() - t0, None)
                time.sleep(0.01)
            if time.time() >= t_measure:
                mine.append(res)
        for c in conns.values():
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        with lock:
            out.extend(mine)

    ts = [threading.Thread(target=run, args=(k,)) for k in range(threads)]
    wait = t_measure - time.time()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return out, reconnects[0], time.process_time() - cpu0


# ---- process management -------------------------------------------------------------------------------------------

class Procs:
    """Everything this run started; `stop_all` is idempotent and also runs at exit."""

    def __init__(self):
        self.items = []  # (name, Popen, port, logfile)
        atexit.register(self.stop_all)

    def start(self, name, cmd, env, port, log):
        f = open(log, "wb")
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        p = subprocess.Popen(cmd, env=env, cwd=str(REPO), stdout=f, stderr=subprocess.STDOUT, creationflags=flags)
        self.items.append((name, p, port, f))
        return p

    def stop_one(self, p):
        if p.poll() is not None:
            return
        try:
            if os.name == "nt":
                p.send_signal(subprocess.signal.CTRL_BREAK_EVENT)
            else:
                p.terminate()
            p.wait(timeout=8)
        except Exception:  # noqa: BLE001
            pass
        if p.poll() is None:
            if psutil:
                try:
                    for ch in psutil.Process(p.pid).children(recursive=True):
                        ch.kill()
                except Exception:  # noqa: BLE001
                    pass
            p.kill()
            try:
                p.wait(timeout=8)
            except Exception:  # noqa: BLE001
                pass

    def stop_all(self, only=None):
        keep = []
        for it in self.items:
            if only is not None and it[0] not in only:
                keep.append(it)
                continue
            self.stop_one(it[1])
            try:
                it[3].close()
            except Exception:  # noqa: BLE001
                pass
        self.items = keep

    def ports_listening(self):
        return [p for (_, _, p, _) in self.items if p and port_open(p)]


def clean_env(home):
    env = {k: v for k, v in os.environ.items() if k not in DSN_VARS}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData"), LOCALAPPDATA=str(home / "AppData"))
    return env


def proxy_env(base, rid, port, upstream_port, home):
    h = home / f"replica-{rid}"
    (h / "px").mkdir(parents=True, exist_ok=True)
    e = dict(base)
    e.update(HOME=str(h), USERPROFILE=str(h), APPDATA=str(h / "AppData"), LOCALAPPDATA=str(h / "AppData"),
             CC_PROXY_NO_DB="1", CC_PROXY_PORT=str(port), CC_PROXY_HOST="127.0.0.1",
             CC_UPSTREAM=f"http://127.0.0.1:{upstream_port}", CC_CONFIG_FILE=str(h / "cc.config.json"),
             CC_OUTBOX_DIR=str(h / "px" / "outbox"), CC_CHECKPOINT_DIR=str(h / "px" / "ck"),
             CC_HANDOFF_KEY_PATH=str(h / "px" / "handoff.key"), CC_PROXY_PROMPT_SCORING="0", CC_PROXY_OTEL="0",
             CC_REPLICA_ID=f"load-{rid}", PYTHONPATH=str(REPO / "python"))
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        e.pop(k, None)
    return e


def wait_ready(port, proc, timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            raise RuntimeError(f"process on port {port} exited early with {proc.returncode}")
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.request("GET", "/__cc_ready")
            if c.getresponse().status == 200:
                return time.time() - t0
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"port {port} not ready after {timeout}s")


#: The proxy's own timers (GET /__cc_metrics, Prometheus text): where a request's time goes inside the proxy.
TIMERS = {"lock_wait_ms": "cc_proxy_compression_lock_wait_seconds", "compression_ms": "cc_proxy_compression_duration_seconds",
          "upstream_headers_ms": "cc_proxy_upstream_latency_seconds"}


def parse_timers(text):
    """{timer: (sum_seconds, count)} from a Prometheus exposition, label sets added up; a missing timer is (0, 0)."""
    out = {}
    for key, name in TIMERS.items():
        tot = {"_sum": 0.0, "_count": 0.0}
        for line in text.splitlines():
            for suffix in tot:
                if line.startswith(name + suffix) and line[len(name + suffix):len(name + suffix) + 1] in (" ", "{"):
                    try:
                        tot[suffix] += float(line.rsplit(" ", 1)[1])
                    except ValueError:
                        pass
        out[key] = (tot["_sum"], tot["_count"])
    return out


def timers_delta(before, after):
    """Mean milliseconds per observation between two parse_timers() readings (None when nothing was observed)."""
    out = {}
    for key in TIMERS:
        n = after[key][1] - before[key][1]
        out[key] = round((after[key][0] - before[key][0]) / n * 1000, 2) if n > 0 else None
    return out


def get_timers(ports):
    """The timers of every replica added up; None when a replica does not answer (an older proxy, a timeout)."""
    tot = {k: (0.0, 0.0) for k in TIMERS}
    try:
        for port in ports:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", "/__cc_metrics")
            r = c.getresponse()
            body = r.read().decode("utf-8", "replace")
            c.close()
            if r.status != 200:
                return None
            for k, (a, b) in parse_timers(body).items():
                tot[k] = (tot[k][0] + a, tot[k][1] + b)
    except (OSError, http.client.HTTPException):
        return None
    return tot


def get_json(port, path, timeout=5):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    c.request("GET", path)
    return json.loads(c.getresponse().read())


# ---- scenarios ----------------------------------------------------------------------------------------------------

def scenario_specs(names, streams):
    """{key: (kind, stream, openai)}: key = '<kind>/<stream|plain>[/openai]'."""
    specs = {}
    for k in names:
        for s in streams:
            specs[f"{k}/{'stream' if s else 'nostream'}"] = (k, s, False)
    return specs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--replicas", type=int, nargs="+", default=[1, 2])
    ap.add_argument("--concurrency", type=int, nargs="+", default=[1, 4, 16, 64])
    ap.add_argument("--scenarios", default="small,large", help="comma list of: small, large, bulk")
    ap.add_argument("--streams", default="off,on")
    ap.add_argument("--keepalive", default="on", help="on, off or on,off (client side)")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--rep-offset", type=int, default=0, help="number added to the repeat label (to resume a run)")
    ap.add_argument("--duration", type=float, default=8.0, help="measure seconds per cell")
    ap.add_argument("--warmup", type=float, default=2.0)
    ap.add_argument("--stub-latency-ms", type=float, default=50.0)
    ap.add_argument("--stub-stream-ms", type=float, default=100.0)
    ap.add_argument("--client-procs", type=int, default=4)
    ap.add_argument("--proxy-python", default=str(REPO / ".venv" / "Scripts" / "python.exe"))
    ap.add_argument("--home", required=True, help="scratch HOME for the proxies (never your real one)")
    ap.add_argument("--out-dir", required=True, help="scratch folder for logs")
    ap.add_argument("--results", required=True, help="JSON results path")
    ap.add_argument("--min-free-gb", type=float, default=10.0)
    ap.add_argument("--no-direct", action="store_true", help="skip the direct-to-stub baselines")
    ap.add_argument("--extra-cells", default="", help="JSON list of extra cells {replicas,scenario,stream,keepalive,concurrency}")
    a = ap.parse_args(argv)

    home, out_dir = Path(a.home), Path(a.out_dir)
    home.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    Path(a.results).parent.mkdir(parents=True, exist_ok=True)
    names = [s for s in a.scenarios.split(",") if s]
    streams = [s == "on" for s in a.streams.split(",") if s]
    kas = [s == "on" for s in a.keepalive.split(",") if s]
    extra = json.loads(a.extra_cells) if a.extra_cells else []
    specs = scenario_specs(names, streams)
    specs.update(scenario_specs([e["scenario"] for e in extra], [e["stream"] for e in extra]))
    main_keys = list(scenario_specs(names, streams))
    machine = {"cpu_count": os.cpu_count(), "ram_gb": round(psutil.virtual_memory().total / 2**30, 1) if psutil else None,
               "os": platform.platform(), "python_client": sys.version.split()[0],
               "cpu": platform.processor(), "psutil": bool(psutil)}
    results = {"machine": machine, "args": vars(a), "started": time.strftime("%Y-%m-%d %H:%M:%S"), "cells": [],
               "proxy_switches": {k: os.environ[k] for k in SWITCH_VARS if k in os.environ},
               "notes": [] if psutil else ["psutil not installed: per-process CPU columns skipped"]}
    if os.environ.get("CC_PROXY_PORT") or any(os.environ.get(v) for v in DSN_VARS):
        results["notes"].append("environment had CC_* variables set; DSN variables are removed for children")

    def save():
        Path(a.results).write_text(json.dumps(results, indent=1))

    procs = Procs()
    pool = mp.Pool(a.client_procs, initializer=_init_worker, initargs=(specs,))
    base_env = clean_env(home)

    def free_gb():
        import shutil
        return shutil.disk_usage(str(out_dir)).free / 2**30

    def run_cell(label, ports, key, conc, keepalive, pids):
        t0 = time.time()
        t_measure, t_end = t0 + 1.0 + a.warmup, t0 + 1.0 + a.warmup + a.duration
        w = min(a.client_procs, conc)
        per = [conc // w + (1 if i < conc % w else 0) for i in range(w)]
        tasks = [(ports, key, False, n, t_measure, t_end, keepalive, 60.0) for n in per]
        # the proxy is a launcher process plus the interpreter it starts: count the whole tree of each replica
        trees = [[psutil.Process(p)] + psutil.Process(p).children(recursive=True) for p in pids] if psutil else []
        tcpu = lambda: [sum(sum(x.cpu_times()[:2]) for x in t) for t in trees]
        sproc = psutil.Process(stub.pid) if psutil and stub_ref else None
        scpu = lambda: sum(sproc.cpu_times()[:2]) if sproc else None
        res = pool.map_async(_worker, tasks, chunksize=1)
        cpu_a = cpu_b = None
        if psutil:
            while time.time() < t_measure:
                time.sleep(0.02)
            cpu_a = tcpu(); s_a = scpu()
            psutil.cpu_percent(None)
        w0 = time.time()
        while time.time() < t_end:
            time.sleep(0.02)
        sysu = psutil.cpu_percent(None) if psutil else None
        if psutil:
            cpu_b = tcpu(); s_b = scpu()
        wall = time.time() - w0
        parts = res.get(timeout=120)
        samples = [s for p in parts for s in p[0]]
        row = summarize(samples, a.duration)
        row.update(client_reconnects=sum(p[1] for p in parts), client_cpu_s=round(sum(p[2] for p in parts), 1))
        if psutil:
            row["proxy_cpu_cores"] = [round((b - x) / wall, 2) for x, b in zip(cpu_a, cpu_b)]
            if sproc:
                row["stub_cpu_cores"] = round((s_b - s_a) / wall, 2)
            row["proxy_rss_mb"] = [round(sum(x.memory_info().rss for x in t) / 2**20) for t in trees]
            row["system_cpu_pct"] = sysu
        return row

    stub_port = None
    stub = None
    stub_ref = False
    try:
        stub_port = free_port()
        stub = procs.start("stub", [sys.executable, str(HERE / "stub_upstream.py"), "--port", str(stub_port),
                                    "--latency-ms", str(a.stub_latency_ms), "--stream-ms", str(a.stub_stream_ms)],
                           base_env, stub_port, out_dir / "stub.log")
        stub_ref = True
        for _ in range(100):
            if port_open(stub_port):
                break
            time.sleep(0.1)
        for rep in range(1 + a.rep_offset, a.repeats + 1 + a.rep_offset):
            if free_gb() < a.min_free_gb:
                results["notes"].append(f"stopped: free disk under {a.min_free_gb} GB")
                break
            plan = []
            for n in a.replicas:
                cells = [(k, ka, c) for k in main_keys for ka in kas for c in a.concurrency]
                cells += [(f"{e['scenario']}/{'stream' if e['stream'] else 'nostream'}", e.get("keepalive", True), e["concurrency"])
                          for e in extra if e["replicas"] == n]
                plan.append((n, cells))
            if not a.no_direct:
                print(f"[rep {rep}] direct baselines", flush=True)
                for key in main_keys:
                    for c in a.concurrency:
                        row = run_cell("direct", [stub_port], key, c, True, [stub.pid])
                        results["cells"].append({"rep": rep, "replicas": 0, "scenario": key, "keepalive": True,
                                                 "concurrency": c, **row})
                        print(f"  direct {key} c={c}: {row['rps_ok']} rps p50={row['p50_ms']}ms err={row['error_count']}", flush=True)
                save()
            for n, cells in plan:
                ports = [free_port(avoid={stub_port}) for _ in range(n)]
                reps = []
                for i, p in enumerate(ports):
                    reps.append(procs.start(f"proxy{i}", [a.proxy_python, "-m", "context_compiler.proxy_main"],
                                            proxy_env(base_env, i, p, stub_port, home), p, out_dir / f"proxy-{rep}-{n}-{i}.log"))
                try:
                    for p, pr in zip(ports, reps):
                        t = wait_ready(p, pr)
                        print(f"[rep {rep}] replica on {p} ready after {t:.0f}s", flush=True)
                    for p in ports:  # warm each replica: first request is slow (lazy imports, caches)
                        for key in specs:
                            kind, st, _ = specs[key]
                            body = payloads.pool(kind, st, n=2, seed=777)[0]
                            for _ in range(2):
                                c = http.client.HTTPConnection("127.0.0.1", p, timeout=60)
                                c.request("POST", "/v1/messages", body, {"Content-Type": "application/json", "x-api-key": "sk-ant-loadtest-not-a-key", "anthropic-version": "2023-06-01"})
                                c.getresponse().read()
                    for key, ka, conc in cells:
                        if free_gb() < a.min_free_gb:
                            results["notes"].append(f"stopped: free disk under {a.min_free_gb} GB")
                            raise SystemExit("disk")
                        before = get_json(stub_port, "/__stub_stats")
                        t_before = get_timers(ports)
                        row = run_cell("proxy", ports, key, conc, ka, [p.pid for p in reps])
                        t_after = get_timers(ports)
                        if t_before is not None and t_after is not None:
                            # mean ms per request inside the proxy (warm-up included): waiting for the compression
                            # lock, holding it, and from sending upstream to the reply headers (the stub's latency
                            # plus whatever the proxy's own thread took to get scheduled)
                            row["proxy_timers"] = timers_delta(t_before, t_after)
                        stats = get_json(stub_port, "/__stub_stats")
                        row["stub_body_bytes_median"] = stats["body_bytes_median"]
                        # what the provider saw in this cell (warm-up included): requests per connection it accepted
                        row["stub_requests"] = stats["requests"] - before["requests"]
                        row["stub_connections"] = stats.get("connections", 0) - before.get("connections", 0)
                        results["cells"].append({"rep": rep, "replicas": n, "scenario": key, "keepalive": ka,
                                                 "concurrency": conc, **row})
                        print(f"[rep {rep}] n={n} {key} ka={ka} c={conc}: {row['rps_ok']} rps p50={row['p50_ms']} p95={row['p95_ms']} "
                              f"err={row['error_count']} cpu={row.get('proxy_cpu_cores')}", flush=True)
                        save()
                    # the proxy's own view of the compile cache, for the evidence
                    try:
                        status = [get_json(p, "/__cc_status", 30) for p in ports]
                        results.setdefault("compile_cache", []).append(
                            {"rep": rep, "replicas": n, "status": [s.get("compile_cache") for s in status]})
                        results.setdefault("connections", []).append(
                            {"rep": rep, "replicas": n, "status": [s.get("connections") for s in status]})
                    except Exception as e:  # noqa: BLE001 - a nicety; never lose the run for it
                        results["notes"].append(f"compile_cache status unavailable (rep {rep}, n={n}): {type(e).__name__}")
                finally:
                    procs.stop_all(only={f"proxy{i}" for i in range(n)})
        results["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    finally:
        try:
            pool.terminate()
        except Exception:  # noqa: BLE001
            pass
        all_ports = [p for (_, _, p, _) in procs.items]
        procs.stop_all()
        time.sleep(0.5)
        lingering = [p for p in set(all_ports + ([stub_port] if stub_port else [])) if p and port_open(p)]
        results["listeners_remaining_after_stop"] = lingering
        save()
        print("listeners remaining on our ports:", lingering or "none", flush=True)
    print(render_markdown(results))
    Path(a.results).with_suffix(".md").write_text(render_markdown(results))
    return 0


def render_markdown(results):
    """Table of per-cell medians over repeats with min-max spread."""
    m = results["machine"]
    lines = [f"Machine: {m['cpu_count']} logical CPUs ({m['cpu']}), {m['ram_gb']} GB RAM, {m['os']}.", ""]
    groups = {}
    for c in results["cells"]:
        groups.setdefault((c["replicas"], c["scenario"], c["keepalive"], c["concurrency"]), []).append(c)

    def rng(vals):
        vals = [v for v in vals if v is not None]
        if not vals:
            return "-"
        return f"{statistics.median(vals):g} ({min(vals):g}-{max(vals):g})"

    lines.append("| replicas | scenario | keep-alive | conc | n | req/s | p50 ms | p95 ms | p99 ms | errors | proxy CPU cores (per replica) |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for k in sorted(groups):
        g = groups[k]
        cpu = "-"
        if g[0].get("proxy_cpu_cores"):
            cpu = " / ".join(str(round(statistics.median(x["proxy_cpu_cores"][i] for x in g), 2)) for i in range(len(g[0]["proxy_cpu_cores"])))
        lines.append(f"| {'direct' if k[0] == 0 else k[0]} | {k[1]} | {'on' if k[2] else 'off'} | {k[3]} | {len(g)} | "
                     f"{rng([x['rps_ok'] for x in g])} | {rng([x['p50_ms'] for x in g])} | {rng([x['p95_ms'] for x in g])} | "
                     f"{rng([x['p99_ms'] for x in g])} | {sum(x['error_count'] for x in g)} | {cpu} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    mp.freeze_support()
    sys.exit(main())
