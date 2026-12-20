"""Sandbox configuration and the hard safety checks that keep the harness off the live stack."""
from __future__ import annotations

import dataclasses
import os
import secrets
import tempfile
import urllib.parse
from pathlib import Path

#: Ports of the live stack (proxy, dashboard, Postgres, Redis, Qdrant, ...). The harness never binds or dials them.
FORBIDDEN_PORTS = frozenset({8741, 8760, 5432, 6379, 6333, 3002, 9099, 11435})
#: Every container and run dir the harness creates (and the only ones it ever removes) has this name prefix.
CONTAINER_PREFIX = "cc-sandbox-e2e-"
CONTAINER_LABEL = "cc-sandbox-e2e"
OWNER_LABEL = "cc-sandbox-owner-pid"
SANDBOX_DB = "cc_test_e2e"
SANDBOX_HOST = "127.0.0.1"
LIVE_ROOT = Path("C:/contextcompiler").resolve()
HARNESS_WORKTREE = Path(__file__).resolve().parents[2]

#: The only variables inherited from the harness environment (OS plumbing; no secrets, no endpoints).
INHERITED_ENV = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS",
                 "PROCESSOR_ARCHITECTURE", "SYSTEMDRIVE")
#: The only other names a child may get (each with a sandbox value, set by procs.proxy_env / dashboard_env).
SANDBOX_ENV = ("CC_UPSTREAM", "CC_PROXY_DSN", "CC_PROXY_HOST", "CC_PROXY_PORT", "CC_DASHBOARD_URL", "CC_METRICS_DSN",
               "CC_PROXY_URL", "CC_PROXY_STORE_CONTENT", "CC_INSTALL_MODE", "CC_PROXY_PROMPT_SCORING",
               "CC_DASHBOARD_HOST", "CC_DASHBOARD_PORT", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
#: Proxy limits a scenario may set through ctx.proxy_env (numeric values only, never an endpoint or a secret).
#: PLANNED: the proxy-hardening plan (D4, H2-H5) introduces these; a proxy that does not read one yet ignores it.
PROXY_LIMIT_ENV = ("CC_UPSTREAM_CONNECT_TIMEOUT", "CC_UPSTREAM_HEADER_TIMEOUT", "CC_UPSTREAM_IDLE_TIMEOUT",
                   "CC_UPSTREAM_DEADLINE", "CC_PROXY_BODY_READ_TIMEOUT", "CC_PROXY_MAX_BODY",
                   "CC_PROXY_MAX_INFLIGHT")
SANDBOX_ENV = SANDBOX_ENV + PROXY_LIMIT_ENV
#: Profile / sink settings the leakage harness (scripts/sandbox_e2e/leakage) sets through SandboxConfig.extra_env.
#: Each kind is validated by check_leak_env: a URL must be the sandbox fake upstream, a path must sit in the run dir,
#: a key must be a 64-hex value generated per run, everything else is a short flag or number.
LEAK_URL_ENV = ("CC_OTEL_ENDPOINT", "CC_ANOMALY_WEBHOOK_URL")
LEAK_PATH_ENV = ("CC_PROXY_DEBUG_LOG", "CC_OUTBOX_DIR", "CC_CHECKPOINT_DIR", "CC_PROXY_DEBUG_CHECKPOINT_DIR",
                 "CC_PROXY_CAPTURE_PATH")
LEAK_KEY_ENV = ("CC_ENCRYPTION_KEY", "CC_WORKFLOW_VERSION_KEY", "CC_WORKFLOW_TOKEN", "CC_WORKBENCH_API_KEY")
LEAK_FLAG_ENV = ("CC_PRIVACY_MODE", "CC_OTEL_ENABLED", "CC_PROXY_DEBUG", "CC_PROXY_DEBUG_TIMEOUT_S",
                 "CC_PROXY_DEBUG_ON_TIMEOUT", "CC_BREAKPOINT_PAUSE_S", "CC_PROXY_CAPTURE_DECISIONS",
                 "CC_OTEL_PROTOCOL", "CC_PROXY_DEBUG_LOG_MAX_MB")
LEAK_ENV = LEAK_URL_ENV + LEAK_PATH_ENV + LEAK_KEY_ENV + LEAK_FLAG_ENV
SANDBOX_ENV = SANDBOX_ENV + LEAK_ENV


def check_leak_env(extra: dict, cfg: "SandboxConfig") -> None:
    """SandboxConfig.extra_env: known names only; URLs at the sandbox fake upstream, paths inside the run dir."""
    import re as _re
    work = Path(cfg.work_dir).resolve()
    for k, v in (extra or {}).items():
        v = str(v)
        if k not in LEAK_ENV:
            raise UnsafeConfig(f"{k} is not a leakage-harness variable (config.LEAK_ENV)")
        if k in LEAK_URL_ENV:
            u = urllib.parse.urlsplit(v)
            if u.scheme != "http" or u.hostname != SANDBOX_HOST or u.port != cfg.upstream_port:
                raise UnsafeConfig(f"{k} must point at the sandbox fake upstream ({cfg.upstream_url})")
        elif k in LEAK_PATH_ENV:
            p = Path(v).resolve()
            if work != p and work not in p.parents:
                raise UnsafeConfig(f"{k} must be a path inside the run dir {work}")
        elif k in LEAK_KEY_ENV:
            if not _re.fullmatch(r"[0-9a-f]{64}", v):
                raise UnsafeConfig(f"{k} must be 64 hex characters")
        elif not _re.fullmatch(r"[A-Za-z0-9_./-]{0,24}", v):
            raise UnsafeConfig(f"{k}={v!r} is not a plain flag")


#: The upstream mode a scenario may ask for through ctx.proxy_env: "dual" runs the proxy with an allow-list of two
#: upstreams (CC_UPSTREAMS_FILE written by procs.proxy_env, both on the sandbox fake; plan 2026-11-08 S4).
UPSTREAMS_MODE = "CC_SANDBOX_UPSTREAMS"
UPSTREAMS_MODES = ("dual", "chatgpt")  # chatgpt: dual plus a ChatGPT account-backend row (plan S8)
SANDBOX_ENV = SANDBOX_ENV + ("CC_UPSTREAMS_FILE", "CC_SANDBOX")


def check_extra_env(extra: dict) -> None:
    """ctx.proxy_env values: only PROXY_LIMIT_ENV names, each a plain number, and the upstream mode."""
    for k, v in (extra or {}).items():
        if k == UPSTREAMS_MODE:
            if v not in UPSTREAMS_MODES:
                raise UnsafeConfig(f"{k}={v!r} is not a sandbox upstream mode {UPSTREAMS_MODES}")
            continue
        if k not in PROXY_LIMIT_ENV:
            raise UnsafeConfig(f"{k} is not a proxy limit the sandbox may set (config.PROXY_LIMIT_ENV)")
        try:
            float(str(v))
        except ValueError:
            raise UnsafeConfig(f"{k}={v!r} is not a number") from None


class UnsafeConfig(RuntimeError):
    """The configuration could reach the live stack; the harness refuses to start."""


def _default_python() -> str:
    for p in (os.environ.get("CC_SANDBOX_PYTHON", ""), "C:/contextcompiler/.venv/Scripts/python.exe",
              "C:/Python312/python.exe"):
        if p and Path(p).is_file():
            return p
    import sys
    return sys.executable


@dataclasses.dataclass
class SandboxConfig:
    worktree: Path = HARNESS_WORKTREE
    python: str = dataclasses.field(default_factory=_default_python)
    pg_port: int = 55440
    upstream_port: int = 8795
    proxy_port: int = 8790
    dashboard_port: int = 8791
    pg_image: str = "postgres:16-alpine"
    pg_password: str = dataclasses.field(default_factory=lambda: secrets.token_urlsafe(18))
    store_content: bool = False
    keep_temp: bool = False
    run_tag: str = dataclasses.field(default_factory=lambda: secrets.token_hex(4))
    temp_root: Path = dataclasses.field(default_factory=lambda: Path(tempfile.gettempdir()))
    #: Leakage-harness profile settings for the proxy AND the dashboard (check_leak_env validates every value).
    extra_env: dict = dataclasses.field(default_factory=dict)

    @property
    def container_name(self) -> str:
        return f"{CONTAINER_PREFIX}{self.run_tag}"

    @property
    def dsn(self) -> str:
        return (f"postgresql://postgres:{urllib.parse.quote(self.pg_password)}@{SANDBOX_HOST}:{self.pg_port}"
                f"/{SANDBOX_DB}")

    @property
    def work_dir(self) -> Path:
        """Per-run scratch (HOME of the proxy and dashboard, logs, owner.json, pids.json): under the OS temp dir.
        Its name is the container name, so a container maps to its run dir."""
        return self.temp_root / self.container_name

    @property
    def upstream_url(self) -> str:
        return f"http://{SANDBOX_HOST}:{self.upstream_port}"

    @property
    def proxy_url(self) -> str:
        return f"http://{SANDBOX_HOST}:{self.proxy_port}"

    @property
    def dashboard_url(self) -> str:
        return f"http://{SANDBOX_HOST}:{self.dashboard_port}"


def check_dsn(dsn: str, cfg: SandboxConfig) -> None:
    u = urllib.parse.urlsplit(dsn)
    if u.hostname != SANDBOX_HOST or u.port != cfg.pg_port or u.path.lstrip("/") != SANDBOX_DB:
        raise UnsafeConfig(f"DSN is not the sandbox one (host={u.hostname} port={u.port} db={u.path.lstrip('/')})")


def is_sandbox_name(name: str) -> bool:
    """Exact prefix match (docker's name filter is a substring match: `foo-cc-sandbox-e2e-x` must not pass)."""
    return isinstance(name, str) and name.startswith(CONTAINER_PREFIX) and len(name) > len(CONTAINER_PREFIX)


def check_safe(cfg: SandboxConfig) -> None:
    """Raise UnsafeConfig if anything could touch the live stack."""
    ports = {"pg_port": cfg.pg_port, "upstream_port": cfg.upstream_port, "proxy_port": cfg.proxy_port,
             "dashboard_port": cfg.dashboard_port}
    for name, port in ports.items():
        if not isinstance(port, int) or not (1024 <= port <= 65535):
            raise UnsafeConfig(f"{name}={port!r} is not a valid unprivileged port")
        if port in FORBIDDEN_PORTS:
            raise UnsafeConfig(f"{name}={port} is a live-stack port (forbidden: {sorted(FORBIDDEN_PORTS)})")
    if len(set(ports.values())) != len(ports):
        raise UnsafeConfig(f"ports must be distinct: {ports}")
    check_dsn(cfg.dsn, cfg)
    if not is_sandbox_name(cfg.container_name):
        raise UnsafeConfig("container name must start with " + CONTAINER_PREFIX)
    wt = Path(cfg.worktree).resolve()
    if wt == LIVE_ROOT:
        raise UnsafeConfig("live checkout: C:/contextcompiler is never used as the worktree under test")
    if not (wt / "proxy" / "cc_proxy.py").is_file():
        raise UnsafeConfig(f"{wt} has no proxy/cc_proxy.py")
    # The proxy and dashboard read <worktree>/cc.config.json (metrics_dsn, otel, keys). A worktree that has one
    # could point them at live services, so it is refused rather than trusted.
    if (wt / "cc.config.json").exists():
        raise UnsafeConfig(f"{wt / 'cc.config.json'} exists; the sandbox refuses worktrees with a live config")
    core = wt / "python" / "context_compiler"
    if not list(core.glob("_core*.pyd")) and not list(core.glob("_core*.so")):
        raise UnsafeConfig(f"{wt} has no built _core (run `python dev_build_core.py` in that worktree first)")


def child_env(cfg: SandboxConfig, extra: dict | None = None, environ=None) -> dict:
    """The proxy / dashboard environment, built from an ALLOW-LIST: OS plumbing (INHERITED_ENV), the redirected
    HOME / USERPROFILE / APPDATA / LOCALAPPDATA, the worktree's PYTHONPATH, PYTHONNOUSERSITE=1, NO_PROXY, and the
    sandbox values (names in SANDBOX_ENV only). Nothing else from the harness environment (tokens, DSNs, base URLs,
    DOCKER_HOST, ...) ever reaches a child."""
    src = os.environ if environ is None else environ
    upper = {k.upper(): v for k, v in src.items()}
    env = {k: upper[k] for k in INHERITED_ENV if k in upper}
    home = cfg.work_dir / "home"
    roaming, local = home / "AppData" / "Roaming", home / "AppData" / "Local"
    for d in (roaming, local):
        d.mkdir(parents=True, exist_ok=True)
    env.update({
        "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(roaming), "LOCALAPPDATA": str(local),
        "PYTHONPATH": str(Path(cfg.worktree).resolve() / "python"),
        "PYTHONNOUSERSITE": "1", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
        "NO_PROXY": "127.0.0.1,localhost",
    })
    for k, v in (extra or {}).items():
        if k not in SANDBOX_ENV:
            raise UnsafeConfig(f"{k} is not an allowed sandbox variable (config.SANDBOX_ENV)")
        env[k] = v
    return env
