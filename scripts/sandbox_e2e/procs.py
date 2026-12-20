"""Start / stop the proxy and the dashboard of the worktree under test. Only PIDs started here are ever stopped."""
from __future__ import annotations

import json
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import recovery
from .config import SANDBOX_HOST, SandboxConfig, check_dsn, check_safe, child_env

REQUIRED_MODULES = ("psycopg", "httpx", "uvicorn", "fastapi")
_WIN = sys.platform == "win32"
#: Every harness HTTP call goes through this opener: no user / system proxy is ever used.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RUN_MARKER = "--cc-sandbox-run="

# Launchers: the run dir travels on the command line (RUN_MARKER), so a recorded child is unique per run.
# No double quotes or backslashes in the code, so the OS command line round-trips cleanly.
_PROXY = ("import runpy, sys, os; p = sys.argv[1]; sys.path.insert(0, os.path.dirname(p)); sys.argv = [p]; "
          "runpy.run_path(p, run_name='__main__')")
_DASH = ("import sys; from context_compiler.dashboard import main; "
         "main([a for a in sys.argv[1:] if not a.startswith('--cc-sandbox-run=')])")


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((SANDBOX_HOST, port)) == 0


def preflight(cfg: SandboxConfig) -> dict:
    """Safety checks, free ports, python packages and the import path of the worktree under test."""
    check_safe(cfg)
    busy = [p for p in (cfg.pg_port, cfg.upstream_port, cfg.proxy_port, cfg.dashboard_port) if port_in_use(p)]
    if busy:
        raise RuntimeError(f"sandbox ports already in use: {busy} (another sandbox run? pass other --*-port values)")
    probe = ("import importlib.util as u, json, context_compiler as c, context_compiler._core as k;"
             f"print(json.dumps({{'missing':[m for m in {list(REQUIRED_MODULES)!r} if u.find_spec(m) is None],"
             "'pkg':c.__file__,'core':k.__file__}))")
    r = subprocess.run([cfg.python, "-c", probe], env=child_env(cfg), cwd=str(cfg.work_dir), capture_output=True,
                       text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"{cfg.python} cannot import the worktree's context_compiler: "
                           f"{(r.stderr or r.stdout).strip()[-600:]}")
    info = json.loads(r.stdout.strip().splitlines()[-1])
    if info["missing"]:
        raise RuntimeError(f"{cfg.python} lacks {info['missing']}: install them into that venv "
                           f"(`{cfg.python} -m pip install {' '.join(info['missing'])}`)")
    wt_py = (Path(cfg.worktree).resolve() / "python").as_posix().lower()
    for k in ("pkg", "core"):
        if not Path(info[k]).resolve().as_posix().lower().startswith(wt_py):
            raise RuntimeError(f"context_compiler resolves to {info[k]}, not the worktree under test ({wt_py})")
    return info


class Managed:
    """A child process we started: log file in the run dir, recorded in pids.json, in the job object."""

    def __init__(self, name: str, argv: list, env: dict, cwd: Path, log: Path, job=None):
        self.name, self.log = name, log
        self._fh = open(log, "wb")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if _WIN else 0
        try:
            self.proc = subprocess.Popen(argv, env=env, cwd=str(cwd), stdout=self._fh, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, creationflags=flags, start_new_session=not _WIN)
        except BaseException:
            self._fh.close()
            raise
        self.pid = self.proc.pid
        self.in_job = bool(job and job.assign(self.proc))
        info = recovery.proc_info(self.pid) or {}
        cmdline = info.get("cmdline") or subprocess.list2cmdline(argv)
        recovery.record_child(cwd, name, self.pid, cmdline, str(cwd), info_fn=lambda _pid: info)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def tail(self, n=40) -> str:
        try:
            return "\n".join(self.log.read_text("utf-8", "replace").splitlines()[-n:])
        except Exception:
            return ""

    def stop(self, grace=8.0):
        if self.proc.poll() is None:
            try:  # graceful first: the proxy runs its final flushes
                self.proc.send_signal(signal.CTRL_BREAK_EVENT if _WIN else signal.SIGINT)
                self.proc.wait(timeout=grace)
            except Exception:
                pass
        if self.proc.poll() is None:
            recovery.kill_tree(self.pid)  # our own PID (and its children) only
            try:
                self.proc.wait(timeout=10)
            except Exception:
                pass
        self._fh.close()


def wait_http(url: str, proc: Managed, timeout: float, ok=(200, 401, 403)) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not proc.alive():
            raise RuntimeError(f"{proc.name} exited during start (code {proc.proc.returncode}):\n{proc.tail()}")
        try:
            with OPENER.open(url, timeout=2) as r:
                if r.status in ok:
                    return
        except urllib.error.HTTPError as e:
            if e.code in ok:
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"{proc.name} not ready at {url} after {timeout:.0f}s:\n{proc.tail()}")


def proxy_env(cfg: SandboxConfig, extra: dict | None = None) -> dict:
    """The proxy's environment; `extra` holds proxy limits only (config.check_extra_env: PROXY_LIMIT_ENV names,
    numeric values), set by ctx.proxy_env."""
    from .config import UPSTREAMS_MODE, check_extra_env, check_leak_env
    check_dsn(cfg.dsn, cfg)
    check_extra_env(extra or {})
    check_leak_env(cfg.extra_env, cfg)
    extra = dict(extra or {})
    mode = extra.pop(UPSTREAMS_MODE, None)
    if mode in ("dual", "chatgpt"):
        extra.update(dual_upstreams(cfg, chatgpt=mode == "chatgpt"))
    return child_env(cfg, {**{k: str(v) for k, v in extra.items()},
        **{k: str(v) for k, v in (cfg.extra_env or {}).items()},
        "CC_UPSTREAM": cfg.upstream_url,
        "CC_PROXY_DSN": cfg.dsn,
        "CC_PROXY_HOST": SANDBOX_HOST,
        "CC_PROXY_PORT": str(cfg.proxy_port),
        "CC_DASHBOARD_URL": cfg.dashboard_url,
        "CC_INSTALL_MODE": "local",
        "CC_PROXY_STORE_CONTENT": "1" if cfg.store_content else "0",
        "CC_PROXY_PROMPT_SCORING": "0",
        "ANTHROPIC_API_KEY": "sk-ant-sandbox-fake-key",
        "OPENAI_API_KEY": "sk-sandbox-fake-key",
    })


def dual_upstreams(cfg: SandboxConfig, chatgpt: bool = False) -> dict:
    """Dual-upstream mode: an allow-list (in the run dir) of two upstreams on the sandbox fake, told apart by base path
    (the fake records `/fake-anthropic` as anthropic, `/fake-openai` as openai). Returns the proxy env entries."""
    import json
    base = cfg.upstream_url
    doc = {"upstreams": [
        {"id": "anthropic", "base": f"{base}/fake-anthropic", "family": "anthropic", "default_for": ["anthropic"]},
        {"id": "openai", "base": f"{base}/fake-openai", "family": "openai_responses",
         "default_for": ["openai_responses", "openai_chat"]},
    ]}
    if chatgpt:  # plan S8: the ChatGPT account backend as a loopback fake (`provider` binds it, sandbox only)
        doc["upstreams"].append({"id": "chatgpt", "base": f"{base}/fake-chatgpt/backend-api/codex",
                                 "family": "openai_responses", "provider": "chatgpt"})
    path = cfg.work_dir / "upstreams.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return {"CC_UPSTREAMS_FILE": str(path), "CC_SANDBOX": "1"}


def dashboard_env(cfg: SandboxConfig) -> dict:
    from .config import check_leak_env
    check_dsn(cfg.dsn, cfg)
    check_leak_env(cfg.extra_env, cfg)
    return child_env(cfg, {**{k: str(v) for k, v in (cfg.extra_env or {}).items()}, "CC_METRICS_DSN": cfg.dsn, "CC_PROXY_URL": cfg.proxy_url,
                           "CC_DASHBOARD_HOST": SANDBOX_HOST, "CC_DASHBOARD_PORT": str(cfg.dashboard_port)})


def start_proxy(cfg: SandboxConfig, job=None, extra: dict | None = None) -> Managed:
    wt = Path(cfg.worktree).resolve()
    argv = [cfg.python, "-c", _PROXY, str(wt / "proxy" / "cc_proxy.py"), RUN_MARKER + str(cfg.work_dir)]
    log = cfg.work_dir / "proxy.log"
    n = 1
    while log.exists():  # a restart (ctx.proxy_env) keeps the earlier log
        log, n = cfg.work_dir / f"proxy-{n}.log", n + 1
    p = Managed("proxy", argv, proxy_env(cfg, extra), cfg.work_dir, log, job)
    wait_http(f"{cfg.proxy_url}/__cc_status", p, timeout=120, ok=(200,))
    return p


def create_admin(cfg: SandboxConfig) -> str:
    """The one-time admin password (--reset-admin-password), in the sandbox HOME only. Never printed."""
    r = subprocess.run([cfg.python, "-c", _DASH, "--reset-admin-password"], env=dashboard_env(cfg),
                       cwd=str(cfg.work_dir), capture_output=True, text=True, timeout=120)
    m = re.search(r"\(shown once\):\s*(\S+)", r.stdout or "")
    if r.returncode != 0 or not m:
        raise RuntimeError(f"could not create the sandbox admin password (code {r.returncode}): "
                           f"{(r.stderr or '').strip()[-400:]}")
    return m.group(1)


def start_dashboard(cfg: SandboxConfig, job=None) -> Managed:
    argv = [cfg.python, "-c", _DASH, RUN_MARKER + str(cfg.work_dir), "--host", SANDBOX_HOST,
            "--port", str(cfg.dashboard_port)]
    d = Managed("dashboard", argv, dashboard_env(cfg), cfg.work_dir, cfg.work_dir / "dashboard.log", job)
    wait_http(f"{cfg.dashboard_url}/api/auth/me", d, timeout=120)
    return d
